// pace-hourly subcommand: hourly USD buckets since --win-start (the weekly
// pace needle). Same discovery, grouping and per-group dedup as cost mode,
// but its own filter order: a message id is marked seen only after the line
// passes every other check, and a turn with no model borrows the most recent
// model accepted earlier in the same file. See ../SPEC.md "pace-hourly".

#include "pace_hourly.hpp"
#include "archive.hpp"
#include "common.hpp"
#include "model_selection.hpp"
#include "discovery.hpp"
#include "pricing.hpp"
#include "turn.hpp"
#include "walker_roots.hpp"

#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <iostream>
#include <map>
#include <optional>
#include <string>
#include <string_view>
#include <thread>
#include <unordered_set>
#include <utility>
#include <vector>

#include <simdjson.h>

namespace walker::pace_hourly {

namespace fs = std::filesystem;

// ---------------------------------------------------------------------------
// Arguments
// ---------------------------------------------------------------------------

struct Args {
  double win_start_unix = 0.0;
  bool win_start_set = false;
  std::optional<double> now_unix;
  std::optional<Pool> pool;
  std::optional<fs::path> projects_root;
  std::vector<fs::path> extra_projects_roots;
  std::vector<fs::path> archive_roots;
  bool read_config = true;
  bool show_version = false;
  std::string error; // non-empty: usage error, exit 2
};

// SPEC number grammar for --win-start and --now: an optional sign, digits
// with an optional fraction ("5.", ".5" and "5.25" all count, "." does
// not) and an optional exponent (e or E, an optional sign, digits). Anything
// else, including surrounding whitespace, hex, digit separators, nan and inf,
// is rejected. Checked by hand so the accept/reject decision is the same on
// every standard library.
static bool is_decimal_number(std::string_view text) {
  size_t index = 0;
  auto is_digit = [&](size_t at) {
    return at < text.size() && text[at] >= '0' && text[at] <= '9';
  };
  auto skip_digits = [&]() {
    size_t first = index;
    while (is_digit(index))
      ++index;
    return index - first;
  };
  if (index < text.size() && (text[index] == '+' || text[index] == '-'))
    ++index;
  size_t mantissa_digits = skip_digits();
  if (index < text.size() && text[index] == '.') {
    ++index;
    mantissa_digits += skip_digits();
  }
  if (mantissa_digits == 0)
    return false;
  if (index < text.size() && (text[index] == 'e' || text[index] == 'E')) {
    ++index;
    if (index < text.size() && (text[index] == '+' || text[index] == '-'))
      ++index;
    if (skip_digits() == 0)
      return false;
  }
  return index == text.size();
}

// The whole value must match the grammar above; the conversion is strtod,
// which every supported standard library has (floating-point from_chars needs
// LLVM 20 on Apple libc++). The walker never calls setlocale, so strtod runs
// in the C locale. An underflowing value converts to zero or a subnormal and
// is accepted; an overflowing one converts to infinity, which the callers
// reject as non-finite.
static std::optional<double> parse_whole_number(const std::string &text) {
  if (!is_decimal_number(text))
    return std::nullopt;
  return std::strtod(text.c_str(), nullptr);
}

static Args parse_args(const std::vector<std::string> &argv) {
  Args args;
  for (size_t i = 0; i < argv.size() && args.error.empty(); ++i) {
    const std::string &flag = argv[i];
    const bool takes_value =
        flag == "--win-start" || flag == "--now" || flag == "--pool" ||
        flag == "--projects-root" || flag == "--extra-projects-root" ||
        flag == "--archive-root";
    if (takes_value && i + 1 >= argv.size()) {
      args.error = flag + " needs a value";
      break;
    }
    if (flag == "--win-start") {
      const std::optional<double> value = parse_whole_number(argv[++i]);
      if (!value || !std::isfinite(*value)) {
        args.error = "--win-start: invalid number";
      } else {
        args.win_start_unix = *value;
        args.win_start_set = true;
      }
    } else if (flag == "--now") {
      const std::optional<double> value = parse_whole_number(argv[++i]);
      if (!value || !std::isfinite(*value))
        args.error = "--now: invalid number";
      else
        args.now_unix = value;
    } else if (flag == "--pool") {
      const std::string &value = argv[++i];
      if (value == "gemini")
        args.pool = Pool::Gemini;
      else if (value == "3p")
        args.pool = Pool::ThirdParty;
      else
        args.error = "--pool: expected gemini or 3p";
    } else if (flag == "--projects-root") {
      args.projects_root = fs::path(argv[++i]);
    } else if (flag == "--extra-projects-root") {
      args.extra_projects_roots.emplace_back(argv[++i]);
    } else if (flag == "--archive-root") {
      args.archive_roots.emplace_back(argv[++i]);
    } else if (flag == "--no-config") {
      args.read_config = false;
    } else if (flag == "--version") {
      args.show_version = true;
      return args;
    } else {
      args.error = "unknown flag: " + flag;
    }
  }
  if (args.error.empty() && !args.win_start_set)
    args.error = "--win-start is required";
  return args;
}

// ---------------------------------------------------------------------------
// Buckets
// ---------------------------------------------------------------------------

// Upper bound on the bucket count (about 114 years of hours), so a huge
// --now cannot ask for a giant allocation.
static constexpr double MAXIMUM_BUCKETS = 1000000.0;

// max(1, floor((now - win_start) / 3600) + 1), or nullopt past the bound.
static std::optional<size_t> bucket_count(double win_start_unix,
                                          double now_unix) {
  double hours = std::floor((now_unix - win_start_unix) / 3600.0) + 1.0;
  if (hours > MAXIMUM_BUCKETS)
    return std::nullopt;
  return hours < 1.0 ? 1 : static_cast<size_t>(hours);
}

// One group's cost, sparse: (bucket index, USD) in ascending index order.
using SparseBuckets = std::vector<std::pair<size_t, double>>;

static void merge_sparse(std::vector<double> &hourly,
                         const SparseBuckets &sparse) {
  for (const auto &[index, cost] : sparse)
    hourly[index] += cost;
}

// ---------------------------------------------------------------------------
// Group walk
// ---------------------------------------------------------------------------

struct WalkSettings {
  double win_start_unix = 0.0;
  size_t buckets = 1;
  std::optional<Pool> pool;
};

// One line through the pace-hourly accept rules. Returns the bucket index and
// cost to add, or nullopt when the line is dropped or filtered out. Updates
// the group's seen ids and the file's carried model.
static std::optional<std::pair<size_t, double>>
accept_line(simdjson::ondemand::document &document,
            const WalkSettings &settings,
            std::unordered_set<std::string> &seen_ids,
            std::string &carried_model, std::string &id_storage,
            const ModelSelection &selection) {
  TurnFields turn;
  if (!read_turn(document, turn, id_storage) || !turn.is_assistant)
    return std::nullopt;
  selection.apply(turn);
  if (!turn.message_id.empty() &&
      seen_ids.find(std::string(turn.message_id)) != seen_ids.end())
    return std::nullopt;
  if (turn.timestamp.empty())
    return std::nullopt;
  auto parsed = parse_iso8601(turn.timestamp);
  if (!parsed || *parsed < settings.win_start_unix)
    return std::nullopt;
  // The id is marked only now: a truncated or out-of-window copy must not
  // suppress a later valid copy of the same message.
  if (!turn.message_id.empty())
    seen_ids.emplace(turn.message_id);
  if (!turn.model.empty())
    carried_model.assign(turn.model);

  if (settings.pool &&
      !(turn.is_antigravity && pool_for_model(carried_model) == *settings.pool))
    return std::nullopt;
  double hours = std::floor((*parsed - settings.win_start_unix) / 3600.0);
  if (hours >= static_cast<double>(settings.buckets))
    return std::nullopt;
  return std::make_pair(static_cast<size_t>(hours),
                        cost_for(turn.usage, carried_model));
}

static SparseBuckets walk_group(const std::vector<fs::path> &paths,
                                const WalkSettings &settings) {
  std::map<size_t, double> by_bucket;
  std::unordered_set<std::string> seen_ids;
  std::string id_storage;
  simdjson::ondemand::parser parser;

  for (const auto &path : paths) {
    auto loaded = load_transcript(path);
    if (!loaded)
      continue;
    simdjson::padded_string &data = *loaded;
    std::string carried_model;
    ModelSelection selection;

    std::string_view buffer(data);
    size_t position = 0;
    while (position < buffer.size()) {
      size_t newline = buffer.find('\n', position);
      size_t end = (newline == std::string_view::npos) ? buffer.size() : newline;
      size_t line_end = end;
      if (line_end > position && buffer[line_end - 1] == '\r')
        --line_end;
      std::string_view line = buffer.substr(position, line_end - position);
      position =
          (newline == std::string_view::npos) ? buffer.size() : newline + 1;

      size_t line_offset = static_cast<size_t>(line.data() - buffer.data());
      simdjson::padded_string_view view(
          line.data(), line.size(),
          buffer.size() - line_offset + simdjson::SIMDJSON_PADDING);
      if (selection.note(parser, view))
        continue;
      simdjson::ondemand::document document;
      if (parser.iterate(view).get(document) != simdjson::SUCCESS)
        continue;
      auto accepted =
          accept_line(document, settings, seen_ids, carried_model, id_storage,
                      selection);
      if (accepted)
        by_bucket[accepted->first] += accepted->second;
    }
  }
  return SparseBuckets(by_bucket.begin(), by_bucket.end());
}

// ---------------------------------------------------------------------------
// Output
// ---------------------------------------------------------------------------

static std::string format_output(const std::vector<double> &hourly,
                                 double win_start_unix, size_t files_walked,
                                 size_t groups, long long elapsed_ms) {
  char number[48];
  std::string out = "{\"hourly\":[";
  for (size_t i = 0; i < hourly.size(); ++i) {
    if (i != 0)
      out.push_back(',');
    std::snprintf(number, sizeof(number), "%.6f", hourly[i]);
    out += number;
  }
  std::snprintf(number, sizeof(number), "%.17g", win_start_unix);
  out += "],\"win_start\":";
  out += number;
  out += ",\"buckets\":" + std::to_string(hourly.size());
  out += ",\"files_walked\":" + std::to_string(files_walked);
  out += ",\"groups\":" + std::to_string(groups);
  out += ",\"elapsed_ms\":" + std::to_string(elapsed_ms) + "}\n";
  return out;
}

// ---------------------------------------------------------------------------
// run
// ---------------------------------------------------------------------------

int run(const std::vector<std::string> &argv) {
  auto started = std::chrono::steady_clock::now();

  Args args = parse_args(argv);
  if (args.show_version) {
    std::cout << VERSION << "\n";
    return 0;
  }
  if (!args.error.empty()) {
    std::cerr << "walker: pace-hourly: " << args.error << "\n"
              << "usage: agent-walker pace-hourly --win-start <unix> "
                 "[--now <unix>] [--pool gemini|3p] [root flags]\n";
    return 2;
  }

  double now_unix = args.now_unix.value_or(current_unix());
  WalkSettings settings;
  settings.win_start_unix = args.win_start_unix;
  std::optional<size_t> buckets = bucket_count(args.win_start_unix, now_unix);
  if (!buckets) {
    std::cerr << "walker: pace-hourly: window too long (more than 1000000 "
                 "hourly buckets between --win-start and --now)\n"
              << "usage: agent-walker pace-hourly --win-start <unix> "
                 "[--now <unix>] [--pool gemini|3p] [root flags]\n";
    return 2;
  }
  settings.buckets = *buckets;
  settings.pool = args.pool;

  std::vector<ResolvedRoot> roots = resolve_roots(
      args.projects_root, args.extra_projects_roots, args.archive_roots,
      args.read_config);
  GroupMap groups = discover_groups(roots, args.win_start_unix, true);

  size_t files_walked = 0;
  std::vector<std::vector<fs::path>> group_list;
  group_list.reserve(groups.size());
  for (auto &[key, paths] : groups) {
    files_walked += paths.size();
    group_list.push_back(std::move(paths));
  }

  std::vector<SparseBuckets> results(group_list.size());
  std::atomic<size_t> task_index(0);
  auto run_tasks = [&]() {
    while (true) {
      size_t index = task_index.fetch_add(1, std::memory_order_relaxed);
      if (index >= group_list.size())
        break;
      results[index] = walk_group(group_list[index], settings);
    }
  };
  size_t workers = effective_workers(std::thread::hardware_concurrency());
  std::vector<std::thread> threads;
  for (size_t i = 1; i < workers; ++i)
    threads.emplace_back(run_tasks);
  run_tasks();
  for (auto &thread : threads)
    thread.join();

  std::vector<double> hourly(settings.buckets, 0.0);
  for (const auto &sparse : results)
    merge_sparse(hourly, sparse);

  auto elapsed_ms = std::chrono::duration_cast<std::chrono::milliseconds>(
                        std::chrono::steady_clock::now() - started)
                        .count();
  std::string out = format_output(hourly, args.win_start_unix, files_walked,
                                  group_list.size(), elapsed_ms);
  std::fwrite(out.data(), 1, out.size(), stdout);
  return 0;
}

} // namespace walker::pace_hourly
