// beacons-latest and beacons-history subcommands. See ../SPEC.md
// "Subcommands" for the contract.
//
// Algorithm mirrors rust/src/beacons.rs:
//   - Beacon JSON extracted via regex from message.content[*].text where
//     type=="text". Pattern: <progress-beacon>\s*({...})\s*</progress-beacon>.
//     `[\s\S]` substitutes for Rust `(?s).` since std::regex's `.` does
//     not match newlines.
//   - Beacon must parse AND have the required fields (kind, summary;
//     eta_seconds for begin/report — optional for end, defaulting to 0);
//     `drift` is optional. Otherwise silently skip.
//   - beacons-latest: pick the entry with the highest timestamp; if multiple
//     beacons exist within one entry, pick the LAST regex match in that
//     entry's text.
//   - beacons-history: group by (slug, session_id), iterate beacons in
//     timestamp order with one in-flight pending_begin; emit one pair per
//     closed begin->end lifecycle (end_ts > begin_ts).
//     bias_factor = median over (active_elapsed/eta) ratios with eta > 0,
//     where active_elapsed = actual_elapsed - idle_excluded. idle_excluded
//     is the sum of gaps preceding REAL user prompts (type=="user" entries
//     whose message.content is NOT an array containing a tool_result block)
//     inside the window. Bare-string content counts as a real user prompt.

#include "beacons.hpp"
#include "archive.hpp"
#include "common.hpp"
#include "discovery.hpp"
#include "walker_roots.hpp"

#include <algorithm>
#include <array>
#include <atomic>
#include <cctype>
#include <chrono>
#include <cstdint>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <optional>
#include <sstream>
#include <string>
#include <string_view>
#include <thread>
#include <tuple>
#include <unordered_map>
#include <vector>

#include <simdjson.h>

namespace walker::beacons {

namespace fs = std::filesystem;
namespace sj = simdjson;

namespace {

struct Beacon {
  std::string kind;
  double eta_seconds = 0.0;
  std::string summary;
  std::string drift;
  bool has_drift = false; // drift optional; track presence for output
  std::optional<int64_t> beats_left;
};

// Hand-rolled scanner replaces std::regex (MSVC's std::regex on the
// <progress-beacon>{...}</progress-beacon> envelope dominated beacons-history
// CPU time). Behaviorally equivalent to the original regex
// `<progress-beacon>\s*(\{[\s\S]*?\})\s*</progress-beacon>`: the non-greedy
// `[\s\S]*?` backtracks until the suffix `\s*</progress-beacon>` matches,
// which is exactly "shortest body ending in `}` immediately before the close
// tag (whitespace permitted between)". We achieve that by finding the next
// close tag after the open, trimming whitespace inward from both ends of
// the inner span, and requiring `{...}` shape.
//
// Emits view-only matches (no allocation per match); body points into the
// caller's text buffer, which must outlive the returned views.
struct BeaconMatch {
  std::string_view body; // the {...} JSON body
  size_t end_pos;        // position just past </progress-beacon>
};

std::vector<BeaconMatch> find_beacon_envelopes(std::string_view text) {
  static constexpr std::string_view OPEN = "<progress-beacon>";
  static constexpr std::string_view CLOSE = "</progress-beacon>";
  std::vector<BeaconMatch> out;
  size_t pos = 0;
  while (pos < text.size()) {
    size_t a = text.find(OPEN, pos);
    if (a == std::string_view::npos)
      break;
    size_t inner_start = a + OPEN.size();
    size_t c = text.find(CLOSE, inner_start);
    if (c == std::string_view::npos)
      break;
    size_t b_lo = inner_start;
    while (b_lo < c && std::isspace(static_cast<unsigned char>(text[b_lo])))
      ++b_lo;
    size_t b_hi = c;
    while (b_hi > b_lo &&
           std::isspace(static_cast<unsigned char>(text[b_hi - 1])))
      --b_hi;
    if (b_hi > b_lo && text[b_lo] == '{' && text[b_hi - 1] == '}') {
      out.push_back({text.substr(b_lo, b_hi - b_lo), c + CLOSE.size()});
    }
    pos = c + CLOSE.size();
  }
  return out;
}

// Try to parse a JSON beacon body. `kind` and `summary` must be present and
// well-typed; `eta_seconds` is likewise required for begin/report but
// OPTIONAL for end beacons (defaults to 0) — agents routinely omit it on
// end, and rejecting those left lifecycles permanently open (SPEC
// beacons-latest). Otherwise return nullopt (silently skip, per spec).
// `drift` is optional (presence tracked via b.has_drift so beacons-latest
// can omit it when the source lacked it).
std::optional<Beacon> parse_beacon_body(std::string_view body) {
  // Reuse one parser per worker thread instead of constructing a fresh
  // simdjson parser (and its internal buffers) for every beacon body. The
  // dense stress session carries thousands of beacons, so per-call
  // construction was pure overhead. thread_local keeps each beacons-history
  // worker isolated (a simdjson parser is not shareable across threads);
  // beacons-latest is single-threaded and simply reuses the one instance.
  thread_local sj::ondemand::parser parser;
  sj::padded_string padded(body);
  sj::ondemand::document doc;
  sj::ondemand::object obj;
  // The extractor only hands us `{...}` bodies, so any text that survives
  // iterate() is an object; fold both failure modes into one branch.
  if (parser.iterate(padded).get(doc) != sj::SUCCESS ||
      doc.get_object().get(obj) != sj::SUCCESS)
    return std::nullopt;

  Beacon b;
  bool has_kind = false, has_eta = false, has_summary = false;

  for (auto field : obj) {
    std::string_view key;
    if (field.unescaped_key().get(key) != sj::SUCCESS)
      continue;

    if (key == "kind") {
      std::string_view v;
      if (field.value().get_string().get(v) != sj::SUCCESS)
        return std::nullopt;
      b.kind.assign(v.data(), v.size());
      has_kind = true;
    } else if (key == "eta_seconds") {
      // get_double accepts every well-formed JSON number (int or float), so
      // any failure here means a non-numeric value -> reject the beacon.
      // (A get_int64 fallback used to sit here; it was unreachable.)
      double dv;
      if (field.value().get_double().get(dv) != sj::SUCCESS)
        return std::nullopt;
      b.eta_seconds = dv;
      has_eta = true;
    } else if (key == "summary") {
      std::string_view v;
      if (field.value().get_string().get(v) != sj::SUCCESS)
        return std::nullopt;
      b.summary.assign(v.data(), v.size());
      has_summary = true;
    } else if (key == "drift") {
      std::string_view v;
      if (field.value().get_string().get(v) != sj::SUCCESS)
        return std::nullopt;
      b.drift.assign(v.data(), v.size());
      b.has_drift = true;
    } else if (key == "beats_left") {
      // Present-but-not-an-i64-integer rejects the beacon, matching the
      // strict typing of every other beacon field (rust/go parity).
      int64_t iv;
      if (field.value().get_int64().get(iv) != sj::SUCCESS)
        return std::nullopt;
      b.beats_left = iv;
    }
  }

  if (!has_kind || !has_summary)
    return std::nullopt;
  if (!has_eta) {
    if (b.kind != "end")
      return std::nullopt;
    b.eta_seconds = 0.0;
  }
  return b;
}

constexpr size_t kTailChunkSize = size_t{64} * 1024;

// Parse one padded JSONL line as an assistant entry for beacons-latest.
// Populates `ts_str` and `combined_text` on success; reuses caller buffers.
bool parse_assistant_entry(sj::ondemand::parser &parser,
                           sj::padded_string_view view, std::string &ts_str,
                           std::string &combined_text,
                           std::string &text_value) {
  sj::ondemand::document doc;
  if (parser.iterate(view).get(doc) != sj::SUCCESS)
    return false;
  sj::ondemand::object root;
  if (doc.get_object().get(root) != sj::SUCCESS)
    return false;

  ts_str.clear();
  combined_text.clear();
  bool has_ts = false;
  bool is_assistant = false;
  bool has_content = false;

  for (auto root_field : root) {
    std::string_view key;
    if (root_field.unescaped_key().get(key) != sj::SUCCESS)
      continue;

    if (key == "timestamp") {
      std::string_view v;
      if (root_field.value().get_string().get(v) == sj::SUCCESS) {
        if (!v.empty()) {
          ts_str.assign(v.data(), v.size());
          has_ts = true;
        }
      }
    } else if (key == "message") {
      sj::ondemand::object msg_obj;
      if (root_field.value().get_object().get(msg_obj) != sj::SUCCESS)
        continue;

      for (auto msg_field : msg_obj) {
        std::string_view msg_key;
        if (msg_field.unescaped_key().get(msg_key) != sj::SUCCESS)
          continue;

        if (msg_key == "role") {
          std::string_view role_view;
          if (msg_field.value().get_string().get(role_view) == sj::SUCCESS) {
            is_assistant = (role_view == "assistant");
          }
        } else if (msg_key == "content") {
          sj::ondemand::array arr;
          if (msg_field.value().get_array().get(arr) != sj::SUCCESS)
            continue;
          has_content = true;

          bool first_text = true;
          for (auto block_val : arr) {
            sj::ondemand::object block;
            if (block_val.get_object().get(block) != sj::SUCCESS)
              continue;

            bool is_text = false;
            bool has_text = false;
            for (auto block_field : block) {
              std::string_view bk;
              if (block_field.unescaped_key().get(bk) != sj::SUCCESS)
                continue;
              if (bk == "type") {
                std::string_view tv;
                if (block_field.value().get_string().get(tv) == sj::SUCCESS) {
                  is_text = (tv == "text");
                }
              } else if (bk == "text") {
                std::string_view tv;
                if (block_field.value().get_string().get(tv) == sj::SUCCESS) {
                  text_value.assign(tv.data(), tv.size());
                  has_text = true;
                }
              }
            }
            if (is_text && has_text) {
              if (!first_text)
                combined_text.push_back('\n');
              combined_text.append(text_value);
              first_text = false;
            }
          }
        }
      }
    }
  }

  return is_assistant && has_ts && has_content;
}

// Walk one transcript file and call `cb` for each parseable assistant entry
// with its (combined_text, timestamp_string). Skips silently on JSON or
// other errors. Used by beacons-latest (no need for user events).
template <typename Callback>
void walk_assistant_entries(const fs::path &path, Callback &&cb) {
  auto loaded = walker::load_transcript(path);
  if (!loaded)
    return;
  sj::padded_string &data = *loaded;
  sj::ondemand::parser parser;

  // Reused across lines: clearing keeps the heap capacity, so a transcript
  // with thousands of entries (e.g. the dense beacon stress session) does
  // not malloc/free a fresh string per line. `clear()` preserves capacity.
  std::string ts_str;
  std::string combined_text;
  std::string text_value; // per text-block scratch; reused across blocks

  std::string_view buffer(data);
  size_t pos = 0;
  while (pos < buffer.size()) {
    size_t newline = buffer.find('\n', pos);
    size_t end = (newline == std::string_view::npos) ? buffer.size() : newline;
    size_t line_end = end;
    if (line_end > pos && buffer[line_end - 1] == '\r')
      --line_end;
    std::string_view line = buffer.substr(pos, line_end - pos);
    pos = (newline == std::string_view::npos) ? buffer.size() : newline + 1;

    bool blank = true;
    for (char c : line) {
      if (!std::isspace(static_cast<unsigned char>(c))) {
        blank = false;
        break;
      }
    }
    if (blank)
      continue;

    // Zero-alloc per-line iterate: padded_string_view into the whole-file
    // buffer instead of a fresh padded_string copy. See main.cpp::walk_group.
    size_t line_off = static_cast<size_t>(line.data() - buffer.data());
    sj::padded_string_view view(line.data(), line.size(),
                                buffer.size() - line_off +
                                    sj::SIMDJSON_PADDING);
    if (!parse_assistant_entry(parser, view, ts_str, combined_text, text_value))
      continue;
    cb(combined_text, ts_str);
  }
}

// === beacons-history walker ===
//
// History mode also needs USER events (for idle-gap detection), not just
// assistant beacons. This walker classifies every entry by its top-level
// `type` field and, for user entries, inspects message.content shape to
// distinguish real user prompts from tool_result entries (which are
// agent-active time, not idle).

struct EventRow {
  double timestamp = 0.0;
  bool is_real_user = false; // only true for genuine user prompts
};

// Walk a transcript file for beacons-history. Emits:
//   - assistant_cb(combined_text, ts): called once per assistant entry that
//     has both a parseable timestamp and content; combined_text is the joined
//     text-block payload (used to extract beacons). The walker validates and
//     parses the timestamp itself, so callbacks receive the epoch double.
//   - event_cb(EventRow): called once per entry with a parseable timestamp,
//     regardless of role. is_real_user = (top-level type == "user" AND
//     content is NOT an array containing a tool_result block).
//
// GOTCHA: message.content can be EITHER a JSON array of blocks OR a bare
// string (older user-prompt format). simdjson on-demand consumes a value
// once, so we peek .type() first then dispatch. Bare-string content counts
// as a real user prompt (no tool_result possible there).
template <typename AssistantCb, typename EventCb>
void walk_entries_for_history(const fs::path &path, AssistantCb &&assistant_cb,
                              EventCb &&event_cb) {
  auto loaded = walker::load_transcript(path);
  if (!loaded)
    return;
  sj::padded_string &data = *loaded;
  sj::ondemand::parser parser;

  // Reused across lines (see walk_assistant_entries) — clearing keeps the
  // heap capacity so a long transcript does not malloc a fresh string per
  // entry. The history walker fires for every file in the corpus, so this
  // is the hotter of the two walkers.
  std::string ts_str;
  std::string entry_type;
  std::string combined_text;
  std::string text_value; // per text-block scratch; reused across blocks

  std::string_view buffer(data);
  size_t pos = 0;
  while (pos < buffer.size()) {
    size_t newline = buffer.find('\n', pos);
    size_t end = (newline == std::string_view::npos) ? buffer.size() : newline;
    size_t line_end = end;
    if (line_end > pos && buffer[line_end - 1] == '\r')
      --line_end;
    std::string_view line = buffer.substr(pos, line_end - pos);
    pos = (newline == std::string_view::npos) ? buffer.size() : newline + 1;

    bool blank = true;
    for (char c : line) {
      if (!std::isspace(static_cast<unsigned char>(c))) {
        blank = false;
        break;
      }
    }
    if (blank)
      continue;

    // Zero-alloc per-line iterate: see walk_assistant_entries above.
    size_t line_off = static_cast<size_t>(line.data() - buffer.data());
    sj::padded_string_view view(line.data(), line.size(),
                                buffer.size() - line_off +
                                    sj::SIMDJSON_PADDING);
    sj::ondemand::document doc;
    if (parser.iterate(view).get(doc) != sj::SUCCESS)
      continue;
    sj::ondemand::object root;
    if (doc.get_object().get(root) != sj::SUCCESS)
      continue;

    ts_str.clear();
    entry_type.clear();
    combined_text.clear();
    bool has_ts = false;
    bool is_assistant_role = false;
    bool has_content = false;
    bool content_was_array = false;
    bool content_was_tool_result = false;

    for (auto root_field : root) {
      std::string_view key;
      if (root_field.unescaped_key().get(key) != sj::SUCCESS)
        continue;

      if (key == "type") {
        std::string_view tv;
        if (root_field.value().get_string().get(tv) == sj::SUCCESS) {
          entry_type.assign(tv.data(), tv.size());
        }
      } else if (key == "timestamp") {
        std::string_view v;
        if (root_field.value().get_string().get(v) == sj::SUCCESS) {
          if (!v.empty()) {
            ts_str.assign(v.data(), v.size());
            has_ts = true;
          }
        }
      } else if (key == "message") {
        sj::ondemand::object msg_obj;
        if (root_field.value().get_object().get(msg_obj) != sj::SUCCESS)
          continue;

        for (auto msg_field : msg_obj) {
          std::string_view msg_key;
          if (msg_field.unescaped_key().get(msg_key) != sj::SUCCESS)
            continue;

          if (msg_key == "role") {
            std::string_view role_view;
            if (msg_field.value().get_string().get(role_view) == sj::SUCCESS) {
              is_assistant_role = (role_view == "assistant");
            }
          } else if (msg_key == "content") {
            auto val = msg_field.value();
            has_content = true;
            // Try the array shape directly: a freshly-iterated field's type
            // can always be sniffed, so attempting get_array and falling to
            // the scalar arm on failure replaces the prior unreachable
            // type()/get_array error checks.
            sj::ondemand::array arr;
            if (val.get_array().get(arr) == sj::SUCCESS) {
              content_was_array = true;
              bool first_text = true;
              for (auto block_val : arr) {
                sj::ondemand::object block;
                if (block_val.get_object().get(block) != sj::SUCCESS)
                  continue;

                bool is_text_block = false;
                bool is_tool_result_block = false;
                bool has_text = false;
                for (auto block_field : block) {
                  std::string_view bk;
                  if (block_field.unescaped_key().get(bk) != sj::SUCCESS)
                    continue;
                  if (bk == "type") {
                    std::string_view tv;
                    if (block_field.value().get_string().get(tv) ==
                        sj::SUCCESS) {
                      if (tv == "text")
                        is_text_block = true;
                      else if (tv == "tool_result")
                        is_tool_result_block = true;
                    }
                  } else if (bk == "text") {
                    std::string_view tv;
                    if (block_field.value().get_string().get(tv) ==
                        sj::SUCCESS) {
                      text_value.assign(tv.data(), tv.size());
                      has_text = true;
                    }
                  }
                }
                if (is_tool_result_block)
                  content_was_tool_result = true;
                if (is_text_block && has_text) {
                  if (!first_text)
                    combined_text.push_back('\n');
                  combined_text.append(text_value);
                  first_text = false;
                }
              }
            } else {
              // Non-array content (bare string = real user prompt
              // in the older format; any other scalar can't carry a
              // tool_result block either). The failed get_array does
              // not consume the value; on-demand auto-skips it when
              // iteration advances, so nothing more is needed here.
              content_was_array = false;
            }
          }
        }
      }
    }

    if (!has_ts)
      continue;
    auto ts_opt = walker::parse_iso8601(ts_str);
    if (!ts_opt)
      continue;

    // Mirror rust collect_session_events_in_path: emit event ONLY for
    // user-type entries OR assistant-role entries with content. Other
    // entries (system, summary, etc.) are skipped so they don't
    // pollute idle-gap detection. Without this filter, filler entries
    // between an assistant turn and a real user prompt shrink the
    // prev_ts -> user_ts gap and under-count idle.
    if (entry_type == "user") {
      EventRow row;
      row.timestamp = *ts_opt;
      row.is_real_user = !(content_was_array && content_was_tool_result);
      event_cb(row);
    } else if (is_assistant_role && has_content) {
      EventRow row;
      row.timestamp = *ts_opt;
      row.is_real_user = false;
      event_cb(row);
      assistant_cb(combined_text, *ts_opt);
    }
  }
}

// Find the LAST well-formed beacon in `text`.
std::optional<Beacon> last_beacon_in(const std::string &text) {
  std::optional<Beacon> result;
  for (const auto &env : find_beacon_envelopes(text)) {
    auto parsed = parse_beacon_body(env.body);
    if (parsed)
      result = std::move(parsed);
  }
  return result;
}

// All well-formed beacons in `text`, in order.
std::vector<Beacon> all_beacons_in(const std::string &text) {
  std::vector<Beacon> out;
  for (const auto &env : find_beacon_envelopes(text)) {
    auto parsed = parse_beacon_body(env.body);
    if (parsed)
      out.push_back(std::move(*parsed));
  }
  return out;
}

// JSON serialization helpers — manual, matching the existing main.cpp style.

std::string json_escape(const std::string &s) {
  std::string out;
  out.reserve(s.size() + 2);
  for (char c : s) {
    switch (c) {
    case '"':
      out += "\\\"";
      break;
    case '\\':
      out += "\\\\";
      break;
    case '\b':
      out += "\\b";
      break;
    case '\f':
      out += "\\f";
      break;
    case '\n':
      out += "\\n";
      break;
    case '\r':
      out += "\\r";
      break;
    case '\t':
      out += "\\t";
      break;
    default:
      if (static_cast<unsigned char>(c) < 0x20) {
        char buf[8];
        std::snprintf(buf, sizeof(buf), "\\u%04x", c);
        out += buf;
      } else {
        out.push_back(c);
      }
    }
  }
  return out;
}

// Format a finite double. Integers are rendered without a decimal point;
// non-integers use as-short-as-possible representation. Matches what Python's
// json.loads produces for downstream comparison (numeric equality holds across
// int/float, so this is just for clean output).
std::string format_number(double v) {
  if (v == std::floor(v) && std::isfinite(v) && v >= -1e15 && v <= 1e15) {
    std::ostringstream os;
    os << std::fixed << std::setprecision(1) << v;
    return os.str();
  }
  std::ostringstream os;
  os << std::setprecision(17) << v;
  return os.str();
}

std::string serialize_beacon(const Beacon &b) {
  std::ostringstream os;
  os << "{\"kind\":\"" << json_escape(b.kind) << "\""
     << ",\"eta_seconds\":" << format_number(b.eta_seconds) << ",\"summary\":\""
     << json_escape(b.summary) << "\"";
  if (b.has_drift) {
    os << ",\"drift\":\"" << json_escape(b.drift) << "\"";
  }
  if (b.beats_left.has_value()) {
    os << ",\"beats_left\":" << *b.beats_left;
  }
  os << "}";
  return os.str();
}

// === argument parsing ===

struct LatestArgs {
  std::string session_id;
  std::optional<fs::path> projects_root;
  std::vector<fs::path> extra_projects_roots;
  std::vector<fs::path> archive_roots;
  bool read_config = true;
  std::optional<double> now_unix;
};

std::optional<LatestArgs>
parse_latest_args(const std::vector<std::string> &args, std::string &err) {
  LatestArgs out;
  bool have_session = false;
  for (size_t i = 0; i < args.size(); ++i) {
    const std::string &flag = args[i];
    auto need_value = [&](const std::string &f) -> std::optional<std::string> {
      if (i + 1 >= args.size()) {
        err = f + " needs a value";
        return std::nullopt;
      }
      return args[++i];
    };
    if (flag == "--session-id") {
      auto v = need_value(flag);
      if (!v)
        return std::nullopt;
      out.session_id = *v;
      have_session = true;
    } else if (flag == "--projects-root") {
      auto v = need_value(flag);
      if (!v)
        return std::nullopt;
      out.projects_root = fs::path(*v);
    } else if (flag == "--now") {
      auto v = need_value(flag);
      if (!v)
        return std::nullopt;
      try {
        out.now_unix = std::stod(*v);
      } catch (...) {
        err = "--now: invalid number";
        return std::nullopt;
      }
    } else if (flag == "--extra-projects-root") {
      auto v = need_value(flag);
      if (!v)
        return std::nullopt;
      out.extra_projects_roots.emplace_back(*v);
    } else if (flag == "--archive-root") {
      auto v = need_value(flag);
      if (!v)
        return std::nullopt;
      out.archive_roots.emplace_back(*v);
    } else if (flag == "--no-config") {
      out.read_config = false;
    } else {
      err = "unknown flag: " + flag;
      return std::nullopt;
    }
  }
  if (!have_session) {
    err = "--session-id is required";
    return std::nullopt;
  }
  return out;
}

struct HistoryArgs {
  uint64_t period_seconds = 0;
  bool have_period = false;
  double win_start_unix = 0.0;
  std::optional<fs::path> projects_root;
  std::vector<fs::path> extra_projects_roots;
  std::vector<fs::path> archive_roots;
  bool read_config = true;
  std::optional<double> now_unix;
};

std::optional<HistoryArgs>
parse_history_args(const std::vector<std::string> &args, std::string &err) {
  HistoryArgs out;
  for (size_t i = 0; i < args.size(); ++i) {
    const std::string &flag = args[i];
    auto need_value = [&](const std::string &f) -> std::optional<std::string> {
      if (i + 1 >= args.size()) {
        err = f + " needs a value";
        return std::nullopt;
      }
      return args[++i];
    };
    if (flag == "--period") {
      auto v = need_value(flag);
      if (!v)
        return std::nullopt;
      try {
        out.period_seconds = std::stoull(*v);
        out.have_period = true;
      } catch (...) {
        err = "--period: invalid integer";
        return std::nullopt;
      }
    } else if (flag == "--win-start") {
      auto v = need_value(flag);
      if (!v)
        return std::nullopt;
      try {
        out.win_start_unix = std::stod(*v);
      } catch (...) {
        err = "--win-start: invalid number";
        return std::nullopt;
      }
    } else if (flag == "--projects-root") {
      auto v = need_value(flag);
      if (!v)
        return std::nullopt;
      out.projects_root = fs::path(*v);
    } else if (flag == "--now") {
      auto v = need_value(flag);
      if (!v)
        return std::nullopt;
      try {
        out.now_unix = std::stod(*v);
      } catch (...) {
        err = "--now: invalid number";
        return std::nullopt;
      }
    } else if (flag == "--extra-projects-root") {
      auto v = need_value(flag);
      if (!v)
        return std::nullopt;
      out.extra_projects_roots.emplace_back(*v);
    } else if (flag == "--archive-root") {
      auto v = need_value(flag);
      if (!v)
        return std::nullopt;
      out.archive_roots.emplace_back(*v);
    } else if (flag == "--no-config") {
      out.read_config = false;
    } else {
      err = "unknown flag: " + flag;
      return std::nullopt;
    }
  }
  if (!out.have_period) {
    err = "--period is required";
    return std::nullopt;
  }
  return out;
}

// === beacons-latest implementation ===

std::optional<std::pair<Beacon, double>>
find_latest_in_path(const fs::path &path) {
  std::optional<std::pair<Beacon, double>> latest;
  walk_assistant_entries(
      path, [&](const std::string &text, const std::string &ts_str) {
        auto ts_opt = walker::parse_iso8601(ts_str);
        if (!ts_opt)
          return;
        double ts = *ts_opt;
        auto entry_beacon = last_beacon_in(text);
        if (!entry_beacon)
          return;
        if (!latest.has_value() || ts >= latest->second) {
          latest = std::make_pair(std::move(*entry_beacon), ts);
        }
      });
  return latest;
}

std::optional<std::pair<Beacon, double>>
parse_latest_line(sj::ondemand::parser &parser, std::string_view raw,
                  std::string &padded_scratch, std::string &ts_str,
                  std::string &combined_text, std::string &text_value) {
  size_t lo = 0;
  size_t hi = raw.size();
  while (lo < hi && std::isspace(static_cast<unsigned char>(raw[lo])))
    ++lo;
  while (hi > lo && std::isspace(static_cast<unsigned char>(raw[hi - 1])))
    --hi;
  if (lo == hi)
    return std::nullopt;

  size_t len = hi - lo;
  padded_scratch.assign(raw.data() + lo, len);
  padded_scratch.append(sj::SIMDJSON_PADDING, '\0');
  sj::padded_string_view view(padded_scratch.data(), len,
                              padded_scratch.size());
  if (!parse_assistant_entry(parser, view, ts_str, combined_text, text_value))
    return std::nullopt;
  auto ts_opt = walker::parse_iso8601(ts_str);
  if (!ts_opt)
    return std::nullopt;
  auto entry_beacon = last_beacon_in(combined_text);
  if (!entry_beacon)
    return std::nullopt;
  return std::make_pair(std::move(*entry_beacon), *ts_opt);
}

std::string assemble_tail_line(std::string_view suffix,
                               const std::vector<std::string> &fragments) {
  size_t total_len = suffix.size();
  for (const std::string &fragment : fragments)
    total_len += fragment.size();
  std::string line;
  line.reserve(total_len);
  line.append(suffix);
  for (auto it = fragments.rbegin(); it != fragments.rend(); ++it)
    line.append(*it);
  return line;
}

template <typename ReadAtFn>
std::optional<std::pair<Beacon, double>>
find_latest_from_tail_with(uint64_t file_len, size_t chunk_size,
                           ReadAtFn &&read_at) {
  if (file_len == 0)
    return std::nullopt;

  sj::ondemand::parser parser;
  std::string padded_scratch;
  std::string ts_str;
  std::string combined_text;
  std::string text_value;

  std::string chunk(chunk_size, '\0');
  std::vector<std::string> fragments;
  uint64_t pos = file_len;

  while (pos > 0) {
    size_t read_len =
        static_cast<size_t>(std::min<uint64_t>(pos, chunk_size));
    pos -= read_len;
    if (!read_at(pos, chunk.data(), read_len))
      return std::nullopt;

    std::string_view slice(chunk.data(), read_len);
    size_t nl = slice.rfind('\n');
    if (nl == std::string_view::npos) {
      fragments.emplace_back(slice);
      continue;
    }

    std::string assembled = assemble_tail_line(slice.substr(nl + 1), fragments);
    fragments.clear();
    if (auto hit = parse_latest_line(parser, assembled, padded_scratch, ts_str,
                                     combined_text, text_value)) {
      return hit;
    }
    while (nl > 0) {
      size_t prev_nl = slice.rfind('\n', nl - 1);
      if (prev_nl == std::string_view::npos)
        break;
      std::string_view line = slice.substr(prev_nl + 1, nl - (prev_nl + 1));
      if (auto hit = parse_latest_line(parser, line, padded_scratch, ts_str,
                                       combined_text, text_value)) {
        return hit;
      }
      nl = prev_nl;
    }
    fragments.emplace_back(slice.substr(0, nl));
  }

  if (!fragments.empty()) {
    std::string assembled = assemble_tail_line({}, fragments);
    return parse_latest_line(parser, assembled, padded_scratch, ts_str,
                             combined_text, text_value);
  }
  return std::nullopt;
}

std::optional<std::pair<Beacon, double>>
find_latest_from_tail(const fs::path &path, size_t chunk_size = kTailChunkSize) {
  std::ifstream in(path, std::ios::binary | std::ios::ate);
  if (!in.is_open())
    return std::nullopt;
  std::streamoff end_pos = in.tellg();
  if (end_pos <= 0)
    return std::nullopt;
  return find_latest_from_tail_with(
      static_cast<uint64_t>(end_pos), chunk_size,
      [&](uint64_t offset, char *dst, size_t len) -> bool {
        in.seekg(static_cast<std::streamoff>(offset), std::ios::beg);
        in.read(dst, static_cast<std::streamsize>(len));
        return static_cast<bool>(in) &&
               static_cast<size_t>(in.gcount()) == len;
      });
}

bool probe_status_unknown(const std::error_code &error) {
  return error && error != std::errc::no_such_file_or_directory &&
         error != std::errc::not_a_directory;
}

std::optional<fs::path>
find_unique_live_plain_parent(const std::vector<walker::ResolvedRoot> &roots,
                              const std::string &session_id) {
  const std::string parent_filename = session_id + ".jsonl";
  std::optional<fs::path> matched_path;
  bool matched_archive = false;
  for (const walker::ResolvedRoot &resolved : roots) {
    std::error_code ec;
    fs::directory_iterator it(resolved.path, ec);
    if (ec)
      return std::nullopt;
    const fs::directory_iterator end;
    while (it != end) {
      const auto &slug_entry = *it;
      std::error_code type_ec;
      bool directory = slug_entry.is_directory(type_ec);
      if (probe_status_unknown(type_ec))
        return std::nullopt;
      if (directory) {
        fs::path candidate = slug_entry.path() / parent_filename;
        std::error_code stat_ec;
        bool regular = fs::is_regular_file(candidate, stat_ec);
        if (probe_status_unknown(stat_ec))
          return std::nullopt;
        if (regular) {
          if (matched_path.has_value())
            return std::nullopt;
          matched_path = std::move(candidate);
          matched_archive = resolved.from_archive;
        }
      }
      it.increment(ec);
      if (ec)
        return std::nullopt;
    }
  }
  if (!matched_path.has_value() || matched_archive)
    return std::nullopt;
  return matched_path;
}

std::vector<fs::path>
discover_latest_paths(const std::vector<walker::ResolvedRoot> &roots,
                      const std::string &session_id) {
  std::vector<fs::path> paths;
  const std::array<std::string, 2> parent_filenames = {
      session_id + ".jsonl", session_id + ".jsonl.zst"};
  const std::array<std::string, 2> subagent_filenames = {
      "agent-" + session_id + ".jsonl",
      "agent-" + session_id + ".jsonl.zst"};

  for (const walker::ResolvedRoot &resolved : roots) {
    // resolve_roots only returns existing directories; if one vanishes in a
    // race, directory_iterator(root, ec) yields an empty range.
    std::error_code ec;
    for (auto &slug_entry : fs::directory_iterator(resolved.path, ec)) {
      if (!slug_entry.is_directory())
        continue;
      for (const std::string &parent_filename : parent_filenames) {
        fs::path candidate = slug_entry.path() / parent_filename;
        if (fs::is_regular_file(candidate, ec))
          paths.push_back(candidate);
      }

      for (auto &session_entry :
           fs::directory_iterator(slug_entry.path(), ec)) {
        if (!session_entry.is_directory(ec))
          continue;
        fs::path subdir = session_entry.path() / "subagents";
        if (!fs::is_directory(subdir, ec))
          continue;
        for (const std::string &subagent_filename : subagent_filenames) {
          fs::path scan = subdir / subagent_filename;
          if (fs::is_regular_file(scan, ec))
            paths.push_back(scan);
        }
      }
    }
  }
  return paths;
}

template <typename TailFn, typename FallbackFn>
std::optional<std::pair<Beacon, double>>
resolve_latest_with(const std::vector<walker::ResolvedRoot> &roots,
                    const std::string &session_id, TailFn &&read_tail,
                    FallbackFn &&read_fallback) {
  if (auto parent = find_unique_live_plain_parent(roots, session_id)) {
    if (auto hit = read_tail(*parent))
      return hit;
  }
  std::vector<fs::path> paths = discover_latest_paths(roots, session_id);
  std::optional<std::pair<Beacon, double>> best;
  for (const auto &p : paths) {
    auto found = read_fallback(p);
    if (!found)
      continue;
    if (!best.has_value() || found->second > best->second) {
      best = std::move(found);
    }
  }
  return best;
}

} // namespace

int run_latest(const std::vector<std::string> &args) {
  auto started = std::chrono::steady_clock::now();
  std::string err;
  auto parsed_opt = parse_latest_args(args, err);
  if (!parsed_opt) {
    std::cerr << "walker: beacons-latest: " << err << "\n";
    return 2;
  }
  LatestArgs parsed = std::move(*parsed_opt);
  std::vector<walker::ResolvedRoot> roots = walker::resolve_roots(
      parsed.projects_root, parsed.extra_projects_roots, parsed.archive_roots,
      parsed.read_config);
  double now_unix = parsed.now_unix.value_or(walker::current_unix());

  auto best = resolve_latest_with(
      roots, parsed.session_id,
      [](const fs::path &p) { return find_latest_from_tail(p); },
      [](const fs::path &p) { return find_latest_in_path(p); });

  auto elapsed_ms = std::chrono::duration_cast<std::chrono::milliseconds>(
                        std::chrono::steady_clock::now() - started)
                        .count();

  std::ostringstream os;
  os << "{\"beacon\":";
  if (best) {
    os << serialize_beacon(best->first);
    os << ",\"emitted_at\":" << format_number(best->second);
    os << ",\"age_seconds\":" << format_number(now_unix - best->second);
  } else {
    os << "null,\"emitted_at\":null,\"age_seconds\":null";
  }
  os << ",\"elapsed_ms\":" << elapsed_ms << "}";
  std::cout << os.str() << "\n";
  return 0;
}

// === beacons-history implementation ===

namespace {

double compute_idle_in_window(const std::vector<EventRow> &events, double lo,
                              double hi) {
  // No <2 early-out: the loop below starts at i=1, so empty/singleton event
  // lists fall through to `return idle` (0.0) naturally.
  double idle = 0.0;
  for (size_t i = 1; i < events.size(); ++i) {
    if (!events[i].is_real_user)
      continue;
    double prev_ts = events[i - 1].timestamp;
    double ts = events[i].timestamp;
    double gap_lo = std::max(prev_ts, lo);
    double gap_hi = std::min(ts, hi);
    if (gap_hi > gap_lo)
      idle += gap_hi - gap_lo;
  }
  return idle;
}

std::optional<double>
compute_bias_factor(const std::vector<std::pair<double, double>> &pairs) {
  if (pairs.empty())
    return std::nullopt;
  std::vector<double> ratios;
  ratios.reserve(pairs.size());
  for (const auto &[eta, active] : pairs) {
    if (eta > 0.0)
      ratios.push_back(active / eta);
  }
  if (ratios.empty())
    return std::nullopt;
  std::sort(ratios.begin(), ratios.end());
  size_t n = ratios.size();
  if (n % 2 == 1)
    return ratios[n / 2];
  return (ratios[n / 2 - 1] + ratios[n / 2]) / 2.0;
}

} // namespace

int run_history(const std::vector<std::string> &args) {
  auto started = std::chrono::steady_clock::now();
  std::string err;
  auto parsed_opt = parse_history_args(args, err);
  if (!parsed_opt) {
    std::cerr << "walker: beacons-history: " << err << "\n";
    return 2;
  }
  HistoryArgs parsed = std::move(*parsed_opt);
  double now_unix = parsed.now_unix.value_or(walker::current_unix());
  double period_cutoff = now_unix - static_cast<double>(parsed.period_seconds);
  double window_lo = std::max(period_cutoff, parsed.win_start_unix);
  std::vector<walker::ResolvedRoot> roots = walker::resolve_roots(
      parsed.projects_root, parsed.extra_projects_roots, parsed.archive_roots,
      parsed.read_config);
  // Shared discovery (discovery.hpp) with the mtime prune disabled: history
  // pairing must see every transcript regardless of age.
  walker::GroupMap groups =
      walker::discover_groups(roots, -std::numeric_limits<double>::infinity());
  size_t session_count = groups.size();

  // Flatten group paths into an indexable list for the worker pool. Group
  // identity itself doesn't matter past this point — pair output is keyed
  // by (eta, active), and conformance sorts pairs before comparing.
  std::vector<std::vector<fs::path>> group_paths;
  group_paths.reserve(session_count);
  for (auto &[key, paths] : groups) {
    group_paths.push_back(std::move(paths));
  }

  // Parallel per-group walk. Work unit = one session group. Each worker
  // accumulates local pairs/pair_meta to avoid contention; merge after
  // join. Per-call simdjson parsers (inside walk_entries_for_history and
  // *_beacons_in) keep parser state thread-local. std::regex const ops
  // are thread-safe, so the shared beacon_re() is fine. Mirrors the
  // cost-mode and search-mode patterns elsewhere in this codebase.
  size_t num_workers =
      walker::effective_workers(std::thread::hardware_concurrency());

  struct Local {
    std::vector<std::pair<double, double>> pairs;
    std::vector<std::tuple<double, double, double>> pair_meta;
  };
  std::vector<Local> per_thread(num_workers);
  std::atomic<size_t> task_index(0);

  auto run_tasks = [&](size_t tid) {
    Local &local = per_thread[tid];
    while (true) {
      size_t idx = task_index.fetch_add(1, std::memory_order_relaxed);
      if (idx >= group_paths.size())
        break;
      const auto &paths = group_paths[idx];

      std::vector<std::pair<Beacon, double>> all_beacons;
      std::vector<EventRow> events;
      for (const auto &path : paths) {
        walk_entries_for_history(
            path,
            [&](const std::string &text, double ts) {
              if (ts < window_lo)
                return;
              for (auto &b : all_beacons_in(text)) {
                all_beacons.emplace_back(std::move(b), ts);
              }
            },
            [&](const EventRow &row) { events.push_back(row); });
      }
      std::sort(events.begin(), events.end(),
                [](const EventRow &a, const EventRow &b) {
                  return a.timestamp < b.timestamp;
                });

      // Iterate beacons in timestamp order (stable), tracking one
      // in-flight pending_begin: emit one pair per properly-closed
      // begin->end lifecycle. Replaces the old earliest-begin/latest-end
      // rule that collapsed multiple lifecycles into one oversized span.
      std::stable_sort(
          all_beacons.begin(), all_beacons.end(),
          [](const auto &a, const auto &b) { return a.second < b.second; });
      const std::pair<Beacon, double> *pending_begin = nullptr;
      for (const auto &bt : all_beacons) {
        if (bt.first.kind == "begin") {
          pending_begin = &bt; // orphans any prior pending begin
        } else if (bt.first.kind == "end") {
          if (pending_begin && bt.second > pending_begin->second) {
            double wall = bt.second - pending_begin->second;
            double idle = compute_idle_in_window(events, pending_begin->second,
                                                 bt.second);
            // idle sums gaps clipped to [begin, end], so it can never
            // exceed wall (go parity: the negative clamp was dead code).
            double active = wall - idle;
            local.pairs.emplace_back(pending_begin->first.eta_seconds, active);
            local.pair_meta.emplace_back(wall, idle, active);
            pending_begin = nullptr;
          }
        }
        // report / other kinds: ignored for pairing
      }
    }
  };

  std::vector<std::thread> threads;
  size_t bg_threads = (num_workers > 1) ? num_workers - 1 : 0;
  threads.reserve(bg_threads);
  for (size_t i = 0; i < bg_threads; ++i) {
    threads.emplace_back(run_tasks, i + 1);
  }
  run_tasks(0); // main thread participates as worker 0
  for (auto &t : threads)
    t.join();

  // Merge per-thread results
  std::vector<std::pair<double, double>> pairs;
  std::vector<std::tuple<double, double, double>> pair_meta;
  size_t total = 0;
  for (const auto &l : per_thread)
    total += l.pairs.size();
  pairs.reserve(total);
  pair_meta.reserve(total);
  for (auto &l : per_thread) {
    pairs.insert(pairs.end(), std::make_move_iterator(l.pairs.begin()),
                 std::make_move_iterator(l.pairs.end()));
    pair_meta.insert(pair_meta.end(),
                     std::make_move_iterator(l.pair_meta.begin()),
                     std::make_move_iterator(l.pair_meta.end()));
  }

  auto bias = compute_bias_factor(pairs);
  auto elapsed_ms = std::chrono::duration_cast<std::chrono::milliseconds>(
                        std::chrono::steady_clock::now() - started)
                        .count();

  std::ostringstream os;
  os << "{\"pairs\":[";
  for (size_t i = 0; i < pairs.size(); ++i) {
    if (i > 0)
      os << ",";
    const auto &[wall, idle, active] = pair_meta[i];
    os << "{\"begin_eta\":" << format_number(pairs[i].first)
       << ",\"actual_elapsed\":" << format_number(wall)
       << ",\"idle_excluded\":" << format_number(idle)
       << ",\"active_elapsed\":" << format_number(active) << "}";
  }
  os << "],\"session_count\":" << session_count
     << ",\"n_pairs\":" << pairs.size() << ",\"bias_factor\":";
  if (bias) {
    os << format_number(*bias);
  } else {
    os << "null";
  }
  os << ",\"elapsed_ms\":" << elapsed_ms << "}";
  std::cout << os.str() << "\n";
  return 0;
}

} // namespace walker::beacons
