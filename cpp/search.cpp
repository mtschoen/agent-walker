// Search subcommand: substring/regex match across transcript content.
// See ../SPEC.md "Subcommands" for the contract.
// Uses DOM API for reliable JSON parsing.

#include "search.hpp"
#include "archive.hpp"
#include "common.hpp"
#include "discovery.hpp"
#include "json_writer.hpp"
#include "regex_anchors.hpp"
#include "walker_roots.hpp"

#include <algorithm>
#include <atomic>
#include <cctype>
#include <charconv>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <optional>
#include <regex>
#include <string>
#include <string_view>
#include <thread>
#include <unordered_set>
#include <vector>

#include <simdjson.h>

namespace walker::search {
namespace fs = std::filesystem;

// === Content extraction ===

static std::string extractText(const simdjson::dom::element &content,
                               bool include_tools) {
  std::string_view sv;
  if (content.get_string().get(sv) == simdjson::SUCCESS) {
    return std::string(sv);
  }
  simdjson::dom::array arr;
  if (content.get_array().get(arr) != simdjson::SUCCESS)
    return "";
  std::string out;
  for (auto block : arr) {
    simdjson::dom::object obj;
    if (block.get_object().get(obj) != simdjson::SUCCESS)
      continue;
    std::string_view btype;
    if (obj["type"].get_string().get(btype) != simdjson::SUCCESS)
      btype = "";
    if (btype == "text") {
      std::string_view t;
      if (obj["text"].get_string().get(t) == simdjson::SUCCESS) {
        if (!out.empty())
          out.push_back('\n');
        out.append(t);
      }
    } else if (include_tools && btype == "tool_use") {
      auto input = obj["input"];
      if (!input.error()) {
        if (!out.empty())
          out.push_back('\n');
        // SPEC "Tool blocks": the input value is indexed as its compact
        // JSON serialization (strings keep their JSON quotes, object key
        // order follows the source). simdjson::to_string minifies.
        out.append(simdjson::to_string(input.value()));
      }
    } else if (include_tools && btype == "tool_result") {
      auto tc = obj["content"];
      if (tc.error())
        continue;
      std::string_view ts;
      if (tc.get_string().get(ts) == simdjson::SUCCESS) {
        if (!out.empty())
          out.push_back('\n');
        out.append(ts);
      } else {
        simdjson::dom::array inner;
        if (tc.get_array().get(inner) == simdjson::SUCCESS) {
          for (auto ib : inner) {
            simdjson::dom::object io;
            if (ib.get_object().get(io) != simdjson::SUCCESS)
              continue;
            std::string_view it;
            if (io["type"].get_string().get(it) == simdjson::SUCCESS &&
                it == "text") {
              std::string_view txt;
              if (io["text"].get_string().get(txt) == simdjson::SUCCESS) {
                if (!out.empty())
                  out.push_back('\n');
                out.append(txt);
              }
            }
          }
        }
      }
    }
  }
  return out;
}

// Extract text from a `type: "queue-operation"` entry. Queue-ops have no
// `message` object — the text lives in the entry's root-level `content` string
// (a bare string). Returns std::nullopt when the field is missing or empty
// (e.g. remove/dequeue ops), so only content-bearing entries (enqueue/popAll)
// surface under --include-queue-ops. Mirrors content.rs::extract_queue_op_text.
static std::optional<std::string>
extractQueueOpText(const simdjson::dom::element &doc) {
  std::string_view sv;
  if (doc["content"].get_string().get(sv) != simdjson::SUCCESS)
    return std::nullopt;
  if (sv.empty())
    return std::nullopt;
  return std::string(sv);
}

static bool isOnlyToolBlocks(const simdjson::dom::element &content) {
  simdjson::dom::array arr;
  if (content.get_array().get(arr) != simdjson::SUCCESS)
    return false;
  bool any = false;
  for (auto block : arr) {
    any = true;
    simdjson::dom::object obj;
    if (block.get_object().get(obj) != simdjson::SUCCESS)
      return false;
    std::string_view t;
    if (obj["type"].get_string().get(t) != simdjson::SUCCESS)
      return false;
    if (t != "tool_use" && t != "tool_result")
      return false;
  }
  return any;
}

// === Scan ===

struct ScanMessage {
  uint32_t line_number;
  double timestamp = 0.0;
  bool has_timestamp = false;
  std::string timestamp_str;
  std::string role;
  std::string text_default;
  std::string text_with_tools;
  bool is_only_tool_blocks = false;
};

// Allocation-free ASCII case-insensitive substring scan: memchr on the
// first byte (both cases), then a per-candidate window compare. Bytes >=
// 0x80 compare as themselves, matching the std::tolower("C" locale)
// comparator this replaces.
static bool containsAsciiCI(std::string_view hay, const std::string &lower) {
  size_t n = lower.size();
  if (n == 0 || hay.size() < n)
    return false;
  unsigned char b0 = static_cast<unsigned char>(lower[0]);
  unsigned char b0_upper =
      static_cast<unsigned char>(std::toupper(static_cast<int>(b0)));
  const char *base = hay.data();
  size_t last_start = hay.size() - n;
  size_t pos = 0;
  while (pos <= last_start) {
    size_t remaining = hay.size() - pos;
    const char *c1 =
        static_cast<const char *>(memchr(base + pos, b0, remaining));
    const char *c2 =
        (b0_upper != b0)
            ? static_cast<const char *>(memchr(base + pos, b0_upper, remaining))
            : nullptr;
    const char *cand = (c1 && c2) ? (c1 < c2 ? c1 : c2) : (c1 ? c1 : c2);
    if (!cand)
      return false;
    size_t i = static_cast<size_t>(cand - base);
    if (i > last_start)
      return false;
    bool match = true;
    for (size_t j = 0; j < n; ++j) {
      unsigned char hb = static_cast<unsigned char>(base[i + j]);
      if (static_cast<char>(std::tolower(static_cast<int>(hb))) != lower[j]) {
        match = false;
        break;
      }
    }
    if (match)
      return true;
    pos = i + 1;
  }
  return false;
}

// Raw-byte necessary-condition check for literal (non --regex) patterns,
// applied to a whole file's bytes before any JSON parsing. A file is skipped
// only when the raw bytes neither contain the pattern nor could decode to it:
// - JSON may spell any character as `\uXXXX` (and `/` as `\/`), so a file
//   that escapes a character of the pattern is always parsed;
// - no filter is built for a non-ASCII pattern, one holding `"`, `\` or
//   control bytes, or, under --include-tool-blocks, JSON punctuation, which can
//   span whitespace that compacting a tool_use input removes. (A number that
//   compacting respells, such as `1e2`, is still only matched raw.)
// False positives only cost a normal parse, never an output change. Mirrors
// rust search.rs PreFilter.
struct LiteralPrefilter {
  bool eligible = false;
  bool sensitive = false;
  std::string original; // pattern as-is (case-sensitive path)
  std::string lower;    // pattern lowercased (insensitive path)
  // Pattern contains k/s: under Unicode simple case folding those also match
  // U+212A KELVIN SIGN / U+017F LONG S (UTF-8 lead bytes 0xE2/0xC5) - when
  // the haystack has either lead byte, pass the file through rather than
  // risk a false negative.
  bool fold_hazard = false;

  static LiteralPrefilter build(const std::string &pattern, bool is_regex,
                                bool case_sensitive,
                                bool include_tool_blocks = false) {
    LiteralPrefilter pf;
    if (is_regex || pattern.empty())
      return pf;
    for (unsigned char b : pattern) {
      if (b >= 0x80 || b == '"' || b == '\\' || b < 0x20 || b == 0x7F)
        return pf;
    }
    if (include_tool_blocks &&
        pattern.find_first_of("{}[],:") != std::string::npos)
      return pf;
    pf.eligible = true;
    pf.sensitive = case_sensitive;
    pf.original = pattern;
    pf.lower.reserve(pattern.size());
    for (unsigned char b : pattern) {
      pf.lower.push_back(static_cast<char>(std::tolower(static_cast<int>(b))));
      if (b == 'k' || b == 'K' || b == 's' || b == 'S')
        pf.fold_hazard = true;
    }
    return pf;
  }

  bool mightContain(std::string_view hay) const {
    return !eligible || containsRaw(hay) || escapesPatternCharacter(hay);
  }

  bool containsRaw(std::string_view hay) const {
    if (sensitive)
      return hay.find(original) != std::string_view::npos;
    if (containsAsciiCI(hay, lower))
      return true;
    return fold_hazard && (memchr(hay.data(), 0xE2, hay.size()) != nullptr ||
                           memchr(hay.data(), 0xC5, hay.size()) != nullptr);
  }

  // True when `hay` spells a character the pattern could match as a JSON
  // escape, so the decoded text can match although the raw bytes do not.
  bool escapesPatternCharacter(std::string_view hay) const {
    const std::string &needle = sensitive ? original : lower;
    const auto uses = [&needle](char character) {
      return needle.find(character) != std::string::npos;
    };
    if (uses('/') && hay.find(R"(\/)") != std::string_view::npos)
      return true;
    for (size_t at = hay.find(R"(\u)");
         at != std::string_view::npos && at + 6 <= hay.size();
         at = hay.find(R"(\u)", at + 2)) {
      const char *first = hay.data() + at + 2;
      unsigned code_point = 0;
      const auto parsed = std::from_chars(first, first + 4, code_point, 16);
      if (parsed.ec != std::errc() || parsed.ptr != first + 4)
        continue;
      if (code_point < 0x80) {
        const int character = static_cast<int>(code_point);
        if (uses(static_cast<char>(sensitive ? character
                                             : std::tolower(character))))
          return true;
        // KELVIN SIGN and LONG S case-fold to `k` and `s`.
      } else if (!sensitive && ((code_point == 0x212A && uses('k')) ||
                                (code_point == 0x17F && uses('s')))) {
        return true;
      }
    }
    return false;
  }
};

static constexpr int64_t kMaxEpochMs = 253402300799999LL;

static std::string formatEpochMsRfc3339(int64_t ms) {
  int64_t total_secs = ms / 1000;
  int64_t millis = ms % 1000;
  int64_t days = total_secs / 86400;
  int64_t rem = total_secs % 86400;
  int64_t hour = rem / 3600;
  int64_t minute = (rem % 3600) / 60;
  int64_t second = rem % 60;
  int64_t z = days + 719468;
  int64_t era = z / 146097;
  int64_t doe = z - era * 146097;
  int64_t yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
  int64_t year = yoe + era * 400;
  int64_t doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
  int64_t mp = (5 * doy + 2) / 153;
  int64_t day = doy - (153 * mp + 2) / 5 + 1;
  int64_t month = mp < 10 ? mp + 3 : mp - 9;
  if (month <= 2)
    year += 1;
  char buf[32];
  std::snprintf(buf, sizeof(buf), "%04lld-%02lld-%02lldT%02lld:%02lld:%02lld.%03lldZ",
                static_cast<long long>(year), static_cast<long long>(month),
                static_cast<long long>(day), static_cast<long long>(hour),
                static_cast<long long>(minute), static_cast<long long>(second),
                static_cast<long long>(millis));
  return std::string(buf);
}

static std::optional<int64_t> jsonNumberToEpochMs(simdjson::dom::element elem) {
  auto type = elem.type();
  if (type == simdjson::dom::element_type::INT64) {
    int64_t v = 0;
    if (elem.get_int64().get(v) == simdjson::SUCCESS && v >= 0 && v <= kMaxEpochMs)
      return v;
    return std::nullopt;
  }
  if (type == simdjson::dom::element_type::UINT64) {
    uint64_t v = 0;
    if (elem.get_uint64().get(v) == simdjson::SUCCESS &&
        v <= static_cast<uint64_t>(kMaxEpochMs))
      return static_cast<int64_t>(v);
    return std::nullopt;
  }
  if (type == simdjson::dom::element_type::DOUBLE) {
    double v = 0.0;
    if (elem.get_double().get(v) == simdjson::SUCCESS && std::isfinite(v) &&
        v >= 0.0 && v <= static_cast<double>(kMaxEpochMs))
      return static_cast<int64_t>(std::llround(v));
    return std::nullopt;
  }
  return std::nullopt;
}

static std::optional<std::string>
parseKimiStateTimestamp(simdjson::dom::element elem) {
  if (auto ms = jsonNumberToEpochMs(elem))
    return formatEpochMsRfc3339(*ms);
  std::string_view text;
  if (elem.get_string().get(text) != simdjson::SUCCESS)
    return std::nullopt;
  auto secs = parse_iso8601(std::string(text));
  if (!secs || !std::isfinite(*secs) || *secs < 0.0)
    return std::nullopt;
  int64_t ms = static_cast<int64_t>(std::llround(*secs * 1000.0));
  if (ms < 0 || ms > kMaxEpochMs)
    return std::nullopt;
  return formatEpochMsRfc3339(ms);
}

// Kimi wire records carry user turns in context.append_message and assistant
// prose in context.append_loop_event text parts.
static std::optional<ScanMessage> parseKimiMessage(simdjson::dom::element doc,
                                                   uint32_t line_number) {
  std::string_view kind;
  if (doc["type"].get_string().get(kind) != simdjson::SUCCESS)
    return std::nullopt;
  ScanMessage result;
  if (kind == "context.append_message") {
    simdjson::dom::object message;
    std::string_view role;
    if (doc["message"].get_object().get(message) != simdjson::SUCCESS ||
        message["role"].get_string().get(role) != simdjson::SUCCESS ||
        role != "user")
      return std::nullopt;
    simdjson::dom::element origin_elem;
    if (message["origin"].get(origin_elem) == simdjson::SUCCESS) {
      simdjson::dom::object origin;
      std::string_view origin_kind;
      if (origin_elem.get_object().get(origin) != simdjson::SUCCESS ||
          origin["kind"].get_string().get(origin_kind) != simdjson::SUCCESS ||
          origin_kind != "user")
        return std::nullopt;
    }
    simdjson::dom::element content;
    if (message["content"].get(content) != simdjson::SUCCESS)
      return std::nullopt;
    std::string_view bare;
    if (content.get_string().get(bare) == simdjson::SUCCESS) {
      if (bare.empty())
        return std::nullopt;
      result.text_default.assign(bare);
    } else {
      simdjson::dom::array arr;
      if (content.get_array().get(arr) != simdjson::SUCCESS)
        return std::nullopt;
      bool accepted = false;
      for (auto block : arr) {
        simdjson::dom::object obj;
        std::string_view btype, text;
        if (block.get_object().get(obj) != simdjson::SUCCESS ||
            obj["type"].get_string().get(btype) != simdjson::SUCCESS ||
            btype != "text" ||
            obj["text"].get_string().get(text) != simdjson::SUCCESS)
          continue;
        if (accepted)
          result.text_default.push_back('\n');
        result.text_default.append(text);
        accepted = true;
      }
      if (result.text_default.empty())
        return std::nullopt;
    }
    result.role = "user";
  } else if (kind == "context.append_loop_event") {
    simdjson::dom::object event, part;
    std::string_view etype, ptype, text;
    if (doc["event"].get_object().get(event) != simdjson::SUCCESS ||
        event["type"].get_string().get(etype) != simdjson::SUCCESS ||
        etype != "content.part" ||
        event["part"].get_object().get(part) != simdjson::SUCCESS ||
        part["type"].get_string().get(ptype) != simdjson::SUCCESS ||
        ptype != "text" ||
        part["text"].get_string().get(text) != simdjson::SUCCESS ||
        text.empty())
      return std::nullopt;
    result.role = "assistant";
    result.text_default.assign(text);
  } else {
    return std::nullopt;
  }
  result.text_with_tools = result.text_default;
  result.line_number = line_number;
  simdjson::dom::element time_elem;
  if (doc["time"].get(time_elem) == simdjson::SUCCESS) {
    if (auto ms = jsonNumberToEpochMs(time_elem)) {
      result.timestamp = static_cast<double>(*ms) / 1000.0;
      result.has_timestamp = true;
      result.timestamp_str = formatEpochMsRfc3339(*ms);
    }
  }
  return result;
}

// Qwen prose excludes reasoning and tool payloads regardless of tool flags.
static std::optional<ScanMessage> parseQwenMessage(simdjson::dom::element doc,
                                                 uint32_t line_number) {
  std::string_view kind, role;
  simdjson::dom::object message;
  if (doc["type"].get_string().get(kind) != simdjson::SUCCESS ||
      doc["message"].get_object().get(message) != simdjson::SUCCESS ||
      message["role"].get_string().get(role) != simdjson::SUCCESS)
    return std::nullopt;
  ScanMessage result;
  if (kind == "user" && role == "user")
    result.role = "user";
  else if (kind == "assistant" && role == "model")
    result.role = "assistant";
  else
    return std::nullopt;
  simdjson::dom::array parts;
  if (message["parts"].get_array().get(parts) != simdjson::SUCCESS)
    return std::nullopt;
  bool accepted = false;
  for (auto part : parts) {
    simdjson::dom::object object;
    if (part.get_object().get(object) != simdjson::SUCCESS)
      continue;
    bool thought = false;
    if (object["thought"].get_bool().get(thought) == simdjson::SUCCESS && thought)
      continue;
    std::string_view text;
    if (object["text"].get_string().get(text) != simdjson::SUCCESS)
      continue;
    if (accepted)
      result.text_default.push_back('\n');
    result.text_default.append(text);
    accepted = true;
  }
  if (result.text_default.empty())
    return std::nullopt;
  result.text_with_tools = result.text_default;
  result.line_number = line_number;
  std::string_view timestamp;
  if (doc["timestamp"].get_string().get(timestamp) == simdjson::SUCCESS) {
    result.timestamp_str = std::string(timestamp);
    if (auto parsed = parse_iso8601(result.timestamp_str)) {
      result.timestamp = *parsed;
      result.has_timestamp = true;
    }
  }
  return result;
}

// `extract_with_tools` controls whether we materialize Claude text_with_tools.
// Default context uses text_default, avoiding the extra content-array walk.
static std::vector<ScanMessage> scanFile(const fs::path &path,
                                         TranscriptFormat transcript_format,
                                         bool extract_with_tools,
                                         bool include_queue_ops,
                                         const LiteralPrefilter *prefilter) {
  std::vector<ScanMessage> out;

  // Memory-map (via padded_string::load) instead of std::ifstream::getline,
  // and feed simdjson a padded_string_view that points into the whole-file
  // buffer instead of per-line std::string copies. Mirrors the I/O shape
  // used by cost mode and the beacons walkers. DOM parser reuses its
  // internal buffers across parse() calls, so this is allocation-light.
  auto loaded = walker::load_transcript(path);
  if (!loaded)
    return out;
  simdjson::padded_string &data = *loaded;

  std::string_view whole(data);
  if (prefilter && !prefilter->mightContain(whole))
    return out;

  // thread_local: scanFile runs once per file per worker, and a fresh
  // dom::parser per call re-allocates its internal tape/string buffers
  // (one construction per file per fleet walk). Reuse keeps the buffers
  // warm without parser-state sharing across threads - same pattern as
  // parse_beacon_body in beacons.cpp.
  static thread_local simdjson::dom::parser parser;
  std::string_view buffer(data);
  size_t pos = 0;
  uint32_t idx = 0;
  while (pos < buffer.size()) {
    size_t newline = buffer.find('\n', pos);
    size_t end = (newline == std::string_view::npos) ? buffer.size() : newline;
    size_t line_end = end;
    if (line_end > pos && buffer[line_end - 1] == '\r')
      --line_end;
    std::string_view line = buffer.substr(pos, line_end - pos);
    pos = (newline == std::string_view::npos) ? buffer.size() : newline + 1;

    ++idx;
    if (line.empty())
      continue;

    size_t line_off = static_cast<size_t>(line.data() - buffer.data());
    simdjson::padded_string_view view(line.data(), line.size(),
                                      buffer.size() - line_off +
                                          simdjson::SIMDJSON_PADDING);
    simdjson::dom::element doc;
    if (parser.parse(view).get(doc) != simdjson::SUCCESS)
      continue;
    if (transcript_format == TranscriptFormat::KimiCode) {
      auto message = parseKimiMessage(doc, idx);
      if (message)
        out.push_back(std::move(*message));
      continue;
    }
    if (transcript_format == TranscriptFormat::QwenCode) {
      auto message = parseQwenMessage(doc, idx);
      if (message)
        out.push_back(std::move(*message));
      continue;
    }
    if (transcript_format == TranscriptFormat::Codex) {
      std::string_view doc_type;
      if (doc["type"].get_string().get(doc_type) != simdjson::SUCCESS)
        continue;
      simdjson::dom::object payload;
      if (doc["payload"].get_object().get(payload) != simdjson::SUCCESS)
        continue;
      std::string role;
      std::string text;
      if (doc_type == "event_msg") {
        std::string_view payload_type;
        if (payload["type"].get_string().get(payload_type) != simdjson::SUCCESS)
          continue;
        if (payload_type == "user_message")
          role = "user";
        else if (payload_type == "agent_message")
          role = "assistant";
        else
          continue;
        std::string_view message;
        if (payload["message"].get_string().get(message) != simdjson::SUCCESS)
          continue;
        text = std::string(message);
      } else if (doc_type == "response_item") {
        std::string_view payload_type;
        if (payload["type"].get_string().get(payload_type) != simdjson::SUCCESS ||
            payload_type != "message")
          continue;
        std::string_view payload_role;
        if (payload["role"].get_string().get(payload_role) != simdjson::SUCCESS)
          continue;
        std::string_view expected_block_type;
        if (payload_role == "user") {
          role = "user";
          expected_block_type = "input_text";
        } else if (payload_role == "assistant") {
          role = "assistant";
          expected_block_type = "output_text";
        } else {
          continue;
        }
        simdjson::dom::array content;
        if (payload["content"].get_array().get(content) != simdjson::SUCCESS)
          continue;
        bool accepted_block = false;
        for (auto block : content) {
          simdjson::dom::object object;
          if (block.get_object().get(object) != simdjson::SUCCESS)
            continue;
          std::string_view block_type;
          std::string_view block_text;
          if (object["type"].get_string().get(block_type) != simdjson::SUCCESS ||
              block_type != expected_block_type ||
              object["text"].get_string().get(block_text) != simdjson::SUCCESS)
            continue;
          if (accepted_block)
            text.push_back('\n');
          text.append(block_text);
          accepted_block = true;
        }
        if (text.empty())
          continue;
      } else {
        continue;
      }
      std::string_view timestamp;
      if (doc["timestamp"].get_string().get(timestamp) != simdjson::SUCCESS)
        timestamp = "";

      ScanMessage codex_message;
      codex_message.line_number = idx;
      codex_message.role = std::move(role);
      codex_message.text_default = std::move(text);
      codex_message.text_with_tools = codex_message.text_default;
      if (!timestamp.empty()) {
        codex_message.timestamp_str = std::string(timestamp);
        auto parsed_timestamp = parse_iso8601(codex_message.timestamp_str);
        if (parsed_timestamp) {
          codex_message.timestamp = *parsed_timestamp;
          codex_message.has_timestamp = true;
        }
      }
      out.push_back(std::move(codex_message));
      continue;
    }
    // Queue-operation entries have no `message` object: the text lives in a
    // root-level `content` string. Only indexed when --include-queue-ops is
    // set; content-bearing enqueue/popAll surface, empty remove/dequeue are
    // dropped by extractQueueOpText. They count as role:user. Mirrors
    // search.rs.
    std::string_view doc_type;
    if (doc["type"].get_string().get(doc_type) == simdjson::SUCCESS &&
        doc_type == "queue-operation") {
      if (!include_queue_ops)
        continue;
      auto qtext = extractQueueOpText(doc);
      if (!qtext)
        continue;
      std::string_view qts;
      if (doc["timestamp"].get_string().get(qts) != simdjson::SUCCESS)
        qts = "";
      ScanMessage qm;
      qm.line_number = idx;
      qm.role = "user";
      qm.text_default = *qtext;
      qm.text_with_tools = *qtext;
      qm.is_only_tool_blocks = false;
      if (!qts.empty()) {
        qm.timestamp_str = std::string(qts);
        auto ts_opt = parse_iso8601(qm.timestamp_str);
        if (ts_opt) {
          qm.timestamp = *ts_opt;
          qm.has_timestamp = true;
        }
      }
      out.push_back(std::move(qm));
      continue;
    }
    simdjson::dom::object obj;
    if (doc["message"].get_object().get(obj) != simdjson::SUCCESS)
      continue;
    std::string_view role;
    if (obj["role"].get_string().get(role) != simdjson::SUCCESS || role.empty())
      continue;
    // Include ALL roles (user, assistant) — processFile handles role filtering
    auto content_res = obj["content"];
    if (content_res.error())
      continue;
    auto content = content_res.value();
    std::string_view ts_str;
    if (doc["timestamp"].get_string().get(ts_str) != simdjson::SUCCESS)
      ts_str = "";
    ScanMessage m;
    m.line_number = idx;
    m.role = std::string(role);
    m.text_default = extractText(content, false);
    if (extract_with_tools) {
      m.text_with_tools = extractText(content, true);
    }
    m.is_only_tool_blocks = isOnlyToolBlocks(content);
    if (!ts_str.empty()) {
      m.timestamp_str = std::string(ts_str);
      auto ts_opt = parse_iso8601(m.timestamp_str);
      if (ts_opt) {
        m.timestamp = *ts_opt;
        m.has_timestamp = true;
      }
    }
    out.push_back(std::move(m));
  }
  return out;
}

// === --cwd paths ===
// A lexically normalized absolute directory in its own path syntax (SPEC.md
// "--cwd paths"). Windows paths fold case with a fixed rule set on every host.

struct Location {
  bool windows = false;
  std::string root;
  std::vector<std::string> components;

  std::string key() const {
    const char *separator = windows ? "\\" : "/";
    std::string out = windows ? "w|" : "p|";
    out += root;
    out += separator;
    for (size_t i = 0; i < components.size(); ++i) {
      if (i != 0)
        out += separator;
      out += components[i];
    }
    return out;
  }
};

static uint32_t foldCodePoint(uint32_t code) {
  if ((code >= 0x41 && code <= 0x5A) || (code >= 0xC0 && code <= 0xD6) ||
      (code >= 0xD8 && code <= 0xDE))
    return code + 0x20;
  if ((code >= 0x100 && code <= 0x12F) || (code >= 0x132 && code <= 0x137) ||
      (code >= 0x14A && code <= 0x177))
    return code | 1;
  if (((code >= 0x139 && code <= 0x148) || (code >= 0x179 && code <= 0x17E)) &&
      code % 2 == 1)
    return code + 1;
  if (code == 0x178)
    return 0xFF;
  if ((code >= 0x391 && code <= 0x3A1) || (code >= 0x3A3 && code <= 0x3A9))
    return code + 0x20;
  if (code >= 0x400 && code <= 0x40F)
    return code + 0x50;
  if (code >= 0x410 && code <= 0x42F)
    return code + 0x20;
  return code;
}

// Decodes one well-formed UTF-8 sequence at `index`; returns its length, or 0
// when the bytes there are not valid UTF-8.
static size_t decodeCodePoint(std::string_view text, size_t index,
                              uint32_t &code) {
  const auto byte = [&](size_t offset) {
    return static_cast<unsigned char>(text[index + offset]);
  };
  const unsigned char lead = byte(0);
  size_t length = lead < 0x80 ? 1 : (lead >> 5) == 0x6 ? 2
                  : (lead >> 4) == 0xE                  ? 3
                  : (lead >> 3) == 0x1E                 ? 4
                                                        : 0;
  if (length == 0 || index + length > text.size())
    return 0;
  code = length == 1 ? lead : lead & (0xFFU >> (length + 1));
  for (size_t i = 1; i < length; ++i) {
    if ((byte(i) & 0xC0U) != 0x80U)
      return 0;
    code = (code << 6) | (byte(i) & 0x3FU);
  }
  return length;
}

static void appendCodePoint(std::string &out, uint32_t code) {
  if (code < 0x80) {
    out.push_back(static_cast<char>(code));
  } else if (code < 0x800) {
    out.push_back(static_cast<char>(0xC0 | (code >> 6)));
    out.push_back(static_cast<char>(0x80 | (code & 0x3F)));
  } else if (code < 0x10000) {
    out.push_back(static_cast<char>(0xE0 | (code >> 12)));
    out.push_back(static_cast<char>(0x80 | ((code >> 6) & 0x3F)));
    out.push_back(static_cast<char>(0x80 | (code & 0x3F)));
  } else {
    out.push_back(static_cast<char>(0xF0 | (code >> 18)));
    out.push_back(static_cast<char>(0x80 | ((code >> 12) & 0x3F)));
    out.push_back(static_cast<char>(0x80 | ((code >> 6) & 0x3F)));
    out.push_back(static_cast<char>(0x80 | (code & 0x3F)));
  }
}

static std::string foldWindows(std::string_view text) {
  std::string out;
  out.reserve(text.size());
  for (size_t index = 0; index < text.size();) {
    uint32_t code = 0;
    size_t length = decodeCodePoint(text, index, code);
    if (length == 0) {
      out.push_back(text[index++]);
      continue;
    }
    appendCodePoint(out, foldCodePoint(code));
    index += length;
  }
  return out;
}

static std::vector<std::string> splitComponents(std::string_view text,
                                                bool windows) {
  std::vector<std::string> parts(1);
  for (char character : text) {
    if (character == '/' || (windows && character == '\\'))
      parts.emplace_back();
    else
      parts.back().push_back(character);
  }
  return parts;
}

static Location makeLocation(bool windows, std::string_view root,
                             const std::vector<std::string> &components) {
  Location location;
  location.windows = windows;
  location.root = windows ? foldWindows(root) : std::string(root);
  for (const std::string &component : components) {
    if (component.empty() || component == ".")
      continue;
    if (component == "..") {
      if (!location.components.empty())
        location.components.pop_back();
      continue;
    }
    location.components.push_back(windows ? foldWindows(component) : component);
  }
  return location;
}

static bool isAsciiLetter(char character) {
  return (character >= 'a' && character <= 'z') ||
         (character >= 'A' && character <= 'Z');
}

static std::optional<Location> uncLocation(std::string_view text) {
  std::string_view rest = text.substr(2);
  if (!rest.empty() && (rest[0] == '/' || rest[0] == '\\'))
    return std::nullopt;
  std::vector<std::string> components;
  for (std::string &part : splitComponents(rest, true)) {
    if (!part.empty())
      components.push_back(std::move(part));
  }
  if (components.size() < 2)
    return std::nullopt;
  std::string root = "\\\\" + components[0] + "\\" + components[1];
  return makeLocation(true, root, {components.begin() + 2, components.end()});
}

// Every reading of an absolute path, or nullopt for a relative path. The first
// location is the literal reading; later ones are aliases: the Git Bash drive
// spelling (/c/...) and the UNC reading of a leading double slash.
static std::optional<std::vector<Location>>
absoluteLocations(std::string_view text) {
  if (text.size() >= 2 && isAsciiLetter(text[0]) && text[1] == ':') {
    if (text.size() == 2 || (text[2] != '/' && text[2] != '\\'))
      throw std::runtime_error("\"" + std::string(text) +
                               "\" names a drive without a directory; give "
                               "the full path");
    return std::vector<Location>{
        makeLocation(true, text.substr(0, 2), splitComponents(text.substr(3), true))};
  }
  std::vector<Location> readings;
  if (!text.empty() && text[0] == '/') {
    Location literal = makeLocation(false, "", splitComponents(text, false));
    readings.push_back(literal);
    if (!literal.components.empty()) {
      const std::string &first = literal.components[0];
      if (first.size() == 1 && isAsciiLetter(first[0])) {
        readings.push_back(
            makeLocation(true, first + ":",
                         {literal.components.begin() + 1,
                          literal.components.end()}));
      }
    }
  }
  if (text.substr(0, 2) == "//" || text.substr(0, 2) == "\\\\") {
    if (auto unc = uncLocation(text))
      readings.push_back(std::move(*unc));
  }
  if (!readings.empty())
    return readings;
  if (!text.empty() && text[0] == '\\')
    throw std::runtime_error("\"" + std::string(text) +
                             "\" starts with a backslash but names no drive "
                             "or UNC share");
  return std::nullopt;
}

static bool isBlank(std::string_view text) {
  return std::all_of(text.begin(), text.end(), [](unsigned char character) {
    return std::isspace(character) != 0;
  });
}

// The directories a --cwd value names, as normalized comparison keys.
struct CwdFilter {
  std::string spelling;
  std::vector<std::string> keys;

  // Relative values resolve against `invoking_directory` in that directory's
  // own path syntax. Throws when the value cannot be read as a path.
  static CwdFilter parse(const std::string &value,
                         const std::optional<std::string> &invoking_directory) {
    if (isBlank(value))
      throw std::runtime_error("value must not be empty");
    if (value.find('\0') != std::string::npos)
      throw std::runtime_error("value must not contain a NUL character");
    CwdFilter filter;
    filter.spelling = value;
    if (auto readings = absoluteLocations(value)) {
      for (const Location &reading : *readings)
        filter.keys.push_back(reading.key());
      return filter;
    }
    std::optional<std::vector<Location>> base;
    if (invoking_directory && !invoking_directory->empty())
      base = absoluteLocations(*invoking_directory);
    if (!base || base->empty())
      throw std::runtime_error(
          "\"" + value +
          "\" is relative and the working directory is not an absolute path");
    const Location &anchor = (*base)[0];
    std::vector<std::string> joined = anchor.components;
    for (std::string &part : splitComponents(value, anchor.windows))
      joined.push_back(std::move(part));
    filter.keys.push_back(makeLocation(anchor.windows, anchor.root, joined).key());
    return filter;
  }

  // True when a recorded directory, read literally, is one of the filter's
  // directories. A recorded path that is not absolute never matches.
  bool matches(std::string_view recorded) const {
    if (isBlank(recorded))
      return false;
    try {
      auto readings = absoluteLocations(recorded);
      if (!readings)
        return false;
      return std::find(keys.begin(), keys.end(), (*readings)[0].key()) !=
             keys.end();
    } catch (const std::runtime_error &) {
      return false;
    }
  }
};

// === Discovery ===

struct DiscoveredFile {
  fs::path path;
  std::string slug;
  std::string session_id;
  std::string host_root; // the effective root this file was discovered under
  TranscriptFormat format = TranscriptFormat::ClaudeCode;
  std::optional<std::string> session_title;
  std::optional<std::string> session_created_at;
  std::optional<std::string> session_updated_at;
};

struct KimiState {
  std::optional<std::string> id;
  std::optional<std::string> cwd;
  std::optional<std::string> title;
  std::optional<std::string> created_at;
  std::optional<std::string> updated_at;
};

static KimiState readKimiState(const fs::path &session_dir) {
  KimiState state;
  std::ifstream in(session_dir / "state.json");
  if (!in)
    return state;
  std::ostringstream buf;
  buf << in.rdbuf();
  std::string body = buf.str();
  if (body.empty())
    return state;
  simdjson::dom::parser parser;
  simdjson::padded_string padded(body);
  simdjson::dom::element doc;
  if (parser.parse(padded).get(doc) != simdjson::SUCCESS)
    return state;
  simdjson::dom::object obj;
  if (doc.get_object().get(obj) != simdjson::SUCCESS)
    return state;
  auto read_non_empty = [&](const char *key) -> std::optional<std::string> {
    std::string_view sv;
    if (obj[key].get_string().get(sv) == simdjson::SUCCESS && !sv.empty())
      return std::string(sv);
    return std::nullopt;
  };
  state.id = read_non_empty("id");
  state.cwd = read_non_empty("cwd");
  if (!state.cwd)
    state.cwd = read_non_empty("workDir");
  state.title = read_non_empty("title");
  simdjson::dom::element elem;
  if (obj["createdAt"].get(elem) == simdjson::SUCCESS)
    state.created_at = parseKimiStateTimestamp(elem);
  if (obj["updatedAt"].get(elem) == simdjson::SUCCESS)
    state.updated_at = parseKimiStateTimestamp(elem);
  return state;
}

struct KimiDiscoveryCtx {
  std::string host_root;
  std::optional<double> since;
  const CwdFilter *cwd_filter = nullptr;
  std::unordered_set<std::string> *claimed = nullptr;
  std::vector<DiscoveredFile> *out = nullptr;
};

static void collectKimiSessionWires(const fs::path &session_dir,
                                    const std::string &session_id,
                                    const std::string &cwd,
                                    const KimiState &state,
                                    KimiDiscoveryCtx &ctx) {
  if (ctx.cwd_filter && !ctx.cwd_filter->matches(cwd))
    return;
  std::error_code agents_ec;
  for (const auto &agent :
       fs::directory_iterator(session_dir / "agents", agents_ec)) {
    std::error_code type_ec;
    auto st = agent.symlink_status(type_ec);
    if (type_ec || !fs::is_directory(st))
      continue;
    fs::path wire_path = agent.path() / "wire.jsonl";
    auto wire_st = fs::symlink_status(wire_path, type_ec);
    if (type_ec || !fs::is_regular_file(wire_st))
      continue;
    fs::directory_entry wire_entry(wire_path, type_ec);
    if (ctx.since && !type_ec && walker::entry_mtime_before(wire_entry, *ctx.since))
      continue;
    std::error_code canon_ec;
    fs::path canonical = fs::canonical(wire_path, canon_ec);
    std::string key = "kimi:";
    key.append(canon_ec ? wire_path.string() : canonical.string());
    if (!ctx.claimed->insert(std::move(key)).second)
      continue;
    DiscoveredFile file;
    file.path = std::move(wire_path);
    file.slug = cwd;
    file.session_id = session_id;
    file.host_root = ctx.host_root;
    file.format = TranscriptFormat::KimiCode;
    file.session_title = state.title;
    file.session_created_at = state.created_at;
    file.session_updated_at = state.updated_at;
    ctx.out->push_back(std::move(file));
  }
}

static std::vector<DiscoveredFile>
discoverKimiFiles(const TranscriptRoot &root, std::optional<double> since,
                  const CwdFilter *cwd_filter,
                  std::unordered_set<std::string> &claimed) {
  std::vector<DiscoveredFile> out;
  KimiDiscoveryCtx ctx{root.path.string(), since, cwd_filter, &claimed, &out};
  std::ifstream index_in(root.path / "session_index.jsonl");
  if (index_in) {
    simdjson::dom::parser parser;
    std::string line;
    while (std::getline(index_in, line)) {
      if (line.empty())
        continue;
      simdjson::padded_string padded(line);
      simdjson::dom::element doc;
      if (parser.parse(padded).get(doc) != simdjson::SUCCESS)
        continue;
      simdjson::dom::object row;
      if (doc.get_object().get(row) != simdjson::SUCCESS)
        continue;
      std::string_view session_id, session_dir_sv;
      if (row["sessionId"].get_string().get(session_id) != simdjson::SUCCESS ||
          session_id.empty() ||
          row["sessionDir"].get_string().get(session_dir_sv) !=
              simdjson::SUCCESS ||
          session_dir_sv.empty())
        continue;
      fs::path session_dir{std::string(session_dir_sv)};
      std::error_code dir_ec;
      if (!fs::is_directory(session_dir, dir_ec))
        continue;
      KimiState state = readKimiState(session_dir);
      std::string cwd;
      if (state.cwd) {
        cwd = *state.cwd;
      } else {
        std::string_view work_dir;
        if (row["workDir"].get_string().get(work_dir) == simdjson::SUCCESS &&
            !work_dir.empty())
          cwd.assign(work_dir);
      }
      collectKimiSessionWires(session_dir, std::string(session_id), cwd, state,
                              ctx);
    }
  }
  std::error_code sessions_ec;
  for (const auto &wd :
       fs::directory_iterator(root.path / "sessions", sessions_ec)) {
    std::error_code wd_ec;
    if (!fs::is_directory(wd.symlink_status(wd_ec)) || wd_ec)
      continue;
    std::error_code s_ec;
    for (const auto &entry : fs::directory_iterator(wd.path(), s_ec)) {
      std::error_code e_ec;
      if (!fs::is_directory(entry.symlink_status(e_ec)) || e_ec)
        continue;
      std::string name = entry.path().filename().string();
      if (name.size() <= 8 || name.compare(0, 8, "session_") != 0)
        continue;
      std::string suffix = name.substr(8);
      KimiState state = readKimiState(entry.path());
      std::string session_id = state.id ? *state.id : suffix;
      std::string cwd = state.cwd ? *state.cwd : std::string();
      collectKimiSessionWires(entry.path(), session_id, cwd, state, ctx);
    }
  }
  return out;
}

static bool isNumericDateComponent(const fs::path &path,
                                   std::size_t expected_length) {
  const std::string name = path.filename().string();
  return name.size() == expected_length &&
         std::all_of(name.begin(), name.end(),
                     [](unsigned char character) {
                       return character >= '0' && character <= '9';
                     });
}

// Shared fused walk (discovery.hpp): parents + subagents in one pass per
// slug dir, per-call error_codes, and the same mtime conversion as every
// other mode (the old local mtimeAtOrAfter used fractional seconds while
// common.hpp truncates - a latent cross-mode divergence, now gone).
static std::vector<DiscoveredFile>
discoverQwenFiles(const TranscriptRoot &root, std::optional<double> since) {
  std::vector<DiscoveredFile> out;
  std::error_code project_error;
  for (const auto &project : fs::directory_iterator(root.path, project_error)) {
    std::error_code type_error;
    if (!project.is_directory(type_error))
      continue;
    std::string slug = project.path().filename().string();
    std::error_code chat_error;
    for (const auto &chat : fs::directory_iterator(project.path() / "chats", chat_error)) {
      std::error_code file_error;
      if (!chat.is_regular_file(file_error) || chat.path().extension() != ".jsonl")
        continue;
      if (since && walker::entry_mtime_before(chat, *since))
        continue;
      DiscoveredFile file;
      file.path = chat.path();
      file.slug = slug;
      file.session_id = chat.path().stem().string();
      file.host_root = root.path.string();
      file.format = TranscriptFormat::QwenCode;
      out.push_back(std::move(file));
    }
  }
  return out;
}

static std::vector<DiscoveredFile>
discoverCodexFiles(const TranscriptRoot &root, std::optional<double> since,
                   const CwdFilter *cwd_filter) {
  std::vector<DiscoveredFile> out;
  std::error_code year_iterator_error;
  for (const auto &year :
       fs::directory_iterator(root.path, year_iterator_error)) {
    std::error_code year_type_error;
    if (!year.is_directory(year_type_error) ||
        !isNumericDateComponent(year.path(), 4))
      continue;
    std::error_code month_iterator_error;
    for (const auto &month :
         fs::directory_iterator(year.path(), month_iterator_error)) {
      std::error_code month_type_error;
      if (!month.is_directory(month_type_error) ||
          !isNumericDateComponent(month.path(), 2))
        continue;
      std::error_code day_iterator_error;
      for (const auto &day :
           fs::directory_iterator(month.path(), day_iterator_error)) {
        std::error_code day_type_error;
        if (!day.is_directory(day_type_error) ||
            !isNumericDateComponent(day.path(), 2))
          continue;
        std::error_code rollout_iterator_error;
        for (const auto &rollout :
             fs::directory_iterator(day.path(), rollout_iterator_error)) {
          std::error_code rollout_type_error;
          if (!rollout.is_regular_file(rollout_type_error))
            continue;
          std::string name = rollout.path().filename().string();
          if (name.size() < 14 || name.compare(0, 8, "rollout-") != 0 ||
              name.compare(name.size() - 6, 6, ".jsonl") != 0)
            continue;
          if (since && walker::entry_mtime_before(rollout, *since))
            continue;

          std::ifstream input(rollout.path());
          std::string first_line;
          if (!input || !std::getline(input, first_line) || first_line.empty())
            continue;
          simdjson::dom::parser parser;
          simdjson::padded_string padded(first_line);
          simdjson::dom::element metadata;
          if (parser.parse(padded).get(metadata) != simdjson::SUCCESS)
            continue;
          std::string_view metadata_type;
          if (metadata["type"].get_string().get(metadata_type) !=
                  simdjson::SUCCESS ||
              metadata_type != "session_meta")
            continue;
          simdjson::dom::object payload;
          if (metadata["payload"].get_object().get(payload) !=
              simdjson::SUCCESS)
            continue;
          std::string_view cwd;
          if (payload["cwd"].get_string().get(cwd) != simdjson::SUCCESS)
            continue;
          if (cwd_filter && !cwd_filter->matches(cwd))
            continue;
          std::string_view session_id;
          if (payload["session_id"].get_string().get(session_id) !=
                  simdjson::SUCCESS &&
              payload["id"].get_string().get(session_id) != simdjson::SUCCESS)
            continue;

          DiscoveredFile discovered;
          discovered.path = rollout.path();
          discovered.slug = std::string(cwd);
          discovered.session_id = std::string(session_id);
          discovered.host_root = root.path.string();
          discovered.format = TranscriptFormat::Codex;
          out.push_back(std::move(discovered));
        }
      }
    }
  }
  return out;
}

static std::vector<DiscoveredFile>
discoverFiles(const TranscriptRoot &root, std::optional<double> since,
              const CwdFilter *cwd_filter,
              std::unordered_set<std::string> &claimed) {
  if (root.format == TranscriptFormat::Codex)
    return discoverCodexFiles(root, since, cwd_filter);
  if (root.format == TranscriptFormat::QwenCode)
    return discoverQwenFiles(root, since);
  if (root.format == TranscriptFormat::KimiCode)
    return discoverKimiFiles(root, since, cwd_filter, claimed);

  std::vector<DiscoveredFile> out;
  walker::for_each_transcript(
      std::vector<walker::ResolvedRoot>{{root.path, root.from_archive}},
      nullptr,
      [&](const fs::path &, const std::string &slug,
          const std::string &session_id, const std::string &agent_id,
          const fs::directory_entry &entry) {
        if (since && walker::entry_mtime_before(entry, *since))
          return;
        std::string key = slug;
        key.push_back('\0');
        key.append(session_id);
        key.push_back('\0');
        key.append(agent_id);
        if (!claimed.insert(std::move(key)).second)
          return;
        DiscoveredFile df;
        df.path = entry.path();
        df.slug = slug;
        df.session_id = session_id;
        df.host_root = root.path.string();
        df.format = TranscriptFormat::ClaudeCode;
        out.push_back(std::move(df));
      });
  return out;
}

// True when any record of a Claude or Qwen transcript carries a top-level
// `cwd` naming the filter's directory. Reads the whole file through the
// archive-aware loader, independent of the literal-text prefilter.
static bool transcriptRecordsDirectory(const fs::path &path,
                                       const CwdFilter &filter) {
  auto loaded = walker::load_transcript(path);
  if (!loaded)
    return false;
  std::string_view data(loaded->data(), loaded->size());
  simdjson::dom::parser parser;
  size_t start = 0;
  while (start <= data.size()) {
    size_t end = data.find('\n', start);
    if (end == std::string_view::npos)
      end = data.size();
    std::string_view line = data.substr(start, end - start);
    start = end + 1;
    if (line.find("\"cwd\"") == std::string_view::npos)
      continue;
    simdjson::dom::element record;
    if (parser.parse(line.data(), line.size()).get(record) != simdjson::SUCCESS)
      continue;
    std::string_view recorded;
    if (record["cwd"].get_string().get(recorded) == simdjson::SUCCESS &&
        filter.matches(recorded))
      return true;
  }
  return false;
}

// Keeps Codex files (already matched on their session metadata) and the Claude
// and Qwen files whose records name the filter's directory.
static std::vector<DiscoveredFile>
selectByRecordedDirectory(std::vector<DiscoveredFile> files,
                          const CwdFilter &filter) {
  std::vector<DiscoveredFile> kept;
  for (DiscoveredFile &file : files) {
    if (file.format == TranscriptFormat::Codex ||
        file.format == TranscriptFormat::KimiCode ||
        transcriptRecordsDirectory(file.path, filter))
      kept.push_back(std::move(file));
  }
  return kept;
}

// === Pattern matching ===

static bool roleMatches(const std::string &filter, const std::string &role) {
  return filter == "both" || filter == role;
}

// === Snippet generation ===

// Nudge `idx` forward to the next UTF-8 character boundary (mirrors Rust's
// str::is_char_boundary walk in search.rs). A byte is a continuation byte iff
// its top two bits are 10 (0x80..0xBF); idx == size() is always a boundary.
// Without this, a snippet cut can split a multibyte codepoint and emit invalid
// UTF-8 into the JSON `snippet` field. See SPEC.md "Snippet boundaries".
static size_t nudgeCharBoundary(std::string_view text, size_t idx) {
  while (idx < text.size() &&
         (static_cast<unsigned char>(text[idx]) & 0xC0U) == 0x80U) {
    ++idx;
  }
  return idx;
}

static size_t nudgeToWhitespace(std::string_view text, size_t cut,
                                int direction, size_t max_nudge) {
  if (cut == 0 || cut >= text.size())
    return cut;
  if (direction < 0) {
    size_t lo = cut > max_nudge ? cut - max_nudge : 0;
    for (size_t i = cut; i > lo; --i) {
      if (i > 0 && std::isspace((unsigned char)text[i - 1]))
        return i;
    }
  } else {
    size_t hi = (cut + max_nudge) < text.size() ? cut + max_nudge : text.size();
    for (size_t i = cut; i < hi; ++i) {
      if (std::isspace((unsigned char)text[i]))
        return i;
    }
  }
  return cut;
}

static std::string makeSnippet(std::string_view text,
                               std::pair<size_t, size_t> first_match,
                               uint32_t snippet_chars) {
  size_t half = snippet_chars / 2;
  size_t mstart = first_match.first;
  size_t mend = first_match.second;
  size_t raw_lo = mstart > half ? mstart - half : 0;
  size_t raw_hi = std::min(mend + half, text.size());
  size_t lo = nudgeCharBoundary(text, raw_lo);
  size_t hi = nudgeCharBoundary(text, raw_hi);
  if (lo > 0)
    lo = nudgeToWhitespace(text, lo, -1, 20);
  if (hi < text.size())
    hi = nudgeToWhitespace(text, hi, 1, 20);
  lo = nudgeCharBoundary(text, lo);
  hi = nudgeCharBoundary(text, hi);
  return std::string(text.substr(lo, hi - lo));
}

// === Context ===

struct Ctx {
  std::string role, text, ts;
};

static std::pair<std::vector<Ctx>, std::vector<Ctx>>
buildContextTurns(const std::vector<ScanMessage> &messages, size_t hit_idx,
                  uint32_t context_n) {
  if (context_n == 0)
    return {{}, {}};
  size_t n = context_n;
  std::vector<Ctx> before, after;
  size_t start = hit_idx > n ? hit_idx - n : 0;
  for (size_t i = start; i < hit_idx; ++i) {
    before.push_back({messages[i].role, messages[i].text_default,
                      messages[i].timestamp_str});
  }
  size_t end = std::min(hit_idx + 1 + n, messages.size());
  for (size_t i = hit_idx + 1; i < end; ++i) {
    after.push_back({messages[i].role, messages[i].text_default,
                     messages[i].timestamp_str});
  }
  return {before, after};
}

// === Hit ===

struct Hit {
  double timestamp;
  std::string timestamp_str;
  std::string session_id;
  std::string cwd_slug;
  std::string host_root;
  std::string file_path;
  uint32_t line_number;
  std::string role;
  std::string snippet;
  std::vector<std::pair<size_t, size_t>> match_offsets;
  std::vector<Ctx> context_before;
  std::vector<Ctx> context_after;
  std::optional<std::string> session_title;
  std::optional<std::string> session_created_at;
  std::optional<std::string> session_updated_at;
};

// Newest first, then session id, line number and file path (SPEC "Ordering").
// The path is compared bytewise and makes the order total: one session can sit
// under several project folders, and workers finish in any order.
static bool hitPrecedes(const Hit &a, const Hit &b) {
  if (a.timestamp != b.timestamp)
    return a.timestamp > b.timestamp;
  if (a.session_id != b.session_id)
    return a.session_id < b.session_id;
  if (a.line_number != b.line_number)
    return a.line_number < b.line_number;
  return a.file_path < b.file_path;
}

// === JSON escaping ===
// The shared escaper lives in json_writer.hpp (walker::write_json_string);
// calls below resolve to it unqualified via the enclosing walker namespace.

// === Args ===

struct Args {
  std::string pattern;
  bool regex = false;
  bool case_sensitive = false;
  std::string role = "both";
  std::optional<double> since;
  std::optional<double> until;
  std::optional<std::string> cwd_value;
  std::optional<CwdFilter> cwd;
  bool any_cwd = false;
  uint32_t context = 1;
  uint32_t limit = 50;
  bool count_only = false;
  bool include_tool_blocks = false;
  bool include_queue_ops = false;
  std::string format = "pretty";
  uint32_t snippet_chars = 240;
  std::optional<TranscriptFormat> transcript_format;
  std::optional<fs::path> projects_root;
  std::vector<fs::path> extra_projects_roots;
  std::vector<fs::path> archive_roots;
  bool read_config = true;
  double now = 0;
};

static double parseTimeArg(const std::string &s, double now) {
  std::string trimmed = s;
  while (!trimmed.empty() && std::isspace((unsigned char)trimmed.front()))
    trimmed.erase(trimmed.begin());
  while (!trimmed.empty() && std::isspace((unsigned char)trimmed.back()))
    trimmed.pop_back();
  if (trimmed.empty())
    throw std::runtime_error("empty value");
  char last = trimmed.back();
  if (last == 'd' || last == 'h' || last == 'm' || last == 's') {
    std::string head = trimmed.substr(0, trimmed.size() - 1);
    if (!head.empty() &&
        head.find_first_not_of("0123456789.") == std::string::npos) {
      double n = std::stod(head);
      double mult = last == 'd'   ? 86400.0
                    : last == 'h' ? 3600.0
                    : last == 'm' ? 60.0
                                  : 1.0;
      return now - n * mult;
    }
  }
  auto ts = parse_iso8601(trimmed);
  if (!ts)
    throw std::runtime_error("not RFC3339 or relative: " + trimmed);
  return *ts;
}

static Args parseArgs(const std::vector<std::string> &raw) {
  Args args;
  std::optional<double> now_override;
  std::optional<std::string> since_raw, until_raw;

  for (size_t i = 0; i < raw.size(); ++i) {
    const auto &s = raw[i];
    if (s == "--regex")
      args.regex = true;
    else if (s == "--case-sensitive")
      args.case_sensitive = true;
    else if (s == "--role") {
      if (++i >= raw.size())
        throw std::runtime_error("--role needs a value");
      args.role = raw[i];
      if (args.role != "user" && args.role != "assistant" &&
          args.role != "both")
        throw std::runtime_error("--role: invalid value " + args.role +
                                 "; expected user|assistant|both");
    } else if (s == "--since") {
      if (++i >= raw.size())
        throw std::runtime_error("--since needs a value");
      since_raw = raw[i];
    } else if (s == "--until") {
      if (++i >= raw.size())
        throw std::runtime_error("--until needs a value");
      until_raw = raw[i];
    } else if (s == "--cwd") {
      if (++i >= raw.size())
        throw std::runtime_error("--cwd needs a value");
      args.cwd_value = raw[i];
    } else if (s == "--any-cwd")
      args.any_cwd = true;
    else if (s == "--context") {
      if (++i >= raw.size())
        throw std::runtime_error("--context needs a value");
      try {
        args.context = (uint32_t)std::stoul(raw[i]);
      } catch (...) {
        throw std::runtime_error("--context: invalid value");
      }
    } else if (s == "--limit") {
      if (++i >= raw.size())
        throw std::runtime_error("--limit needs a value");
      try {
        args.limit = (uint32_t)std::stoul(raw[i]);
      } catch (...) {
        throw std::runtime_error("--limit: invalid value");
      }
    } else if (s == "--count-only")
      args.count_only = true;
    else if (s == "--include-tool-blocks")
      args.include_tool_blocks = true;
    else if (s == "--include-queue-ops")
      args.include_queue_ops = true;
    else if (s == "--format") {
      if (++i >= raw.size())
        throw std::runtime_error("--format needs a value");
      args.format = raw[i];
      if (args.format != "pretty" && args.format != "jsonl")
        throw std::runtime_error("--format: invalid value " + args.format +
                                 "; expected pretty|jsonl");
    } else if (s == "--snippet-chars") {
      if (++i >= raw.size())
        throw std::runtime_error("--snippet-chars needs a value");
      try {
        args.snippet_chars = (uint32_t)std::stoul(raw[i]);
      } catch (...) {
        throw std::runtime_error("--snippet-chars: invalid value");
      }
    } else if (s == "--transcript-format") {
      if (++i >= raw.size())
        throw std::runtime_error("--transcript-format needs a value");
      if (raw[i] == "claude-code")
        args.transcript_format = TranscriptFormat::ClaudeCode;
      else if (raw[i] == "codex")
        args.transcript_format = TranscriptFormat::Codex;
      else if (raw[i] == "qwen-code")
        args.transcript_format = TranscriptFormat::QwenCode;
      else if (raw[i] == "kimi-code")
        args.transcript_format = TranscriptFormat::KimiCode;
      else
        throw std::runtime_error(
            "--transcript-format: invalid value " + raw[i] +
            "; expected claude-code|codex|qwen-code|kimi-code");
    } else if (s == "--projects-root") {
      if (++i >= raw.size())
        throw std::runtime_error("--projects-root needs a value");
      args.projects_root = fs::path(raw[i]);
    } else if (s == "--now") {
      if (++i >= raw.size())
        throw std::runtime_error("--now needs a value");
      try {
        now_override = std::stod(raw[i]);
      } catch (...) {
        throw std::runtime_error("--now: invalid value");
      }
    } else if (s == "--extra-projects-root") {
      if (++i >= raw.size())
        throw std::runtime_error("--extra-projects-root needs a value");
      args.extra_projects_roots.push_back(fs::path(raw[i]));
    } else if (s == "--archive-root") {
      if (++i >= raw.size())
        throw std::runtime_error("--archive-root needs a value");
      args.archive_roots.push_back(fs::path(raw[i]));
    } else if (s == "--no-config") {
      args.read_config = false;
    } else if (s.rfind("--", 0) == 0)
      throw std::runtime_error("unknown flag: " + s);
    else {
      if (!args.pattern.empty())
        throw std::runtime_error("unexpected positional argument: " + s);
      args.pattern = s;
    }
  }

  if (args.pattern.empty())
    throw std::runtime_error("pattern must be non-empty");
  // cwd empty + any_cwd set -> match all cwds (the default; nothing to do
  // here).
  if (args.cwd_value && args.any_cwd)
    throw std::runtime_error("--cwd and --any-cwd are mutually exclusive");
  if (args.cwd_value) {
    std::error_code directory_error;
    fs::path invoking = fs::current_path(directory_error);
    std::optional<std::string> invoking_text;
    if (!directory_error)
      invoking_text = invoking.string();
    try {
      args.cwd = CwdFilter::parse(*args.cwd_value, invoking_text);
    } catch (const std::runtime_error &error) {
      throw std::runtime_error(std::string("--cwd: ") + error.what());
    }
  }
  args.now = now_override.value_or(current_unix());
  if (since_raw)
    args.since = parseTimeArg(*since_raw, args.now);
  if (until_raw)
    args.until = parseTimeArg(*until_raw, args.now);
  return args;
}

// Compile an ECMAScript regex with subject-only ^/$ by default and multiline
// anchors on an explicit leading (?m) (see SPEC.md "Regex semantics" and
// regex_anchors.hpp).
struct CompiledRegex {
  std::regex expression;
  bool multiline = false;
};

using AnchorDialect = LineAnchorDialect<std::regex>;

static CompiledRegex compileRegex(std::string_view pattern,
                                  bool case_sensitive) {
  auto flags = std::regex::ECMAScript;
  if (!case_sensitive)
    flags |= std::regex::icase;
  constexpr std::string_view multiline_prefix = "(?m)";
  bool multiline = pattern.starts_with(multiline_prefix);
  if (multiline)
    pattern.remove_prefix(multiline_prefix.size());
  return {AnchorDialect::compile(pattern, flags, multiline), multiline};
}

// === Matcher ===
//
// MSVC's std::regex is materially slow even for trivial literal patterns,
// and the default search invocation is a literal substring (regex_replace
// escapes regex meta-chars at search.cpp:run). Use a small Matcher that
// branches: literal substring fast path (std::string_view::find for
// case-sensitive, std::search + tolower comparator for case-insensitive)
// and std::regex only when --regex was passed.
//
// Non-overlapping match semantics match std::sregex_iterator (advance by
// match length after each hit).
struct Matcher {
  bool is_regex = false;
  bool case_sensitive = false;
  std::string pattern; // literal pattern when !is_regex
  CompiledRegex re;    // compiled regex when is_regex
  // Literal-pattern accelerators (set by run() for !is_regex):
  bool ascii_literal = false; // pattern is pure ASCII -> memchr fast path
  std::string pattern_lower;  // ASCII-lowercased pattern
  LiteralPrefilter prefilter; // whole-file raw-byte skip (see scanFile)

  std::vector<std::pair<size_t, size_t>> find_all(std::string_view text) const {
    std::vector<std::pair<size_t, size_t>> out;
    if (is_regex) {
      using Iterator = AnchorDialect::Iterator;
      const Iterator begin = AnchorDialect::iterator(text.data(), re.multiline);
      const Iterator end =
          AnchorDialect::iterator(text.data() + text.size(), re.multiline);
      for (auto it = std::regex_iterator<Iterator>(begin, end, re.expression);
           it != std::regex_iterator<Iterator>(); ++it) {
        const char *first = AnchorDialect::position((*it)[0].first);
        const char *last = AnchorDialect::position((*it)[0].second);
        out.emplace_back(static_cast<size_t>(first - text.data()),
                         static_cast<size_t>(last - text.data()));
      }
      return out;
    }
    if (pattern.empty() || text.size() < pattern.size())
      return out;
    if (case_sensitive) {
      size_t pos = 0;
      while (true) {
        size_t hit = text.find(pattern, pos);
        if (hit == std::string_view::npos)
          break;
        out.emplace_back(hit, hit + pattern.size());
        pos = hit + pattern.size();
      }
    } else if (ascii_literal) {
      // memchr candidate scan on the first byte (both cases), window compare
      // per candidate. Replaces std::search's per-position tolower comparator
      // (O(n*m) with two tolower calls per byte) for the dominant ASCII case;
      // byte-identical match semantics (bytes >= 0x80 compare raw both ways).
      size_t n = pattern_lower.size();
      const char *base = text.data();
      unsigned char b0 = static_cast<unsigned char>(pattern_lower[0]);
      unsigned char b0_upper =
          static_cast<unsigned char>(std::toupper(static_cast<int>(b0)));
      size_t last_start = text.size() - n;
      size_t pos = 0;
      while (pos <= last_start) {
        size_t remaining = text.size() - pos;
        const char *c1 =
            static_cast<const char *>(memchr(base + pos, b0, remaining));
        const char *c2 = (b0_upper != b0)
                             ? static_cast<const char *>(
                                   memchr(base + pos, b0_upper, remaining))
                             : nullptr;
        const char *cand = (c1 && c2) ? (c1 < c2 ? c1 : c2) : (c1 ? c1 : c2);
        if (!cand)
          break;
        size_t i = static_cast<size_t>(cand - base);
        if (i > last_start)
          break;
        bool match = true;
        for (size_t j = 0; j < n; ++j) {
          unsigned char hb = static_cast<unsigned char>(base[i + j]);
          if (static_cast<char>(std::tolower(static_cast<int>(hb))) !=
              pattern_lower[j]) {
            match = false;
            break;
          }
        }
        if (match) {
          out.emplace_back(i, i + n);
          pos = i + n; // non-overlapping, like std::sregex_iterator
        } else {
          pos = i + 1;
        }
      }
    } else {
      auto eq = [](unsigned char a, unsigned char b) {
        return std::tolower(a) == std::tolower(b);
      };
      auto begin = text.begin();
      auto cursor = begin;
      while (true) {
        auto it =
            std::search(cursor, text.end(), pattern.begin(), pattern.end(), eq);
        if (it == text.end())
          break;
        size_t hit = static_cast<size_t>(it - begin);
        out.emplace_back(hit, hit + pattern.size());
        cursor = it + pattern.size();
      }
    }
    return out;
  }
};

// === File processing ===

static std::vector<Hit> processFile(const DiscoveredFile &f, const Args &args,
                                    const Matcher &matcher) {
  auto messages = scanFile(f.path, f.format, args.include_tool_blocks,
                           args.include_queue_ops, &matcher.prefilter);
  std::vector<Hit> hits;
  for (size_t idx = 0; idx < messages.size(); ++idx) {
    auto &m = messages[idx];
    if (!roleMatches(args.role, m.role))
      continue;
    if (!args.include_tool_blocks && m.is_only_tool_blocks)
      continue;
    if ((args.since || args.until) && !m.has_timestamp)
      continue;
    if (args.since && m.timestamp < *args.since)
      continue;
    if (args.until && m.timestamp > *args.until)
      continue;
    std::string_view text =
        args.include_tool_blocks
            ? std::string_view(m.text_with_tools.data(),
                               m.text_with_tools.size())
            : std::string_view(m.text_default.data(), m.text_default.size());
    if (text.empty())
      continue;

    std::vector<std::pair<size_t, size_t>> matches = matcher.find_all(text);
    if (matches.empty())
      continue;

    std::string snip = makeSnippet(text, matches[0], args.snippet_chars);
    std::vector<std::pair<size_t, size_t>> snippet_matches =
        matcher.find_all(snip);

    auto [ctx_before, ctx_after] =
        buildContextTurns(messages, idx, args.context);

    Hit h;
    h.timestamp = m.has_timestamp ? m.timestamp : 0.0;
    h.timestamp_str = m.timestamp_str;
    h.session_id = f.session_id;
    h.cwd_slug = f.slug;
    h.host_root = f.host_root;
    // SPEC "`file_path` spelling": cleaned lexically, as Go emits it.
    h.file_path = f.path.lexically_normal().string();
    h.line_number = m.line_number;
    h.role = m.role;
    h.snippet = snip;
    h.match_offsets = snippet_matches;
    h.context_before = ctx_before;
    h.context_after = ctx_after;
    h.session_title = f.session_title;
    h.session_created_at = f.session_created_at;
    h.session_updated_at = f.session_updated_at;
    hits.push_back(std::move(h));
  }
  return hits;
}

// === Output ===

static void writeCtxArray(std::ostream &os, const std::vector<Ctx> &ctx) {
  os.put('[');
  for (size_t i = 0; i < ctx.size(); ++i) {
    if (i > 0)
      os << ',';
    os << "{\"role\":";
    write_json_string(os, ctx[i].role);
    os << ",\"text\":";
    write_json_string(os, ctx[i].text);
    os << ",\"timestamp\":";
    write_json_string(os, ctx[i].ts);
    os << '}';
  }
  os << ']';
}

static void writeHit(std::ostream &os, const Hit &h) {
  os << "{\"type\":\"hit\",";
  os << "\"session_id\":";
  write_json_string(os, h.session_id);
  os << ",\"cwd_slug\":";
  write_json_string(os, h.cwd_slug);
  os << ",\"host_root\":";
  write_json_string(os, h.host_root);
  os << ",\"file_path\":";
  write_json_string(os, h.file_path);
  os << ",\"line_number\":" << h.line_number;
  os << ",\"timestamp\":";
  write_json_string(os, h.timestamp_str);
  os << ",\"role\":";
  write_json_string(os, h.role);
  os << ",\"snippet\":";
  write_json_string(os, h.snippet);
  os << ",\"match_offsets\":[";
  for (size_t i = 0; i < h.match_offsets.size(); ++i) {
    if (i > 0)
      os << ',';
    os << '[' << h.match_offsets[i].first << ',' << h.match_offsets[i].second
       << ']';
  }
  os << "],\"context_before\":";
  writeCtxArray(os, h.context_before);
  os << ",\"context_after\":";
  writeCtxArray(os, h.context_after);
  if (h.session_title) {
    os << ",\"session_title\":";
    write_json_string(os, *h.session_title);
  }
  if (h.session_created_at) {
    os << ",\"session_created_at\":";
    write_json_string(os, *h.session_created_at);
  }
  if (h.session_updated_at) {
    os << ",\"session_updated_at\":";
    write_json_string(os, *h.session_updated_at);
  }
  os << "}";
}

static void writeSummary(std::ostream &os, size_t hits_count, size_t sessions,
                         size_t roots, size_t files, bool truncated,
                         long long elapsed_ms) {
  os << "{\"type\":\"summary\",";
  os << "\"hits\":" << hits_count;
  os << ",\"sessions_matched\":" << sessions;
  os << ",\"roots_walked\":" << roots;
  os << ",\"files_walked\":" << files;
  os << ",\"truncated\":" << (truncated ? "true" : "false");
  os << ",\"elapsed_ms\":" << elapsed_ms;
  os << "}";
}

// === Top-level ===

int run(const std::vector<std::string> &argv) {
  auto started = std::chrono::steady_clock::now();

  Args args;
  try {
    args = parseArgs(argv);
  } catch (const std::exception &e) {
    std::cerr << "walker: search: " << e.what() << "\n";
    return 2;
  }

  // Build matcher. Literal patterns get the fast substring path; --regex
  // compiles std::regex with the requested case-sensitivity. We compile
  // regex up-front (rather than per-file) so a bad pattern fails once.
  Matcher matcher;
  matcher.is_regex = args.regex;
  matcher.case_sensitive = args.case_sensitive;
  matcher.prefilter = LiteralPrefilter::build(
      args.pattern, args.regex, args.case_sensitive, args.include_tool_blocks);
  if (!args.regex) {
    matcher.pattern = args.pattern;
    matcher.ascii_literal =
        !args.case_sensitive &&
        std::all_of(args.pattern.begin(), args.pattern.end(),
                    [](unsigned char b) { return b < 0x80; }) &&
        !args.pattern.empty();
    if (matcher.ascii_literal) {
      matcher.pattern_lower.reserve(args.pattern.size());
      for (unsigned char b : args.pattern)
        matcher.pattern_lower.push_back(
            static_cast<char>(std::tolower(static_cast<int>(b))));
    }
  } else {
    try {
      matcher.re = compileRegex(args.pattern, args.case_sensitive);
    } catch (const std::exception &e) {
      std::cerr << "walker: search: bad regex: " << e.what() << "\n";
      return 2;
    }
  }

  // Discover files across all effective roots (primary + CLI extras + config
  // extras from ~/.claude/walker-roots.json). Each DiscoveredFile carries the
  // root it came from as host_root. Mirrors events.cpp / search.rs; the
  // perf-pass-2 search rewrite dropped this multi-root resolution.
  const CwdFilter *cwd_filter = args.cwd ? &*args.cwd : nullptr;
  std::vector<TranscriptRoot> roots = walker::resolve_search_roots(
      args.projects_root, args.extra_projects_roots, args.archive_roots,
      args.read_config);
  if (args.transcript_format) {
    roots.erase(std::remove_if(roots.begin(), roots.end(), [&](const auto &root) {
      return root.format != *args.transcript_format;
    }), roots.end());
  }
  std::vector<DiscoveredFile> files;
  std::unordered_set<std::string> claimed;
  for (const auto &root : roots) {
    auto root_files = discoverFiles(root, args.since, cwd_filter, claimed);
    files.insert(files.end(), std::make_move_iterator(root_files.begin()),
                 std::make_move_iterator(root_files.end()));
  }
  if (cwd_filter) {
    files = selectByRecordedDirectory(std::move(files), *cwd_filter);
    bool any_root_readable = std::any_of(
        roots.begin(), roots.end(), [](const TranscriptRoot &root) {
          std::error_code listing_error;
          fs::directory_iterator listing(root.path, listing_error);
          return !listing_error;
        });
    if (files.empty() && any_root_readable)
      std::fprintf(stderr,
                   "walker: search: no transcript under the reachable roots "
                   "records a working directory matching --cwd %s\n",
                   cwd_filter->spelling.c_str());
  }
  size_t files_walked = files.size();
  size_t roots_walked = roots.size();

  // Process files in parallel. Work unit = one file; each worker owns a
  // local hits list to avoid contention; merge after join, then sort.
  // scanFile's dom::parser is thread_local (reused across that worker's
  // files, never shared across threads). Matcher::find_all
  // is const and does not mutate the regex/pattern state, so one shared
  // matcher is safe across threads. Mirrors the cost-mode pattern in
  // main.cpp::run_cost.
  size_t num_workers =
      walker::effective_workers(std::thread::hardware_concurrency());

  std::vector<std::vector<Hit>> per_thread_hits(num_workers);
  std::atomic<size_t> task_index(0);

  auto run_tasks = [&](size_t tid) {
    auto &local = per_thread_hits[tid];
    while (true) {
      size_t idx = task_index.fetch_add(1, std::memory_order_relaxed);
      if (idx >= files.size())
        break;
      auto hs = processFile(files[idx], args, matcher);
      local.insert(local.end(), std::make_move_iterator(hs.begin()),
                   std::make_move_iterator(hs.end()));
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

  // Merge per-thread hits
  std::vector<Hit> hits;
  size_t total = 0;
  for (auto &v : per_thread_hits)
    total += v.size();
  hits.reserve(total);
  for (auto &v : per_thread_hits) {
    hits.insert(hits.end(), std::make_move_iterator(v.begin()),
                std::make_move_iterator(v.end()));
  }

  std::sort(hits.begin(), hits.end(), hitPrecedes);

  // Count distinct sessions BEFORE truncation
  std::unordered_set<std::string> session_set;
  for (auto &h : hits)
    session_set.insert(h.cwd_slug + "/" + h.session_id);
  size_t sessions_matched = session_set.size();
  size_t total_unfiltered = hits.size();
  bool truncated = total_unfiltered > args.limit;
  if (truncated)
    hits.resize(args.limit);

  auto elapsed = std::chrono::duration_cast<std::chrono::milliseconds>(
                     std::chrono::steady_clock::now() - started)
                     .count();

  size_t hits_output = args.count_only ? total_unfiltered : hits.size();

  if (args.format == "jsonl") {
    if (!args.count_only) {
      for (auto &h : hits) {
        writeHit(std::cout, h);
        std::cout << '\n';
      }
    }
    writeSummary(std::cout, hits_output, sessions_matched, roots_walked,
                 files_walked, truncated, elapsed);
    std::cout << '\n';
  } else {
    // pretty format
    if (!args.count_only) {
      for (auto &h : hits) {
        std::cout << "[" << h.timestamp_str << "] cwd=" << h.cwd_slug
                  << " role=" << h.role << " session=" << h.session_id << "\n";
        std::cout << "  " << h.file_path << ":" << h.line_number << "\n";
        for (auto &t : h.context_before) {
          std::cout << "  before: ";
          if (t.text.size() > 120)
            std::cout << t.text.substr(0, 120) << "…";
          else
            std::cout << t.text;
          std::cout << "\n";
        }
        // match_offsets come from re-running the matcher on a snippet built
        // around the first match, so they are always present and in-bounds;
        // SPEC "Pretty format" omits the snippet line otherwise.
        if (!h.match_offsets.empty()) {
          auto [ms, me] = h.match_offsets[0];
          size_t pm = std::min(ms, h.snippet.size());
          size_t pe = std::min(me, h.snippet.size());
          std::cout << "  >>> " << h.snippet.substr(0, pm) << "["
                    << h.snippet.substr(pm, pe - pm) << "]"
                    << h.snippet.substr(pe) << " <<<\n";
        }
        for (auto &t : h.context_after) {
          std::cout << "  after:  ";
          if (t.text.size() > 120)
            std::cout << t.text.substr(0, 120) << "…";
          else
            std::cout << t.text;
          std::cout << "\n";
        }
        std::cout << "\n";
      }
    }
    // SPEC "Pretty format": the summary is one human-readable line, not a
    // JSONL record (which belongs to --format jsonl only).
    std::cout << hits_output << " hits in " << sessions_matched
              << " sessions across " << roots_walked << " roots ("
              << files_walked << " files). truncated="
              << (truncated ? "true" : "false") << " elapsed " << elapsed
              << "ms.\n";
  }

  if (truncated) {
    std::cerr << "walker: search: truncated to --limit=" << args.limit
              << " (had " << total_unfiltered
              << " total); narrow with --since\n";
  }

  return 0;
}

} // namespace walker::search
