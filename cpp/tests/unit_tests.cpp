// This file exceeds 500 lines because every unit test shares one TU that #includes the production sources.
// Native unit tests for the C++ walker. Drives the error arms the
// conformance harness cannot reach portably: unreadable files (chmod 000),
// dangling-symlink mtimes, the worker-count seam, and the lenient numeric
// parser. POSIX-only cases are compiled out on Windows and skipped when
// running as root (chmod 000 does not deny root).
//
// The production .cpp files are #included directly so their
// internal-linkage (static / anonymous-namespace) functions are callable;
// the test binary is built from this one TU only (see CMakeLists
// WALKER_BUILD_TESTS) so no duplicate-symbol issues arise.

#include "../archive.hpp"
#include "../beacons.cpp"
#include "../cost_walk.hpp"
#include "../events.cpp"
#include "../pace_hourly.cpp"
#include "../search.cpp"

#include "test_timing.hpp"

#include <cassert>
#include <cmath>
#include <cstdio>
#include <filesystem>
#include <fstream>
#include <string>
#include <zstd.h>

#ifdef _WIN32
#include <process.h>
#else
#include <sys/stat.h>
#include <unistd.h>
#endif

namespace walker::search {

// Discovery of one root on its own, with no sessions claimed by earlier roots.
static std::vector<DiscoveredFile>
discoverFiles(const TranscriptRoot &root, std::optional<double> since,
              const CwdFilter *cwd_filter) {
  std::unordered_set<std::string> claimed;
  return discoverFiles(root, since, cwd_filter, claimed);
}

} // namespace walker::search

namespace {

namespace fs = std::filesystem;

int failures = 0;
int tests_passed = 0;
int tests_skipped = 0;
int tests_failed = 0;
bool current_test_skipped = false;

[[maybe_unused]] void skip_test(const char *reason) {
  current_test_skipped = true;
  std::fprintf(stderr, "  skip: %s\n", reason);
}

template <typename Test> void run_case(const char *name, Test test) {
  const int failures_before = failures;
  current_test_skipped = false;
  ::walker_test::run_timed(name, test);
  if (failures > failures_before) {
    ++tests_failed;
  } else if (current_test_skipped) {
    ++tests_skipped;
  } else {
    ++tests_passed;
  }
}

#undef RUN_TEST
#define RUN_TEST(test) run_case(#test, test)

void expect(bool condition, const char *what) {
  if (!condition) {
    std::fprintf(stderr, "FAIL: %s\n", what);
    ++failures;
  } else {
    std::fprintf(stderr, "  ok: %s\n", what);
  }
}

// The Windows CRT deprecates the POSIX getpid spelling in favor of _getpid.
int current_process_id() {
#ifdef _WIN32
  return _getpid();
#else
  return static_cast<int>(::getpid());
#endif
}

fs::path make_temp_dir(const char *tag) {
  fs::path dir = fs::temp_directory_path() /
                 (std::string("walker-cpp-tests-") + tag + "-" +
                  std::to_string(current_process_id()));
  fs::create_directories(dir);
  return dir;
}

void write_file(const fs::path &path, const std::string &body) {
  fs::create_directories(path.parent_path());
  std::ofstream out(path, std::ios::binary);
  out << body;
}

void test_effective_workers() {
  expect(walker::effective_workers(0) == 4, "effective_workers(0) -> 4");
  expect(walker::effective_workers(3) == 3, "effective_workers(3) -> 3");
  expect(walker::effective_workers(64) == 8, "effective_workers(64) -> 8");
}

void test_lenient_count() {
  simdjson::ondemand::parser parser;
  simdjson::padded_string doc(std::string_view(
      R"({"a":1.5,"b":"x","c":-2,"d":1e300,"e":7,"f":2e2,"g":[1]})"));
  simdjson::ondemand::document parsed;
  expect(parser.iterate(doc).get(parsed) == simdjson::SUCCESS,
         "lenient_count fixture parses");
  simdjson::ondemand::object object;
  expect(parsed.get_object().get(object) == simdjson::SUCCESS,
         "get_object succeeds");
  uint64_t expected_values[] = {1, 0, 0, 0, 7, 200, 0};
  size_t index = 0;
  for (auto field : object) {
    uint64_t got = walker::lenient_count(field.value());
    expect(got == expected_values[index], "lenient_count field value");
    ++index;
  }
  expect(index == 7, "lenient_count visited all fields");
}

void test_parse_iso8601_separators() {
  expect(walker::parse_iso8601("2026-05-09T11:00:00Z").has_value(),
         "valid ISO accepted");
  // Every separator position must be validated (space-for-T was the
  // 2026-06-10 parity bug; the others guard positional digit parsing).
  const char *bad[] = {
      "2026x05-09T11:00:00Z", "2026-05x09T11:00:00Z",
      "2026-05-09 11:00:00Z", "2026-05-09T11x00:00Z",
      "2026-05-09T11:00x00Z",
  };
  for (const char *ts : bad) {
    expect(!walker::parse_iso8601(ts).has_value(), "bad separator rejected");
  }
}

void test_read_environment_variable() {
#ifndef _WIN32
  ::setenv("WALKER_TEST_ENV_VAR", "hello", 1);
  auto set_value = walker::read_environment_variable("WALKER_TEST_ENV_VAR");
  expect(set_value.has_value() && *set_value == "hello",
         "read_environment_variable set");
  ::unsetenv("WALKER_TEST_ENV_VAR");
#endif
  auto unset_value =
      walker::read_environment_variable("WALKER_TEST_ENV_VAR_UNSET");
  expect(!unset_value.has_value(), "read_environment_variable unset");
}

#ifndef _WIN32

bool running_as_root() { return ::geteuid() == 0; }

void test_entry_mtime_before_dangling_symlink() {
  fs::path dir = make_temp_dir("mtime");
  fs::path link = dir / "dangling.jsonl";
  std::error_code ec;
  fs::create_symlink(dir / "no-such-target.jsonl", link, ec);
  if (ec) {
    skip_test("symlink creation failed");
    fs::remove_all(dir);
    return;
  }
  bool pruned = false;
  for (const auto &entry : fs::directory_iterator(dir)) {
    pruned = walker::entry_mtime_before(entry, 1e18);
  }
  // last_write_time fails on the dangling target -> err on inclusion.
  expect(!pruned, "dangling symlink mtime errs on inclusion");
  fs::remove_all(dir);
}

void test_discover_groups_unreadable_dirs() {
  if (running_as_root()) {
    skip_test("running as root");
    return;
  }
  fs::path root = make_temp_dir("disc");
  fs::path slug = root / "slug-locked";
  fs::path transcript =
      slug / ".system_generated" / "logs" / "transcript.jsonl";
  write_file(slug / "sess.jsonl", "{}\n");
  write_file(transcript, "{}\n");
  ::chmod(slug.c_str(), 0111);
  auto groups = walker::discover_groups({{root, false}}, -1e308);
  expect(groups.empty(), "list-denied slug dir skips Claude transcripts");
  auto antigravity_groups =
      walker::discover_groups({{root, false}}, -1e308, true);
  expect(antigravity_groups.size() == 1 &&
             antigravity_groups.count(
                 walker::group_key("antigravity", "slug-locked")) == 1 &&
             antigravity_groups[walker::group_key("antigravity",
                                                  "slug-locked")] ==
                 std::vector<fs::path>{transcript},
         "list-denied but traversable slug dir still finds Antigravity "
         "transcript while skipping Claude transcript");
  ::chmod(slug.c_str(), 0755);

  ::chmod(root.c_str(), 0000);
  auto root_groups = walker::discover_groups({{root, false}}, -1e308);
  expect(root_groups.empty(), "unreadable root skipped by discover_groups");
  ::chmod(root.c_str(), 0755);
  fs::remove_all(root);
}

void test_unreadable_transcripts() {
  if (running_as_root()) {
    skip_test("running as root");
    return;
  }
  fs::path dir = make_temp_dir("locked");
  fs::path locked = dir / "locked.jsonl";
  write_file(locked,
             "{\"type\":\"assistant\",\"timestamp\":\"2026-01-01T00:00:00Z\","
             "\"message\":{\"role\":\"assistant\",\"content\":[]}}\n");
  ::chmod(locked.c_str(), 0000);

  // beacons-latest walker: callback must never fire. Generic lambdas keep
  // this robust to the callback parameter shapes.
  bool assistant_seen = false;
  walker::beacons::walk_assistant_entries(
      locked, [&](auto &&...) { assistant_seen = true; });
  expect(!assistant_seen, "beacons latest skips unreadable transcript");

  // beacons-history walker: neither callback fires.
  bool any_event = false;
  walker::beacons::walk_entries_for_history(
      locked, [&](auto &&...) { any_event = true; },
      [&](auto &&...) { any_event = true; });
  expect(!any_event, "beacons history skips unreadable transcript");

  // events walker: no records.
  auto records =
      walker::events::walk_group_events({locked}, "slug", "sess", -1e308);
  expect(records.empty(), "events walker skips unreadable transcript");

  // search scanner: no messages.
  auto messages = walker::search::scanFile(
      locked, walker::TranscriptFormat::ClaudeCode, false, false, nullptr);
  expect(messages.empty(), "search scanner skips unreadable transcript");

  // cost-mode walker: zero sums.
  auto cost_result = walker::walk_group({locked}, -1e308, -1e308);
  expect(cost_result.trailing == 0.0 && cost_result.window == 0.0,
         "cost walker skips unreadable transcript");

  ::chmod(locked.c_str(), 0644);
  fs::remove_all(dir);
}

#endif // !_WIN32

void test_nudge_to_whitespace_bounds() {
  std::string_view text = "alpha beta";
  expect(walker::search::nudgeToWhitespace(text, 0, -1, 5) == 0,
         "nudge at start returns start");
  expect(walker::search::nudgeToWhitespace(text, text.size(), 1, 5) ==
             text.size(),
         "nudge at end returns end");
}

void test_codex_scan_messages() {
  fs::path dir = make_temp_dir("codex-scan");
  fs::path transcript = dir / "rollout-scan.jsonl";
  write_file(transcript,
             "{\"type\":\"session_meta\",\"payload\":{\"id\":\"session-a\","
             "\"cwd\":\"/work/a\"}}\n"
             "{\"timestamp\":\"2026-05-10T11:01:40.000Z\",\"type\":"
             "\"event_msg\",\"payload\":{\"type\":\"user_message\","
             "\"message\":\"needle from user\"}}\n"
             "{\"timestamp\":\"2026-05-10T11:02:00.000Z\",\"type\":"
             "\"event_msg\",\"payload\":{\"type\":\"agent_message\","
             "\"message\":42}}\n"
             "{\"timestamp\":\"2026-05-10T11:03:00.000Z\",\"type\":"
             "\"response_item\",\"payload\":{\"type\":\"agent_message\","
             "\"message\":\"wrong envelope\"}}\n"
             "{\"timestamp\":\"2026-05-10T11:04:00.000Z\",\"type\":"
             "\"event_msg\",\"payload\":{\"type\":\"token_count\","
             "\"message\":\"wrong payload\"}}\n"
             "{\"timestamp\":\"2026-05-10T11:05:00.000Z\",\"type\":"
             "\"event_msg\",\"payload\":{\"type\":\"agent_message\","
             "\"message\":\"needle from agent\"}}\n"
             "{\"timestamp\":\"2026-05-10T11:06:00.000Z\",\"type\":"
             "\"response_item\",\"payload\":{\"type\":\"message\","
             "\"role\":\"user\",\"content\":[{\"type\":\"input_text\","
             "\"text\":\"needle from current user\"},{\"type\":\"output_text\","
             "\"text\":\"ignored\"}]}}\n"
             "{\"timestamp\":\"2026-05-10T11:07:00.000Z\",\"type\":"
             "\"response_item\",\"payload\":{\"type\":\"message\","
             "\"role\":\"assistant\",\"content\":[{\"type\":\"input_text\","
             "\"text\":\"ignored\"},{\"type\":\"output_text\","
             "\"text\":\"needle current one\"},{\"type\":\"output_text\","
             "\"text\":\"needle current two\"}]}}\n"
             "{\"timestamp\":\"2026-05-10T11:08:00.000Z\",\"type\":"
             "\"item_completed\",\"payload\":{\"type\":\"message\","
             "\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\","
             "\"text\":\"needle current one\"}]}}\n"
             "{\"type\":\"response_item\",\"payload\":{\"type\":\"message\","
             "\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\","
             "\"text\":\"\"},{\"type\":\"output_text\",\"text\":\"answer\"}]}}\n"
             "{\"type\":\"response_item\",\"payload\":{\"type\":\"message\","
             "\"role\":\"user\",\"content\":[{\"type\":\"input_text\","
             "\"text\":\"\"},{\"type\":\"input_text\",\"text\":\"\"}]}}\n");

  auto messages = walker::search::scanFile(
      transcript, walker::TranscriptFormat::Codex, false, false, nullptr);
  expect(messages.size() == 6,
         "Codex scanner accepts legacy and canonical conversation messages");
  if (messages.size() == 6) {
    expect(messages[0].line_number == 2 && messages[0].role == "user" &&
               messages[0].text_default == "needle from user",
           "Codex scanner maps user message fields");
    expect(messages[1].line_number == 6 && messages[1].role == "assistant" &&
               messages[1].text_default == "needle from agent",
           "Codex scanner maps agent message fields");
    expect(messages[2].line_number == 7 && messages[2].role == "user" &&
               messages[2].text_default == "needle from current user",
           "Codex scanner maps canonical user input blocks");
    expect(messages[3].line_number == 8 && messages[3].role == "assistant" &&
               messages[3].text_default == "needle current one\nneedle current two",
           "Codex scanner maps canonical assistant output blocks");
    expect(messages[4].line_number == 10 && messages[4].text_default == "\nanswer",
           "Codex scanner preserves a leading empty string block");
    expect(messages[5].line_number == 11 && messages[5].text_default == "\n",
           "Codex scanner retains multiple empty string blocks as a turn");
  }
  fs::remove_all(dir);
}

void test_codex_discovery() {
  fs::path root = make_temp_dir("codex-discovery");
  fs::path good = root / "2026" / "05" / "10" / "rollout-good.jsonl";
  write_file(good, "{\"type\":\"session_meta\",\"payload\":{\"id\":"
                   "\"session-from-id\",\"cwd\":\"/work/exact\"}}\n");
  write_file(root / "2026" / "05" / "10" / "not-a-rollout.jsonl",
             "{\"type\":\"session_meta\",\"payload\":{\"id\":\"bad\","
             "\"cwd\":\"/work/exact\"}}\n");
  write_file(root / "2026" / "05" / "rollout-too-shallow.jsonl",
             "{\"type\":\"session_meta\",\"payload\":{\"id\":\"bad\","
             "\"cwd\":\"/work/exact\"}}\n");
  write_file(root / "2026" / "05" / "10" / "rollout-bad-meta.jsonl",
             "{\"type\":\"event_msg\",\"payload\":{\"id\":\"bad\","
             "\"cwd\":\"/work/exact\"}}\n");

  walker::TranscriptRoot tagged{root, walker::TranscriptFormat::Codex};
  std::string exact = "/work/exact";
  auto exact_filter = walker::search::CwdFilter::parse(exact, std::nullopt);
  auto files =
      walker::search::discoverFiles(tagged, std::nullopt, &exact_filter);
  expect(files.size() == 1,
         "Codex discovery requires YYYY/MM/DD rollout files and metadata");
  if (files.size() == 1) {
    expect(files[0].path == good && files[0].slug == exact &&
               files[0].session_id == "session-from-id" &&
               files[0].format == walker::TranscriptFormat::Codex,
           "Codex discovery reads id alias and cwd from first metadata line");
  }

  auto prefix_filter = walker::search::CwdFilter::parse("/work", std::nullopt);
  auto prefix_files =
      walker::search::discoverFiles(tagged, std::nullopt, &prefix_filter);
  expect(prefix_files.empty(), "Codex cwd filtering is exact");
  fs::remove_all(root);
}

void test_archive_name_classification() {
  expect(walker::parent_session_id("abc.jsonl").value_or("") == "abc",
         "parent_session_id strips .jsonl");
  expect(walker::parent_session_id("abc.jsonl.zst").value_or("") == "abc",
         "parent_session_id strips .jsonl.zst");
  expect(!walker::parent_session_id("abc.jsonl.gz").has_value(),
         "parent_session_id rejects .jsonl.gz");
  expect(walker::subagent_agent_id("agent-aaa.jsonl.zst").value_or("") == "aaa",
         "subagent_agent_id strips prefix and both suffixes");
  expect(!walker::subagent_agent_id("aaa.jsonl").has_value(),
         "subagent_agent_id requires the agent- prefix");
}

void test_archive_root_expansion_is_sorted() {
  fs::path root = make_temp_dir("archive-expand");
  fs::create_directories(root / "llamabox");
  fs::create_directories(root / "chonkers");
  write_file(root / "README.txt", "not a host");
  auto hosts = walker::expand_archive_root(root);
  expect(hosts.size() == 2, "expand_archive_root sees two host dirs");
  expect(hosts.size() == 2 && hosts[0].filename() == "chonkers" &&
             hosts[1].filename() == "llamabox",
         "expand_archive_root sorts host dirs by name");
  expect(walker::expand_archive_root(root / "missing").empty(),
         "expand_archive_root of a missing path is empty");
  fs::remove_all(root);
}

void test_load_transcript_inflates_and_rejects() {
  fs::path root = make_temp_dir("archive-load");
  write_file(root / "plain.jsonl", "{\"a\":1}\n");
  auto plain = walker::load_transcript(root / "plain.jsonl");
  expect(plain.has_value(), "load_transcript reads a plain transcript");

  std::string body = "{\"b\":2}\n";
  std::vector<char> encoded(ZSTD_compressBound(body.size()));
  size_t written = ZSTD_compress(encoded.data(), encoded.size(), body.data(),
                                 body.size(), 10);
  expect(!ZSTD_isError(written), "test fixture compresses");
  {
    std::ofstream out(root / "compressed.jsonl.zst", std::ios::binary);
    out.write(encoded.data(), static_cast<std::streamsize>(written));
  }
  auto inflated = walker::load_transcript(root / "compressed.jsonl.zst");
  expect(inflated.has_value() &&
             std::string_view(*inflated) == std::string_view(body),
         "load_transcript inflates a zstd transcript");

  write_file(root / "broken.jsonl.zst", "this is not a zstd frame");
  expect(!walker::load_transcript(root / "broken.jsonl.zst").has_value(),
         "load_transcript rejects a corrupt frame");

  // Corrupt frame declaring 0xFFFFFFFFFFFFFFFF bytes content size.
  std::string huge_frame =
      "\x28\xb5\x2f\xfd\xc0\x00\xff\xff\xff\xff\xff\xff\xff\xff";
  write_file(root / "huge.jsonl.zst", huge_frame);
  expect(!walker::load_transcript(root / "huge.jsonl.zst").has_value(),
         "load_transcript rejects frame declaring huge content size");

  // Frame with unknown content size (contentSizeFlag = 0).
  ZSTD_CCtx *cctx = ZSTD_createCCtx();
  ZSTD_CCtx_setParameter(cctx, ZSTD_c_contentSizeFlag, 0);
  std::vector<char> unknown_encoded(ZSTD_compressBound(body.size()) + 128);
  ZSTD_inBuffer in_buf{body.data(), body.size(), 0};
  ZSTD_outBuffer out_buf{unknown_encoded.data(), unknown_encoded.size(), 0};
  size_t comp_res = ZSTD_compressStream2(cctx, &out_buf, &in_buf, ZSTD_e_end);
  expect(!ZSTD_isError(comp_res), "unknown-size stream compresses");
  ZSTD_freeCCtx(cctx);
  {
    std::ofstream out(root / "unknown.jsonl.zst", std::ios::binary);
    out.write(unknown_encoded.data(), static_cast<std::streamsize>(out_buf.pos));
  }
  auto unknown_inflated = walker::load_transcript(root / "unknown.jsonl.zst");
  expect(unknown_inflated.has_value() &&
             std::string_view(*unknown_inflated) == std::string_view(body),
         "load_transcript inflates unknown-size zstd stream");

  if (out_buf.pos > 4) {
    std::ofstream out(root / "truncated_unknown.jsonl.zst", std::ios::binary);
    out.write(unknown_encoded.data(), static_cast<std::streamsize>(out_buf.pos - 4));
  }
  expect(!walker::load_transcript(root / "truncated_unknown.jsonl.zst").has_value(),
         "load_transcript rejects truncated unknown-size zstd stream");

  if (written > 4) {
    std::ofstream out(root / "truncated_declared.jsonl.zst", std::ios::binary);
    out.write(encoded.data(), static_cast<std::streamsize>(written - 4));
  }
  expect(!walker::load_transcript(root / "truncated_declared.jsonl.zst").has_value(),
         "load_transcript rejects truncated declared-size zstd frame");

  expect(!walker::load_transcript(root / "missing.jsonl").has_value(),
         "load_transcript returns nullopt for a missing file");
  fs::remove_all(root);
}

bool near(double actual, double expected) {
  return std::fabs(actual - expected) < 1e-9;
}

walker::Usage usage_from_json(const char *json) {
  static simdjson::ondemand::parser parser;
  simdjson::padded_string text{std::string_view(json)};
  simdjson::ondemand::document document;
  simdjson::ondemand::object object;
  if (parser.iterate(text).get(document) != simdjson::SUCCESS ||
      document.get_object().get(object) != simdjson::SUCCESS) {
    expect(false, "usage fixture parses");
    return {};
  }
  walker::Usage usage;
  expect(walker::parse_usage(object, usage), "usage fixture reads");
  return usage;
}

// Task 2's table (COST_CASES in ci/test_pricing_model.py), row for row.
void test_price_rows() {
  constexpr uint64_t million = 1'000'000;
  struct Case {
    const char *model;
    walker::Usage usage;
    double expected;
  };
  auto input = [](uint64_t tokens) {
    walker::Usage usage;
    usage.input_tokens = tokens;
    return usage;
  };
  auto cache_read = [](uint64_t tokens) {
    walker::Usage usage;
    usage.cache_read_tokens = tokens;
    return usage;
  };
  walker::Usage fable_mix;
  fable_mix.input_tokens = 1000;
  fable_mix.cache_read_tokens = million;
  fable_mix.output_tokens = 1000;
  walker::Usage haiku_mix;
  haiku_mix.input_tokens = 1;
  haiku_mix.cache_read_tokens = 100'000;
  walker::Usage write_1h;
  write_1h.cache_write_1h_tokens = million;
  walker::Usage write_5m;
  write_5m.cache_write_5m_tokens = million;
  walker::Usage write_total;
  write_total.cache_write_tokens = million;
  walker::Usage write_split_wins;
  write_split_wins.cache_write_tokens = million;
  write_split_wins.cache_write_1h_tokens = 400'000;
  walker::Usage searches;
  searches.web_search_requests = 3;

  const Case cases[] = {
      {"claude-fable-5-2", fable_mix, 0.248},
      {"claude-mythos-5.1", cache_read(million), 0.25},
      {"claude-fable-5", cache_read(million), 1.0},
      {"claude-opus-5-5", input(million), 4.0},
      {"claude-opus-5-5", cache_read(million), 0.2},
      {"claude-opus-5-6", input(million), 4.0},
      {"claude-opus-5-6", cache_read(million), 0.2},
      {"claude-opus-4-20250514", input(million), 15.0},
      {"claude-opus-4-1", input(million), 15.0},
      {"claude-opus-4-1-v1:0", input(million), 15.0},
      {"claude-opus-4[1m]", input(million), 15.0},
      {"claude-opus-4-5", input(million), 5.0},
      {"claude-opus-4-8", input(million), 5.0},
      {"claude-sonnet-5", input(million), 2.0},
      {"claude-sonnet-5-5", cache_read(million), 0.1},
      {"claude-sonnet-5-6", cache_read(million), 0.1},
      {"claude-sonnet-4-5", input(million), 3.0},
      {"claude-haiku-5-5", input(100'000), 0.01},
      {"claude-haiku-5-5", input(100'001), 0.0500005},
      {"claude-haiku-5-5", haiku_mix, 0.0050005},
      {"claude-3-5-haiku-20241022", input(million), 0.8},
      {"claude-haiku-4-5", input(million), 1.0},
      {"carbon-1", input(million), 8.0},
      {"gemini-3.5-pro", input(million), 3.0},
      {"gemini 3 pro", input(million), 3.0},
      {"gemini-pro", input(million), 3.0},
      {"neon", input(million), 3.0},
      {"argon-2", input(million), 2.0},
      {"gemini-3-flash", input(million), 0.5},
      {"mystery-model", input(million), 3.0},
      {"claude-sonnet-4-6", write_1h, 6.0},
      {"claude-sonnet-4-6", write_5m, 3.75},
      {"claude-sonnet-4-6", write_total, 3.75},
      {"claude-sonnet-4-6", write_split_wins, 2.4},
      {"claude-sonnet-4-6", searches, 0.03},
  };
  for (const Case &row : cases)
    expect(near(walker::cost_for(row.usage, row.model), row.expected), row.model);
}

// Branches of the scanners and the row order that the table does not reach.
void test_price_row_branches() {
  auto input_rate = [](const char *model, uint64_t tokens = 0) {
    return walker::price_row(model, tokens).input_rate;
  };
  expect(input_rate("CLAUDE-OPUS-5-5") == 4.0, "ids are lowercased");
  expect(input_rate("claude-haiku-5.5", 100'001) == 0.50, "haiku 5.5 dotted high tier");
  expect(input_rate("claude-haiku-5.5", 100'000) == 0.10, "haiku 5.5 dotted low tier");
  expect(input_rate("haiku-5x haiku-5-5") == 0.10, "later versioned occurrence matches");
  expect(input_rate("haiku-5-") == 1.0, "version stem at end of id");
  expect(input_rate("haiku-5-6") == 1.0, "version stem with other minor");
  expect(input_rate("haiku-5_5") == 1.0, "version stem with other separator");
  expect(input_rate("mythos-5-2") == 8.0, "mythos 5.2");
  expect(input_rate("fable-5.1") == 10.0, "fable 5.1 dotted");
  expect(walker::price_row("fable-5.1", 0).cache_read_multiplier == 0.025, "fable 5.1 read multiplier");
  expect(input_rate("opus-5.5") == 4.0, "opus 5.5 dotted");
  expect(input_rate("sonnet-5.5") == 2.0, "sonnet 5.5 dotted");
  expect(walker::price_row("sonnet-5.5", 0).cache_read_multiplier == 0.05, "sonnet 5.5 read multiplier");
  expect(walker::price_row("sonnet-5-5", 0).cache_read_multiplier == 0.05, "sonnet 5-5 read multiplier");
  for (const char *model : {"claude-opus-5.6", "claude-opus-5-6-20261201", "claude-opus-5-6[1m]"}) {
    expect(input_rate(model) == 4.0, model);
    expect(walker::price_row(model, 0).cache_read_multiplier == 0.05, model);
  }
  for (const char *model : {"claude-sonnet-5.6", "claude-sonnet-5-6-20261201", "claude-sonnet-5-6[1m]"}) {
    expect(input_rate(model) == 2.0, model);
    expect(walker::price_row(model, 0).cache_read_multiplier == 0.05, model);
  }
  expect(walker::price_row("sonnet-5[1m]", 0).input_rate == 2.0, "sonnet-5 then bracket");
  expect(walker::price_row("sonnet-5-20260101", 0).input_rate == 2.0, "sonnet-5 then dash");
  expect(walker::price_row("sonnet-5\n", 0).input_rate == 2.0, "sonnet-5 before final newline");
  expect(walker::price_row("sonnet-50", 0).input_rate == 3.0, "sonnet-50 is not sonnet-5");
  expect(walker::price_row("sonnet-50 sonnet-5", 0).input_rate == 2.0, "second sonnet-5 occurrence");
  expect(input_rate("claude-3-5-haiku") == 0.8, "3-5-haiku");
  expect(input_rate("orchestrator-1") == 3.0, "orchestrator");
  expect(input_rate("hydrogen") == 0.5, "hydrogen");
  expect(input_rate("claude-fable-4") == 10.0, "fable family");
  expect(input_rate("claude-mythos") == 10.0, "mythos family");
  expect(input_rate("claude-opus-4-1-5") == 5.0, "opus family");
  expect(input_rate("claude-3-haiku") == 1.0, "haiku family");
  expect(input_rate("gemini-3-flash") == 0.5, "gemini flash is not gemini pro");
}

void test_opus4_matcher() {
  auto is_opus4 = [](const char *model) {
    return walker::price_row(model, 0).input_rate == 15.0;
  };
  for (const char *accepted :
       {"claude-opus-4", "claude-opus-4-1", "claude-opus-4-20250514",
        "claude-opus-4-1-20250805", "claude-opus-4-1-v1:0",
        "claude-opus-4@20250514", "claude-opus-4[1m]",
        "anthropic.claude-opus-4-20250514-v1:0", "claude-opus-4-v2",
        "claude-opus-4-5 claude-opus-4", "claude-opus-4\n",
        "claude-opus-4.1", "claude-opus-4.1-thinking", "claude-opus-4-thinking"})
    expect(is_opus4(accepted), accepted);
  for (const char *rejected :
       {"claude-opus-4-5", "claude-opus-4-6", "claude-opus-4-1-5",
        "claude-opus-40", "claude-opus-4-", "claude-opus-4-2025",
        "claude-opus-4-202505141", "claude-opus-4-v", "claude-opus-4-v1:",
        "claude-opus-4-1x", "claude-opus-4-5 claude-opus-4-5",
        "claude-opus-4.5", "claude-opus-4.10", "claude-opus-4-thinkingx"})
    expect(!is_opus4(rejected), rejected);
}

void test_gemini_pro_matcher() {
  // Row 10 and the sonnet default share a rate, so test the scanner itself.
  auto is_pro = [](const char *model) {
    return walker::price_detail::is_gemini_pro(model);
  };
  for (const char *accepted :
       {"gemini-pro", "gemini pro", "gemini-3-pro", "gemini 3.5 pro",
        "gemini-3.5-pro", "gemini3pro", "gemini--  3 -pro",
        "gemini-x gemini-pro", "gemini-10.25pro"})
    expect(is_pro(accepted), accepted);
  for (const char *rejected :
       {"gemini", "gemini-", "gemini-3", "gemini-3.", "gemini-3.pro",
        "gemini-3.5.pro", "gemini-ultra", "gemini-3-flash"})
    expect(!is_pro(rejected), rejected);
}

void test_prompt_tokens_and_saturation() {
  walker::Usage usage;
  usage.input_tokens = 1;
  usage.cache_read_tokens = 2;
  usage.output_tokens = 1000;
  usage.cache_write_5m_tokens = 4;
  usage.cache_write_1h_tokens = 8;
  expect(walker::prompt_tokens(usage) == 15, "split writes count without a total");
  usage.cache_write_tokens = 16;
  expect(walker::prompt_tokens(usage) == 19, "total write wins over the split");
  usage.input_tokens = UINT64_MAX;
  expect(walker::prompt_tokens(usage) == UINT64_MAX, "prompt tokens saturate");
  walker::Usage huge_split;
  huge_split.cache_write_5m_tokens = UINT64_MAX;
  huge_split.cache_write_1h_tokens = 1;
  expect(walker::prompt_tokens(huge_split) == UINT64_MAX, "split write sum saturates");
  expect(walker::price_row("haiku-5-5", walker::prompt_tokens(huge_split)).input_rate == 0.50,
         "saturated prompt lands in the high tier");
}

void test_parse_usage() {
  walker::Usage full = usage_from_json(
      R"({"input_tokens":1,"output_tokens":2.9,"cache_read_input_tokens":3,)"
      R"("cache_creation_input_tokens":4,"extra":"x",)"
      R"("cache_creation":{"ephemeral_5m_input_tokens":5,"ephemeral_1h_input_tokens":6,"other":7},)"
      R"("server_tool_use":{"web_search_requests":8,"other":9}})");
  expect(full.input_tokens == 1 && full.output_tokens == 2 &&
             full.cache_read_tokens == 3 && full.cache_write_tokens == 4 &&
             full.cache_write_5m_tokens == 5 && full.cache_write_1h_tokens == 6 &&
             full.web_search_requests == 8,
         "parse_usage reads every field including nested objects");
  walker::Usage lenient = usage_from_json(
      R"({"input_tokens":"5","output_tokens":true,"cache_read_input_tokens":-1,)"
      R"("cache_creation_input_tokens":1e30})");
  expect(lenient.input_tokens == 0 && lenient.output_tokens == 0 &&
             lenient.cache_read_tokens == 0 && lenient.cache_write_tokens == 0,
         "parse_usage coerces non-numbers and out-of-range values to zero");
  expect(near(walker::cost_for(usage_from_json(R"({"input_tokens":1000000.9})"),
                               "claude-sonnet-4-6"), 3.0),
         "fractional token counts truncate");
  walker::Usage not_objects = usage_from_json(
      R"({"cache_creation":{"ephemeral_5m_input_tokens":5},"server_tool_use":{"web_search_requests":2},)"
      R"("cache_creation":3,"server_tool_use":"x"})");
  expect(not_objects.cache_write_5m_tokens == 0 && not_objects.web_search_requests == 0,
         "a later non-object nested value prices as zero");
  walker::Usage undecodable_key = usage_from_json(
      R"({"cache_creation":{"\ud800":1,"ephemeral_5m_input_tokens":5}})");
  expect(undecodable_key.cache_write_5m_tokens == 5,
         "an undecodable key inside cache_creation is skipped");
}

// Parses one line with read_turn; the returned strings are copied out because
// the parser buffer is reused by the next call.
struct TurnRead {
  bool parsed = false;
  walker::TurnFields fields;
  std::string message_id;
  std::string timestamp;
  std::string model;
};

TurnRead turn_from_json(const char *json) {
  static simdjson::ondemand::parser parser;
  static std::string id_storage;
  TurnRead read;
  simdjson::padded_string text{std::string_view(json)};
  simdjson::ondemand::document document;
  if (parser.iterate(text).get(document) != simdjson::SUCCESS) {
    expect(false, "turn fixture parses");
    return read;
  }
  read.parsed = walker::read_turn(document, read.fields, id_storage);
  read.message_id = std::string(read.fields.message_id);
  read.timestamp = std::string(read.fields.timestamp);
  read.model = std::string(read.fields.model);
  return read;
}

std::string planner_line(const char *step_index_member) {
  return std::string(R"({"type":"PLANNER_RESPONSE",)") + step_index_member +
         R"("created_at":"2026-05-10T11:30:00.000Z","model":"carbon",)"
         R"("input_tokens":1000,"cache_read_tokens":2000,)"
         R"("cache_creation_tokens":500,"output_tokens":100})";
}

void test_read_turn_planner_response() {
  TurnRead zero = turn_from_json(planner_line(R"("step_index":0,)").c_str());
  expect(zero.parsed && zero.fields.is_assistant && zero.fields.is_antigravity,
         "PLANNER_RESPONSE is an Antigravity assistant turn");
  expect(zero.message_id == "agy-step:0", "step_index 0 gives agy-step:0");
  expect(zero.timestamp == "2026-05-10T11:30:00.000Z" && zero.model == "carbon",
         "created_at and model map to timestamp and model");
  expect(zero.fields.usage.input_tokens == 1000 &&
             zero.fields.usage.cache_read_tokens == 2000 &&
             zero.fields.usage.cache_write_tokens == 500 &&
             zero.fields.usage.output_tokens == 100 &&
             zero.fields.usage.cache_write_5m_tokens == 0 &&
             zero.fields.usage.cache_write_1h_tokens == 0 &&
             zero.fields.usage.web_search_requests == 0,
         "usage maps to flat cache write with no TTL split");
  expect(turn_from_json(planner_line("").c_str()).message_id.empty(),
         "absent step_index gives no id");
  expect(turn_from_json(planner_line(R"("step_index":null,)").c_str())
             .message_id.empty(),
         "null step_index gives no id");
  expect(turn_from_json(planner_line(R"("step_index":"7",)").c_str())
                 .message_id == "agy-step:7",
         "string step_index renders verbatim");
  expect(turn_from_json(planner_line(R"("step_index":"",)").c_str())
                 .message_id == "agy-step:",
         "empty string step_index is still an id");
  expect(turn_from_json(planner_line(R"("step_index":-3,)").c_str())
                 .message_id == "agy-step:-3",
         "negative integer step_index renders its text");
  expect(turn_from_json(planner_line(R"("step_index":18446744073709551615,)")
                            .c_str())
                 .message_id == "agy-step:18446744073709551615",
         "unsigned 64-bit step_index renders its text");
  expect(turn_from_json(planner_line(R"("step_index":7.5,)").c_str())
             .message_id.empty(),
         "float step_index gives no id");
  expect(turn_from_json(planner_line(R"("step_index":true,)").c_str())
             .message_id.empty(),
         "bool step_index gives no id");
  expect(turn_from_json(planner_line(R"("step_index":{"a":1},)").c_str())
             .message_id.empty(),
         "object step_index gives no id");
  expect(turn_from_json(planner_line(R"("step_index":1,"step_index":2,)")
                            .c_str())
                 .message_id == "agy-step:2",
         "the last step_index wins");
  expect(turn_from_json(planner_line(R"("step_index":1,"step_index":null,)")
                            .c_str())
             .message_id.empty(),
         "a later null step_index clears the id");

  TurnRead type_last = turn_from_json(
      R"({"step_index":4,"created_at":"2026-05-10T11:30:00Z","input_tokens":9,)"
      R"("type":"PLANNER_RESPONSE"})");
  expect(type_last.fields.is_antigravity && type_last.message_id == "agy-step:4" &&
             type_last.fields.usage.input_tokens == 9,
         "type may follow the fields it selects");
  TurnRead lenient = turn_from_json(
      R"({"type":"PLANNER_RESPONSE","created_at":5,"model":7,)"
      R"("input_tokens":"3","cache_read_tokens":-1,"cache_creation_tokens":2.9,)"
      R"("output_tokens":true})");
  expect(lenient.timestamp.empty() && lenient.model.empty() &&
             lenient.fields.usage.input_tokens == 0 &&
             lenient.fields.usage.cache_read_tokens == 0 &&
             lenient.fields.usage.cache_write_tokens == 2 &&
             lenient.fields.usage.output_tokens == 0,
         "planner fields are coerced leniently");
  TurnRead overrides_message = turn_from_json(
      R"({"type":"PLANNER_RESPONSE","message":{"role":"user","id":"m"}})");
  expect(overrides_message.fields.is_assistant && overrides_message.message_id.empty(),
         "a PLANNER_RESPONSE line ignores any message object");
  TurnRead other_type = turn_from_json(
      R"({"type":"USER_INPUT","step_index":1,"created_at":"2026-05-10T11:30:00Z"})");
  expect(other_type.parsed && !other_type.fields.is_assistant &&
             !other_type.fields.is_antigravity,
         "other Antigravity line types are not turns");
  expect(!turn_from_json(R"({"type":5,"created_at":"x"})").fields.is_antigravity,
         "a non-string type is not a planner response");
  expect(turn_from_json(R"({"\ud800":1,"type":"PLANNER_RESPONSE"})")
             .fields.is_antigravity,
         "an undecodable top-level key is skipped");
}

std::string selected_by(const std::string &json) {
  simdjson::ondemand::parser parser;
  simdjson::padded_string text{std::string_view(json)};
  walker::ModelSelection selection;
  const bool noted = selection.note(parser, text);
  walker::TurnFields turn;
  turn.is_antigravity = true;
  selection.apply(turn);
  expect(noted != turn.model.empty(), "note reports a selection");
  return std::string(turn.model);
}

std::string settings_line(const std::string &type, const std::string &content) {
  return R"({"type":")" + type + R"(","content":")" + content + R"("})";
}

void test_model_selection() {
  const std::string notice =
      "<USER_SETTINGS_CHANGE>\\nThe user changed setting `Model Selection` ";
  const auto selected = [&](const std::string &target) {
    return selected_by(
        settings_line("USER_INPUT", notice + "from None to " + target));
  };
  expect(selected("Gemini 4 Hydrogen (Medium). More.") ==
             "gemini-4-hydrogen-medium",
         "a display name becomes a model id");
  expect(selected("Gemini 3.5 Flash (High).") == "gemini-3.5-flash-high",
         "a version dot survives");
  expect(selected("Orchestrator (Neon)\\nMore.") == "orchestrator-neon",
         "the name ends at the line");
  for (const char *target : {"None.", "()", "", "  "})
    expect(selected(target).empty(), "no model named");
  for (const std::string &line :
       {settings_line("PLANNER_RESPONSE", notice + "from a to Neon"),
        settings_line("USER_INPUT", "USER_SETTINGS_CHANGE"),
        settings_line("USER_INPUT", "<USER_SETTINGS_CHANGE> nothing"),
        settings_line("USER_INPUT", notice + "from a"),
        std::string(R"(["USER_SETTINGS_CHANGE"])"),
        std::string(R"({"content":7,"type":"USER_SETTINGS_CHANGE"})"),
        std::string(R"({"note":"USER_SETTINGS_CHANGE",)"),
        std::string(R"({"note":"USER_SETTINGS_CHANGE"} x)")})
    expect(selected_by(line).empty(), "another line selects nothing");
}

void test_read_turn_claude_message() {
  TurnRead assistant = turn_from_json(
      R"({"timestamp":"2026-05-10T11:30:00Z","message":{"role":"assistant",)"
      R"("id":"msg-1","model":"claude-opus-4-8","usage":{"input_tokens":5,)"
      R"("cache_creation":{"ephemeral_1h_input_tokens":6}}}})");
  expect(assistant.parsed && assistant.fields.is_assistant &&
             !assistant.fields.is_antigravity && assistant.message_id == "msg-1" &&
             assistant.model == "claude-opus-4-8" &&
             assistant.timestamp == "2026-05-10T11:30:00Z" &&
             assistant.fields.usage.input_tokens == 5 &&
             assistant.fields.usage.cache_write_1h_tokens == 6,
         "a Claude assistant line maps its message fields");
  expect(!turn_from_json(R"({"message":{"role":"user"}})").fields.is_assistant,
         "a user message is not an assistant turn");
  expect(!turn_from_json(R"({"role":"assistant"})").fields.is_assistant,
         "a line without a message object is not an assistant turn");
  expect(!turn_from_json(R"({"message":"assistant"})").fields.is_assistant,
         "a non-object message is not an assistant turn");
  TurnRead odd = turn_from_json(
      R"({"timestamp":5,"message":{"role":3,"id":"","model":9,"usage":4,)"
      R"("\ud800":1,"role":"assistant"},"\ud800":2})");
  expect(odd.fields.is_assistant && odd.message_id.empty() && odd.model.empty() &&
             odd.timestamp.empty(),
         "mistyped or undecodable message members are skipped");
  expect(!turn_from_json("[1]").parsed, "a non-object line does not parse as a turn");
}

void test_discover_antigravity_brain() {
  fs::path root = make_temp_dir("brain");
  fs::remove_all(root);
  write_file(root / "brain-a" / ".system_generated" / "logs" / "transcript.jsonl",
             "{}\n");
  write_file(root / "brain-b" / "notes.txt", "x");
  write_file(root / "brain-c" / ".system_generated" / "logs" / "other.jsonl",
             "{}\n");
  fs::create_directories(root / "brain-d" / ".system_generated" / "logs" /
                         "transcript.jsonl");
  write_file(root / "stray.txt", "x");
  write_file(root / "proj" / "sess.jsonl", "{}\n");

  walker::GroupMap without = walker::discover_groups({{root, false}}, -1e308);
  expect(without.count(walker::group_key("antigravity", "brain-a")) == 0 &&
             without.count(walker::group_key("proj", "sess")) == 1,
         "Antigravity groups are opt-in");
  walker::GroupMap groups = walker::discover_groups({{root, false}}, -1e308, true);
  auto found = groups.find(walker::group_key("antigravity", "brain-a"));
  expect(groups.size() == 2 && found != groups.end() && found->second.size() == 1 &&
             found->second[0] == root / "brain-a" / ".system_generated" /
                                     "logs" / "transcript.jsonl",
         "a brain directory yields its transcript under (antigravity, name)");
  walker::GroupMap pruned =
      walker::discover_groups({{root, false}}, 1e12, true);
  expect(pruned.empty(), "the mtime prune applies to Antigravity transcripts");
  walker::GroupMap twice =
      walker::discover_groups({{root, false}, {root, false}}, -1e308, true);
  expect(twice[walker::group_key("antigravity", "brain-a")].size() == 1,
         "the first root to claim an Antigravity session wins");
  fs::remove_all(root);
}

void test_antigravity_marker_names() {
  auto marker = [](const fs::path &name) {
    return walker::discovery_detail::may_be_antigravity_marker(name.native());
  };
  expect(marker(".system_generated"), "the marker name may be the marker");
  expect(marker(".System_GENERATED"),
         "an ASCII case variant may be the marker on a case-insensitive filesystem");
  expect(marker(fs::path(u8".ſystem_generated")) &&
             marker(fs::path(u8"café")),
         "any non-ASCII name may fold onto the marker");
  expect(!marker(".system_generatex") && !marker("system_generated_") &&
             !marker("logs") && !marker(""),
         "other ASCII names are not the marker");
}

void test_antigravity_probe_skips_marker_free_slugs() {
  fs::path root = make_temp_dir("ag-probe");
  fs::remove_all(root);
  fs::path claude_only = root / "claude-only";
  fs::path ag_real = root / "ag-real";
  fs::path ag_mixed = root / "ag-mixed";
  write_file(claude_only / "s1.jsonl", "{}\n");
  write_file(ag_real / ".system_generated" / "logs" / "transcript.jsonl",
             "{}\n");
  write_file(ag_mixed / ".System_Generated" / "note.txt", "x\n");

  std::unordered_set<std::string> probed;
  auto groups = walker::discovery_detail::discover_groups_with_probe(
      {{root, false}}, -1e308, true,
      [&](const fs::path &brain, auto &&on_file) {
        probed.insert(brain.filename().string());
        walker::probe_antigravity_transcript(brain, on_file);
      });
  expect(probed.count("claude-only") == 0,
         "marker-free slug is not probed for Antigravity");
  expect(probed.count("ag-real") == 1 && probed.count("ag-mixed") == 1 &&
             probed.size() == 2,
         "only marker-bearing slugs are probed for Antigravity");
  expect(groups.count(walker::group_key("claude-only", "s1")) == 1 &&
             groups.count(walker::group_key("antigravity", "ag-real")) == 1,
         "probe-filtered discovery still returns Claude and Antigravity groups");

  probed.clear();
  walker::discovery_detail::discover_groups_with_probe(
      {{root, false}}, -1e308, false,
      [&](const fs::path &brain, auto &&on_file) {
        probed.insert(brain.filename().string());
        walker::probe_antigravity_transcript(brain, on_file);
      });
  expect(probed.empty(),
         "include_antigravity=false does not probe any slug");
  fs::remove_all(root);
}

void test_search_hit_order() {
  const auto hit = [](double timestamp, const char *session, uint32_t line,
                      const char *path) {
    walker::search::Hit value{};
    value.timestamp = timestamp;
    value.session_id = session;
    value.line_number = line;
    value.file_path = path;
    return value;
  };
  const walker::search::Hit ordered[] = {
      hit(2.0, "b", 2, "root/proj-old/s.jsonl"),
      hit(2.0, "b", 2, "root/proj/s.jsonl"),
      hit(2.0, "b", 3, "root/a/s.jsonl"),
      hit(2.0, "c", 1, "root/a/s.jsonl"),
      hit(1.0, "a", 1, "root/a/s.jsonl"),
  };
  for (size_t index = 0; index + 1 < std::size(ordered); ++index) {
    expect(walker::search::hitPrecedes(ordered[index], ordered[index + 1]),
           "hit order: earlier precedes later");
    expect(!walker::search::hitPrecedes(ordered[index + 1], ordered[index]),
           "hit order: later does not precede earlier");
  }
}

void test_pool_for_model() {
  using walker::Pool;
  expect(walker::pool_for_model("Claude-Opus-5-5") == Pool::ThirdParty,
         "pool_for_model: mixed-case claude is 3p");
  expect(walker::pool_for_model("Gemini-3-Pro") == Pool::Gemini,
         "pool_for_model: mixed-case gemini is gemini");
  expect(walker::pool_for_model("gpt-9") == Pool::None,
         "pool_for_model: unknown model has no pool");
  expect(walker::pool_for_model("") == Pool::None,
         "pool_for_model: empty model has no pool");
  expect(walker::pool_for_model("mythos") == Pool::ThirdParty,
         "pool_for_model: a needle equal to the whole text matches");
  expect(walker::pool_for_model("FLASH") == Pool::Gemini &&
             walker::pool_for_model("x-neon-y") == Pool::Gemini,
         "pool_for_model: later gemini needles match");
  expect(walker::pool_for_model("gemini-claude") == Pool::ThirdParty,
         "pool_for_model: the 3p list is tried first");
  expect(walker::pool_for_model("clau") == Pool::None &&
             walker::pool_for_model("clauXde") == Pool::None,
         "pool_for_model: partial needles do not match");
}

namespace ph = walker::pace_hourly;

void test_pace_hourly_parse_args() {
  ph::Args ok = ph::parse_args(
      {"--win-start", "12.5", "--now", "99", "--pool", "gemini",
       "--projects-root", "p", "--extra-projects-root", "e", "--archive-root",
       "a", "--no-config"});
  expect(ok.error.empty() && ok.win_start_unix == 12.5 && *ok.now_unix == 99 &&
             *ok.pool == walker::Pool::Gemini && *ok.projects_root == "p" &&
             ok.extra_projects_roots.size() == 1 &&
             ok.archive_roots.size() == 1 && !ok.read_config,
         "pace-hourly parses every flag");
  expect(*ph::parse_args({"--win-start", "0", "--pool", "3p"}).pool ==
             walker::Pool::ThirdParty,
         "pace-hourly --pool 3p");
  expect(ph::parse_args({"--version"}).show_version, "pace-hourly --version");
  expect(ph::parse_args({}).error.find("--win-start") != std::string::npos,
         "pace-hourly requires --win-start");
  expect(ph::parse_args({"--win-start"}).error.find("needs a value") !=
             std::string::npos,
         "pace-hourly flag without a value");
  expect(ph::parse_args({"--win-start", "x"}).error.find("--win-start") !=
             std::string::npos,
         "pace-hourly invalid --win-start");
  expect(ph::parse_args({"--win-start", "0", "--now", "x"}).error.find("--now") !=
             std::string::npos,
         "pace-hourly invalid --now");
  expect(ph::parse_args({"--win-start", "12abc"}).error.find("--win-start") !=
             std::string::npos,
         "pace-hourly rejects trailing junk in --win-start");
  expect(ph::parse_args({"--win-start", "0", "--now", "12abc"}).error.find(
             "--now") != std::string::npos,
         "pace-hourly rejects trailing junk in --now");
  expect(!ph::parse_args({"--win-start", " 12"}).error.empty() &&
             !ph::parse_args({"--win-start", ""}).error.empty() &&
             !ph::parse_args({"--win-start", "0x10"}).error.empty(),
         "pace-hourly rejects blank, padded and hex numbers");
  expect(ph::parse_args({"--win-start", "+5", "--now", "1e3"}).error.empty() &&
             ph::parse_args({"--win-start", "-5"}).win_start_unix == -5.0,
         "pace-hourly accepts plus, exponent and negative numbers");
  expect(ph::parse_args({"--win-start", "0", "--pool", "b"}).error.find("--pool") !=
             std::string::npos,
         "pace-hourly unknown --pool");
  expect(ph::parse_args({"--win-start", "0", "--period", "5"}).error.find(
             "unknown flag") != std::string::npos,
         "pace-hourly rejects --period");
}

void test_pace_hourly_buckets_and_output() {
  expect(*ph::bucket_count(0, 7199) == 2 && *ph::bucket_count(0, 7200) == 3,
         "bucket_count floors whole hours and adds one");
  expect(*ph::bucket_count(100, 50) == 1, "bucket_count is at least one");
  expect(*ph::bucket_count(0, 3600.0 * 999999) == 1000000 &&
             !ph::bucket_count(0, 3600.0 * 1000000).has_value(),
         "bucket_count is capped at 1000000");
  expect(ph::parse_args({"--win-start", "nan"}).error.find("--win-start") !=
                 std::string::npos &&
             ph::parse_args({"--win-start", "0", "--now", "inf"}).error.find(
                 "--now") != std::string::npos,
         "pace-hourly rejects non-finite --win-start and --now");
  std::vector<double> hourly(3, 0.0);
  ph::merge_sparse(hourly, {{0, 1.5}, {2, 0.25}});
  ph::merge_sparse(hourly, {{2, 0.25}});
  expect(near(hourly[0], 1.5) && near(hourly[1], 0.0) && near(hourly[2], 0.5),
         "merge_sparse adds each group into the dense array");
  expect(ph::format_output({0.0}, 1780000000.123456, 0, 0, 0).find(
             "\"win_start\":1780000000.123456,") != std::string::npos,
         "pace-hourly prints win_start so it round-trips");
  expect(ph::format_output({0.0, 1.25}, 1780000000, 3, 2, 7) ==
             "{\"hourly\":[0.000000,1.250000],\"win_start\":1780000000,"
             "\"buckets\":2,\"files_walked\":3,\"groups\":2,"
             "\"elapsed_ms\":7}\n",
         "pace-hourly output keys and order");
}

std::string pace_line(const char *timestamp, const char *id, const char *model,
                      int input_tokens) {
  std::string line = std::string("{\"timestamp\":\"") + timestamp +
                     "\",\"message\":{\"role\":\"assistant\"";
  if (*id)
    line += std::string(",\"id\":\"") + id + "\"";
  if (*model)
    line += std::string(",\"model\":\"") + model + "\"";
  return line + ",\"usage\":{\"input_tokens\":" +
         std::to_string(input_tokens) + "}}}\n";
}

std::string planner_response(const char *timestamp, const char *model,
                             int input_tokens) {
  std::string line = std::string("{\"type\":\"PLANNER_RESPONSE\",\"created_at\":\"") +
                     timestamp + "\",\"input_tokens\":" +
                     std::to_string(input_tokens);
  if (*model)
    line += std::string(",\"model\":\"") + model + "\"";
  return line + "}\n";
}

// opus 5.5 input is 4 USD per million tokens (sonnet default 3 USD).
void test_pace_hourly_walk() {
  const double win_start = *walker::parse_iso8601("2026-05-10T00:00:00Z");
  fs::path root = make_temp_dir("pace-walk");
  fs::remove_all(root);
  fs::path first = root / "proj" / "a.jsonl";
  fs::path second = root / "proj" / "b.jsonl";
  write_file(first,
             pace_line("2026-05-10T00:10:00Z", "m1", "claude-opus-5-5", 1000000) +
             "not json\n\n" +
             pace_line("2026-05-10T01:10:00Z", "", "", 1000000) +
             pace_line("2026-05-09T23:00:00Z", "early", "claude-opus-5-5", 5) +
             pace_line("2026-05-10T00:20:00Z", "m1", "claude-opus-5-5", 9) +
             pace_line("", "no-time", "claude-opus-5-5", 5) +
             pace_line("2026-05-10T09:00:00Z", "late", "claude-opus-5-5", 5) +
             "{\"message\":{\"role\":\"user\"}}\n[1]\n");
  write_file(second,
             pace_line("2026-05-10T00:30:00Z", "m1", "claude-opus-5-5", 9) +
             pace_line("2026-05-10T00:40:00Z", "", "", 1000000));
  ph::WalkSettings settings;
  settings.win_start_unix = win_start;
  settings.buckets = 3;

  ph::SparseBuckets all = ph::walk_group({first, second, root / "gone.jsonl"},
                                          settings);
  expect(all.size() == 2 && all[0].first == 0 && all[1].first == 1 &&
             near(all[1].second, 4.0),
         "pace-hourly walk: dedup across the group, drops, sparse buckets");
  // Bucket 0: m1 (4 USD) plus the carry-less empty-model turn in file b
  // (sonnet default, 3 USD).
  expect(near(all[0].second, 7.0),
         "pace-hourly walk: a model never carries across files");
  expect(all[1].first == 1,
         "pace-hourly walk: an empty model takes the file's carried model");

  // A truncated copy must not poison the id: the first copy has no timestamp.
  fs::path poisoned = root / "poison" / "c.jsonl";
  write_file(poisoned,
             pace_line("", "dup", "claude-opus-5-5", 9) +
             pace_line("2026-05-10T00:05:00Z", "dup", "claude-opus-5-5", 1000000));
  ph::SparseBuckets poison_result = ph::walk_group({poisoned}, settings);
  expect(poison_result.size() == 1 && near(poison_result[0].second, 4.0),
         "pace-hourly walk: an invalid copy does not suppress a valid one");

  // A turn past the last bucket is dropped; its model still carries forward.
  fs::path overflow = root / "overflow" / "d.jsonl";
  write_file(overflow,
             pace_line("2026-05-10T05:00:00Z", "", "claude-opus-5-5", 9) +
             pace_line("2026-05-10T00:05:00Z", "", "", 1000000));
  ph::SparseBuckets overflow_result = ph::walk_group({overflow}, settings);
  expect(overflow_result.size() == 1 && near(overflow_result[0].second, 4.0),
         "pace-hourly walk: out-of-range turns still feed the model carry");

  // Pool filter: only Antigravity turns whose carried model is in the pool.
  fs::path pooled = root / "antigravity" / "e.jsonl";
  write_file(pooled,
             planner_response("2026-05-10T00:05:00Z", "gemini-3-pro", 1000000) +
             planner_response("2026-05-10T00:06:00Z", "", 1000000) +
             planner_response("2026-05-10T01:05:00Z", "claude-opus-5-5", 1000000) +
             pace_line("2026-05-10T02:05:00Z", "", "gemini-3-pro", 1000000));
  settings.pool = walker::Pool::Gemini;
  ph::SparseBuckets gemini = ph::walk_group({pooled}, settings);
  expect(gemini.size() == 1 && gemini[0].first == 0,
         "pace-hourly walk: --pool gemini counts only Antigravity gemini turns");
  settings.pool = walker::Pool::ThirdParty;
  ph::SparseBuckets third_party = ph::walk_group({pooled}, settings);
  expect(third_party.size() == 1 && third_party[0].first == 1 &&
             near(third_party[0].second, 4.0),
         "pace-hourly walk: --pool 3p counts only Antigravity 3p turns");
  settings.pool.reset();
  expect(ph::walk_group({pooled}, settings).size() == 3,
         "pace-hourly walk: without --pool every accepted turn counts");

  // CRLF line endings, an unparseable timestamp, and an out-of-window copy
  // followed by an in-window copy of the same id.
  fs::path crlf = root / "crlf" / "f.jsonl";
  std::string crlf_line = pace_line("2026-05-10T00:05:00Z", "", "claude-opus-5-5", 1000000);
  crlf_line.insert(crlf_line.size() - 1, "\r");
  write_file(crlf,
             crlf_line + pace_line("not-a-time", "bad", "claude-opus-5-5", 9) +
             pace_line("2026-05-09T23:00:00Z", "twin", "claude-opus-5-5", 9) +
             pace_line("2026-05-10T00:06:00Z", "twin", "claude-opus-5-5", 1000000));
  ph::SparseBuckets crlf_result = ph::walk_group({crlf}, settings);
  expect(crlf_result.size() == 1 && near(crlf_result[0].second, 8.0),
         "pace-hourly walk: CRLF lines count, bad timestamps drop, an in-window "
         "copy follows an out-of-window one");

  // The full command over the same tree, with exit codes and stdout.
  const std::string win = std::to_string(static_cast<long long>(win_start));
  const std::string now = std::to_string(static_cast<long long>(win_start) + 7200);
  expect(ph::run({"--win-start", win, "--now", now, "--projects-root",
                  root.string(), "--no-config"}) == 0,
         "pace-hourly run succeeds over a transcript tree");
  expect(ph::run({"--version"}) == 0, "pace-hourly run prints the version");
  expect(ph::run({"--no-config"}) == 2, "pace-hourly run rejects a usage error");
  expect(ph::run({"--win-start", "0", "--now", "1e15", "--no-config"}) == 2,
         "pace-hourly run rejects a window over the bucket bound");
  fs::remove_all(root);
}

// True when a raw line would count as a turn: simdjson accepts it and
// read_turn reads it as an assistant turn.
bool line_counts(const std::string &line) {
  static simdjson::ondemand::parser parser;
  static std::string id_storage;
  simdjson::padded_string text{std::string_view(line)};
  simdjson::ondemand::document document;
  if (parser.iterate(text).get(document) != simdjson::SUCCESS)
    return false;
  walker::TurnFields fields;
  return walker::read_turn(document, fields, id_storage) && fields.is_assistant;
}

// SPEC: a line is one complete JSON value followed only by whitespace.
// simdjson reports truncation lazily, so every proper prefix of a valid line
// is tried: none may count, wherever the cut falls.
void test_read_turn_rejects_incomplete_lines() {
  const std::string claude =
      R"({"timestamp":"2026-05-10T11:30:00Z","message":{"role":"assistant",)"
      R"("id":"m","model":"claude-sonnet-4-6","usage":{"input_tokens":1000000,)"
      R"("cache_creation":{"ephemeral_5m_input_tokens":1},)"
      R"("server_tool_use":{"web_search_requests":1}},"content":[1,{"a":2}]},)"
      R"("extra":{"b":[3]}})";
  const std::string planner = planner_line(R"("step_index":3,)");
  for (const std::string *line : {&claude, &planner}) {
    expect(line_counts(*line), "a complete line counts");
    expect(line_counts(*line + " \t "), "trailing whitespace is allowed");
    size_t counted_prefixes = 0;
    for (size_t cut = 1; cut < line->size(); ++cut)
      counted_prefixes += line_counts(line->substr(0, cut)) ? 1 : 0;
    expect(counted_prefixes == 0, "no proper prefix of a line counts");
    expect(!line_counts(*line + R"({"x":1})"),
           "a second JSON value on the line is skipped");
    expect(!line_counts(*line + " 5") && !line_counts(*line + "}") &&
               !line_counts(*line + "[1]"),
           "trailing tokens after the value are skipped");
  }
  expect(!line_counts(claude.substr(0, claude.size() - 1)),
         "a Claude line missing its final brace is skipped");
}

// A truncated copy is skipped before dedup, so it does not claim its id and
// the later complete copy counts, in every mode that reads turns.
void test_incomplete_line_does_not_claim_its_id() {
  const double win_start = *walker::parse_iso8601("2026-05-10T00:00:00Z");
  fs::path root = make_temp_dir("incomplete");
  fs::remove_all(root);
  std::string truncated =
      pace_line("2026-05-10T00:10:00Z", "x", "claude-sonnet-4-6", 1000000);
  truncated.erase(truncated.size() - 2, 1); // drop the final brace
  fs::path transcript = root / "proj" / "s.jsonl";
  write_file(transcript,
             truncated + R"({"a":1}{"b":2})" "\n" +
                 pace_line("2026-05-10T00:20:00Z", "x", "claude-sonnet-4-6",
                           2000000));

  walker::GroupResult cost = walker::walk_group({transcript}, win_start, win_start);
  expect(near(cost.window, 6.0) && near(cost.trailing, 6.0),
         "cost: a truncated copy does not claim its id");
  auto records =
      walker::events::walk_group_events({transcript}, "proj", "s", win_start);
  expect(records.size() == 1 && near(records[0].usd, 6.0) &&
             records[0].id == "x",
         "events: a truncated copy does not claim its id");
  ph::WalkSettings settings;
  settings.win_start_unix = win_start;
  settings.buckets = 1;
  ph::SparseBuckets buckets = ph::walk_group({transcript}, settings);
  expect(buckets.size() == 1 && near(buckets[0].second, 6.0),
         "pace-hourly: a truncated copy does not claim its id");
  fs::remove_all(root);
}

// The grammar checker is the only accept/reject decision for --win-start and
// --now, so it is tested directly against the SPEC grammar.
void test_decimal_number_grammar() {
  for (const char *text : {"0", "5", "5.", ".5", "5.25", "+5", "-5", "1e3",
                           "1E+3", "1e-3", "-.5e10", "+5.e2", "007"})
    expect(ph::is_decimal_number(text), text);
  size_t accepted = 0;
  for (const char *text :
       {"", ".", "+", "-", "+-5", "-+5", "--5", "e5", ".e5", "1e", "1e+",
        "1e-", " 1", "1 ", "0x10", "0x1p3", "1_0", "nan", "inf", "-inf",
        "infinity", "1.2.3", "1e5.0", "1e5e5", "1,5", "5d", "\xd9\xa1"})
    accepted += ph::is_decimal_number(text) ? 1 : 0;
  expect(accepted == 0, "the grammar rejects every non-decimal form");
}

void test_pace_hourly_underflow_and_overflow() {
  ph::Args underflow =
      ph::parse_args({"--win-start", "1e-400", "--now", "-2.4e-324"});
  expect(underflow.error.empty() && underflow.win_start_unix == 0.0 &&
             *underflow.now_unix == 0.0,
         "an underflowing --win-start or --now is accepted as zero");
  ph::Args subnormal = ph::parse_args({"--win-start", "1e-310"});
  expect(subnormal.error.empty() && subnormal.win_start_unix == 1e-310,
         "a subnormal --win-start keeps its value");
  expect(ph::parse_args({"--win-start", "1e400"}).error.find("--win-start") !=
                 std::string::npos &&
             ph::parse_args({"--win-start", "0", "--now", "-1e400"})
                     .error.find("--now") != std::string::npos,
         "an overflowing --win-start or --now exits 2");
  expect(ph::parse_args({"--win-start", "1.7976931348623157e308"}).error.empty(),
         "the largest finite double is accepted");
}

// SPEC walk order: the parent transcript first, then subagents in ascending
// byte order of their logical file name (.jsonl.zst orders as .jsonl).
void test_group_walk_order() {
  fs::path root = make_temp_dir("walk-order");
  fs::remove_all(root);
  const double win_start = *walker::parse_iso8601("2026-05-10T00:00:00Z");
  fs::path parent = root / "proj" / "s1.jsonl";
  fs::path subagents = root / "proj" / "s1" / "subagents";
  write_file(parent, pace_line("2026-05-10T00:00:10Z", "x", "claude-sonnet-4-6",
                               1000000));
  write_file(subagents / "agent-q.jsonl",
             pace_line("2026-05-10T01:01:40Z", "x", "claude-sonnet-4-6", 2000000));
  write_file(subagents / "agent-a.jsonl", "{}\n");
  write_file(subagents / "agent-a-b.jsonl", "{}\n");
  write_file(subagents / "agent-b.jsonl.zst", "");
  write_file(subagents / "agent-B.jsonl", "{}\n");

  walker::GroupMap groups = walker::discover_groups({{root, false}}, -1e308);
  const std::vector<fs::path> expected = {
      parent, subagents / "agent-B.jsonl", subagents / "agent-a-b.jsonl",
      subagents / "agent-a.jsonl", subagents / "agent-b.jsonl.zst",
      subagents / "agent-q.jsonl"};
  expect(groups.size() == 1 &&
             groups[walker::group_key("proj", "s1")] == expected,
         "a group walks its parent first, then subagents by logical name");

  // The repro: the parent copy of id x counts (bucket 0); the subagent copy,
  // an hour later with twice the tokens, is the duplicate.
  ph::WalkSettings settings;
  settings.win_start_unix = win_start;
  settings.buckets = 3;
  ph::SparseBuckets buckets =
      ph::walk_group(groups[walker::group_key("proj", "s1")], settings);
  expect(buckets.size() == 1 && buckets[0].first == 0 &&
             near(buckets[0].second, 3.0),
         "pace-hourly: the parent copy of a duplicated id wins");
  const std::vector<fs::path> &paths = groups[walker::group_key("proj", "s1")];
  expect(near(walker::walk_group(paths, win_start, win_start).window, 3.0),
         "cost: the parent copy of a duplicated id wins");
  auto records = walker::events::walk_group_events(paths, "proj", "s1", win_start);
  expect(records.size() == 1 && near(records[0].usd, 3.0) &&
             records[0].id == "x",
         "events: the parent copy of a duplicated id wins");
  fs::remove_all(root);
}

std::string make_beacon_line_cpp(const std::string &ts, const std::string &kind,
                                 std::optional<double> eta,
                                 const std::string &summary) {
  std::ostringstream b;
  b << "{\\\"kind\\\":\\\"" << kind << "\\\"";
  if (eta.has_value()) {
    b << ",\\\"eta_seconds\\\":" << *eta;
  }
  b << ",\\\"summary\\\":\\\"" << summary << "\\\"}";
  return "{\"timestamp\":\"" + ts +
         "\",\"message\":{\"role\":\"assistant\",\"content\":[{\"type\":"
         "\"text\",\"text\":\"<progress-beacon>" +
         b.str() + "</progress-beacon>\"}]}}";
}

void write_zst_file(const fs::path &p, const std::string &body) {
  fs::create_directories(p.parent_path());
  std::vector<char> encoded(ZSTD_compressBound(body.size()));
  size_t written = ZSTD_compress(encoded.data(), encoded.size(), body.data(),
                                 body.size(), 1);
  expect(!ZSTD_isError(written), "zst fixture compresses");
  std::ofstream out(p, std::ios::binary);
  out.write(encoded.data(), static_cast<std::streamsize>(written));
}

void test_beacons_tail_edges() {
  fs::path root = make_temp_dir("beacons-tail-edges");
  expect(!walker::beacons::find_latest_from_tail(root / "missing.jsonl", 64)
              .has_value(),
         "tail reader returns nullopt for missing file");
  expect(!walker::beacons::find_latest_from_tail_with(
              0, 64, [](uint64_t, char *, size_t) { return true; })
              .has_value(),
         "tail reader returns nullopt for empty length");
  expect(!walker::beacons::find_latest_from_tail_with(
              16, 8, [](uint64_t, char *, size_t) { return false; })
              .has_value(),
         "tail reader returns nullopt on read failure");

  fs::path empty = root / "empty.jsonl";
  write_file(empty, "");
  expect(!walker::beacons::find_latest_from_tail(empty, 64).has_value(),
         "tail reader returns nullopt for empty file");

  // Single line without trailing LF + end-without-eta normalization
  fs::path single = root / "single.jsonl";
  write_file(single, make_beacon_line_cpp("2025-01-01T00:00:10Z", "end",
                                          std::nullopt, "end-no-eta"));
  auto single_hit = walker::beacons::find_latest_from_tail(single, 64);
  expect(single_hit.has_value() && single_hit->first.kind == "end" &&
             near(single_hit->first.eta_seconds, 0.0) &&
             single_hit->first.summary == "end-no-eta",
         "tail reader handles single line without LF and end without eta");

  // CRLF + earlier higher ts + later lower ts + malformed trailing record,
  // crossing small chunks
  fs::path crlf = root / "crlf.jsonl";
  std::string earlier =
      make_beacon_line_cpp("2025-01-01T00:00:20Z", "report", 20.0, "earlier");
  std::string tail =
      make_beacon_line_cpp("2025-01-01T00:00:10Z", "report", 10.0, "tail-low");
  write_file(crlf, earlier + "\r\n" + tail + "\r\n{\"truncated\":");
  auto crlf_hit = walker::beacons::find_latest_from_tail(crlf, 48);
  expect(crlf_hit.has_value() && crlf_hit->first.summary == "tail-low",
         "tail reader handles CRLF, malformed tail, and block-crossing line");

  // Beacon-free file -> nullopt
  fs::path no_beacon = root / "nobeacon.jsonl";
  write_file(no_beacon,
             "{\"timestamp\":\"2025-01-01T00:00:00Z\",\"message\":{\"role\":"
             "\"assistant\",\"content\":[{\"type\":\"text\",\"text\":\"hi\"}]}}"
             "\n");
  expect(!walker::beacons::find_latest_from_tail(no_beacon, 32).has_value(),
         "tail reader returns nullopt when no valid beacon exists");

  std::string long_record =
      "{\"timestamp\":\"2025-01-01T00:00:30Z\",\"message\":{\"role\":"
      "\"assistant\",\"content\":[{\"type\":\"text\",\"text\":\"" +
      std::string(1024 * 1024, 'x') + "\"}]}}";
  fs::path long_line = root / "long-line.jsonl";
  write_file(long_line, tail + "\n" + long_record + "\n");
  auto long_hit = walker::beacons::find_latest_from_tail(long_line, 1024);
  expect(long_hit.has_value() && long_hit->first.summary == "tail-low",
         "tail reader assembles a multi-block line and finds the prior beacon");
  fs::remove_all(root);
}

void test_beacons_fast_path_and_fallbacks() {
  fs::path root1 = make_temp_dir("beacons-fp-r1");
  fs::path root2 = make_temp_dir("beacons-fp-r2");
  fs::path arch = make_temp_dir("beacons-fp-arch");

  fs::path slug1 = root1 / "proj-a";
  fs::path parent = slug1 / "sid1.jsonl";
  std::string l_high =
      make_beacon_line_cpp("2025-01-01T00:00:20Z", "report", 20.0, "earlier");
  std::string l_tail =
      make_beacon_line_cpp("2025-01-01T00:00:10Z", "report", 10.0, "tail-win");
  write_file(parent, l_high + "\n" + l_tail + "\n");
  write_file(slug1 / "other" / "subagents" / "agent-sid1.jsonl",
             make_beacon_line_cpp("2025-01-01T00:00:30Z", "report", 5.0,
                                  "nested") +
                 "\n");

  fs::path arch_slug = arch / "proj-a";
  std::string zst_body = make_beacon_line_cpp("2025-01-01T00:00:40Z", "report",
                                              1.0, "archive-zst") +
                         "\n";
  write_zst_file(arch_slug / "sid1.jsonl.zst", zst_body);

  auto resolve = [](const std::vector<walker::ResolvedRoot> &roots,
                    const std::string &sid) {
    return walker::beacons::resolve_latest_with(
        roots, sid,
        [](const fs::path &p) {
          return walker::beacons::find_latest_from_tail(p);
        },
        [](const fs::path &p) {
          return walker::beacons::find_latest_in_path(p);
        });
  };

  std::vector<walker::ResolvedRoot> live_and_arch = {{root1, false},
                                                     {arch, true}};
  auto hit = resolve(live_and_arch, "sid1");
  expect(hit.has_value() && hit->first.summary == "tail-win",
         "unique live plain parent overrides nested subagent and archive zst");

  // Append visible immediately on next lookup
  std::string l_next =
      make_beacon_line_cpp("2025-01-01T00:00:25Z", "report", 5.0, "appended");
  write_file(parent, l_high + "\n" + l_tail + "\n" + l_next + "\n");
  auto hit_app = resolve(live_and_arch, "sid1");
  expect(hit_app.has_value() && hit_app->first.summary == "appended",
         "appended beacon is visible on next lookup");

  // Multiple plain parents across roots -> fallback
  write_file(root2 / "proj-b" / "sid1.jsonl",
             make_beacon_line_cpp("2025-01-01T00:00:05Z", "report", 9.0,
                                  "second") +
                 "\n");
  std::vector<walker::ResolvedRoot> multi = {
      {root1, false}, {root2, false}, {arch, true}};
  auto hit_multi = resolve(multi, "sid1");
  expect(hit_multi.has_value() && hit_multi->first.summary == "archive-zst",
         "multiple plain parents fall back to highest timestamp");

  // Archive-only plain parent -> fallback (highest ts wins, not physical tail)
  write_file(arch_slug / "archonly.jsonl", l_high + "\n" + l_tail + "\n");
  std::vector<walker::ResolvedRoot> arch_only = {{arch, true}};
  auto hit_arch = resolve(arch_only, "archonly");
  expect(hit_arch.has_value() && hit_arch->first.summary == "earlier",
         "archive-only plain parent falls back to highest timestamp");

  // Compressed-only fallback
  write_zst_file(arch_slug / "zstonly.jsonl.zst", zst_body);
  auto hit_zst = resolve(arch_only, "zstonly");
  expect(hit_zst.has_value() && hit_zst->first.summary == "archive-zst",
         "compressed-only transcript falls back cleanly");

  // Parent without valid beacon -> subagent fallback
  write_file(slug1 / "empty-parent.jsonl", "not a beacon\n");
  write_file(slug1 / "other" / "subagents" / "agent-empty-parent.jsonl",
             make_beacon_line_cpp("2025-01-01T00:00:50Z", "end", std::nullopt,
                                  "sub-fallback") +
                 "\n");
  std::vector<walker::ResolvedRoot> live_only = {{root1, false}};
  auto hit_sub = resolve(live_only, "empty-parent");
  expect(hit_sub.has_value() && hit_sub->first.summary == "sub-fallback",
         "beacon-free parent falls back to subagent");

  // Unreadable/missing root returns nullopt from unique-parent probe
  expect(!walker::beacons::find_unique_live_plain_parent(
              {{root1 / "missing", false}}, "sid1")
              .has_value(),
         "missing root returns nullopt from unique-parent probe");

  fs::remove_all(root1);
  fs::remove_all(root2);
  fs::remove_all(arch);
}

#ifndef _WIN32
void test_beacons_probe_error_falls_back() {
  if (running_as_root()) {
    skip_test("running as root");
    return;
  }
  fs::path live = make_temp_dir("beacons-probe-live");
  fs::path unknown = make_temp_dir("beacons-probe-unknown");
  fs::path slug = live / "proj";
  write_file(slug / "sid1.jsonl",
             make_beacon_line_cpp("2025-01-01T00:00:10Z", "report", 10.0,
                                  "parent-tail") +
                 "\n");
  write_file(slug / "nested" / "subagents" / "agent-sid1.jsonl",
             make_beacon_line_cpp("2025-01-01T00:00:30Z", "report", 5.0,
                                  "nested") +
                 "\n");
  fs::path locked = unknown / "locked";
  fs::create_directories(locked);
  ::chmod(locked.c_str(), 0000);

  auto hit = walker::beacons::resolve_latest_with(
      {{live, false}, {unknown, false}}, "sid1",
      [](const fs::path &p) {
        return walker::beacons::find_latest_from_tail(p);
      },
      [](const fs::path &p) {
        return walker::beacons::find_latest_in_path(p);
      });

  ::chmod(locked.c_str(), 0755);
  fs::remove_all(live);
  fs::remove_all(unknown);
  expect(hit.has_value() && hit->first.summary == "nested",
         "probe permission error falls back to accessible transcripts");
}
#endif

void test_beacons_fast_path_decoy_counts() {
  fs::path root = make_temp_dir("beacons-fp-decoys");
  fs::path slug = root / "proj";
  fs::create_directories(slug / "nested" / "subagents");
  write_file(root / "stray.txt", "ignored");
#ifndef _WIN32
  fs::create_directory_symlink(root / "missing-project", root / "stale-project");
#endif

  std::string filler =
      "{\"timestamp\":\"2025-01-01T00:00:00Z\",\"message\":{\"role\":"
      "\"assistant\",\"content\":[{\"type\":\"text\",\"text\":\"" +
      std::string(500, 'x') + "\"}]}}\n";
  std::string decoy_body;
  for (int i = 0; i < 50; ++i)
    decoy_body += filler;
  for (int i = 0; i < 20; ++i) {
    write_file(slug / ("decoy-" + std::to_string(i) + ".jsonl"), decoy_body);
  }
  std::string target_body;
  for (int i = 0; i < 400; ++i)
    target_body += filler;
  target_body +=
      make_beacon_line_cpp("2025-01-01T00:01:00Z", "report", 30.0, "tail-hit") +
      "\n";
  fs::path target = slug / "target-sid.jsonl";
  write_file(target, target_body);

  std::vector<fs::path> opened;
  size_t fallback_opens = 0;
  uint64_t bytes_read = 0;
  uint64_t min_offset = UINT64_MAX;

  std::vector<walker::ResolvedRoot> resolved = {{root, false}};
  auto hit = walker::beacons::resolve_latest_with(
      resolved, "target-sid",
      [&](const fs::path &p) {
        opened.push_back(p);
        std::ifstream in(p, std::ios::binary | std::ios::ate);
        auto end_pos = static_cast<uint64_t>(in.tellg());
        return walker::beacons::find_latest_from_tail_with(
            end_pos, 4096, [&](uint64_t off, char *dst, size_t len) -> bool {
              in.seekg(static_cast<std::streamoff>(off), std::ios::beg);
              in.read(dst, static_cast<std::streamsize>(len));
              if (!in || static_cast<size_t>(in.gcount()) != len)
                return false;
              bytes_read += len;
              if (off < min_offset)
                min_offset = off;
              return true;
            });
      },
      [&](const fs::path &) -> std::optional<std::pair<walker::beacons::Beacon, double>> {
        ++fallback_opens;
        return std::nullopt;
      });

  expect(hit.has_value() && hit->first.summary == "tail-hit",
         "fast path finds tail-hit among decoys");
  expect(opened.size() == 1 && opened[0] == target,
         "fast path opens only target parent (zero decoys)");
  expect(fallback_opens == 0, "fast path does not invoke fallback");
  expect(bytes_read < target_body.size() && min_offset > 0,
         "fast path reads only target tail, never prefix");
  fs::remove_all(root);
}

walker::search::CwdFilter cwd_filter(const std::string &value) {
  return walker::search::CwdFilter::parse(value, std::string("/work/base"));
}

std::vector<std::string> cwd_keys(const std::string &value,
                                  const std::string &invoking) {
  return walker::search::CwdFilter::parse(value, invoking).keys;
}

bool cwd_rejected(const std::string &value,
                  const std::optional<std::string> &invoking) {
  try {
    walker::search::CwdFilter::parse(value, invoking);
  } catch (const std::runtime_error &) {
    return true;
  }
  return false;
}

void test_cwd_windows_and_posix_matching() {
  const std::string recorded = "C:\\Dev\\Example\\Project";
  for (const char *spelling :
       {"C:\\Dev\\Example\\Project", "C:/Dev/Example/Project",
        "c:\\dev\\example\\project", "C:\\Dev\\Example\\Project\\",
        "C:/Dev/Example/Project//", "C:\\Dev\\Example\\other\\..\\.\\Project"})
    expect(cwd_filter(spelling).matches(recorded), "Windows spellings match");
  expect(!cwd_filter("C:\\Dev\\Example").matches(recorded),
         "ancestor does not match");
  expect(!cwd_filter("D:\\Dev\\Example\\Project").matches(recorded),
         "other drive does not match");
  for (const char *spelling : {"/work/Project", "/work/Project/",
                               "/work/./Project", "/work/x/../Project",
                               "//work/Project"})
    expect(cwd_filter(spelling).matches("/work/Project"),
           "POSIX spellings match");
  for (const char *spelling :
       {"/work/project", "/work", "/work/Project-extra", "/"})
    expect(!cwd_filter(spelling).matches("/work/Project"),
           "POSIX stays exact and case-sensitive");
  expect(cwd_keys("/..", "/work/base") == std::vector<std::string>{"p|/"},
         "dot-dot never climbs above the root");
}

void test_cwd_git_bash_and_unc() {
  auto both = cwd_filter("/c/Dev/Example/Project");
  expect(both.matches("C:\\Dev\\Example\\Project"), "Git Bash drive reading");
  expect(both.matches("/c/Dev/Example/Project"), "Git Bash literal reading");
  expect(!both.matches("/c/dev/example/project"), "literal reading is exact");
  expect(cwd_filter("/c").matches("C:\\"), "bare drive alias");
  expect(cwd_filter("/cc/x").keys.size() == 1, "two-letter first component");
  expect(!cwd_filter("C:\\Dev\\Example\\Project").matches("/c/Dev/Example/Project"),
         "recorded side is literal");
  const std::string unc = "\\\\server\\share\\Project";
  for (const char *spelling : {"\\\\server\\share\\Project",
                               "//SERVER/share/project/",
                               "\\\\SERVER\\\\SHARE\\Project\\"})
    expect(cwd_filter(spelling).matches(unc), "UNC spellings match");
  expect(!cwd_filter("\\\\server\\share\\Other").matches(unc), "UNC differs");
  expect(cwd_filter("//server").keys ==
             std::vector<std::string>{"p|/server"},
         "double slash with one component is POSIX only");
  expect(cwd_filter("///xy/z").keys == std::vector<std::string>{"p|/xy/z"},
         "triple slash is not UNC");
  expect(cwd_filter("//ab/cd").keys.size() == 2, "double slash reads as UNC too");
  expect(cwd_filter("//a/b").keys.size() == 3, "all three readings");
}

void test_cwd_case_folding() {
  const std::pair<const char *, const char *> pairs[] = {
      {"\xC3\x89t\xC3\xA9", "\xC3\xA9t\xC3\xA9"},
      {"\xC5\x81\xC3\xB3" "d\xC5\xBA", "\xC5\x82\xC3\xB3" "d\xC5\xBA"},
      {"\xC5\xB8", "\xC3\xBF"},
      {"\xC4\xB9\xC5\xB9", "\xC4\xBA\xC5\xBA"},
      {"\xCE\x91\xCE\x92", "\xCE\xB1\xCE\xB2"},
      {"\xD0\x96\xD0\x81", "\xD0\xB6\xD1\x91"},
      {"\xC4\xB0", "\xC4\xB0"}};
  for (const auto &[upper, lower] : pairs)
    expect(cwd_keys(std::string("C:\\") + upper, "/x") ==
               cwd_keys(std::string("c:\\") + lower, "/x"),
           "Windows case folding covers the documented alphabets");
  expect(cwd_keys("/work/\xC3\x89", "/x") != cwd_keys("/work/\xC3\xA9", "/x"),
         "POSIX keeps case");
  expect(cwd_keys("C:\\\xC3\x97", "/x") != cwd_keys("C:\\\xC3\xB7", "/x"),
         "multiplication sign is not a letter");
  expect(walker::search::foldCodePoint(0x3A2) == 0x3A2, "unassigned Greek");
  expect(walker::search::foldCodePoint(0x138) == 0x138, "kra is unchanged");
  expect(walker::search::foldWindows("\xFF\xC3") == "\xFF\xC3",
         "invalid UTF-8 bytes are left as written");
  expect(walker::search::foldWindows("A\xF0\x9F\x98\x80") ==
             "a\xF0\x9F\x98\x80",
         "four-byte sequences survive folding");
  expect(walker::search::foldWindows("\xE2\x82\xAC") == "\xE2\x82\xAC",
         "three-byte sequences survive folding");
}

void test_cwd_relative_and_errors() {
  expect(cwd_keys(".", "/work/base") == std::vector<std::string>{"p|/work/base"},
         "dot is the invoking directory");
  expect(cwd_keys("a/../b/./c", "/work/base") ==
             std::vector<std::string>{"p|/work/base/b/c"},
         "relative path is normalized");
  expect(cwd_keys("../../../..", "/work/base") ==
             std::vector<std::string>{"p|/"},
         "relative climb stops at the root");
  expect(cwd_keys("a\\b", "/work/base") ==
             std::vector<std::string>{"p|/work/base/a\\b"},
         "POSIX base keeps backslashes");
  expect(cwd_keys("child", "C:\\Users\\Me") ==
             std::vector<std::string>{"w|c:\\users\\me\\child"},
         "Windows base folds");
  expect(cwd_keys("a\\b/c", "C:\\Users\\Me") ==
             std::vector<std::string>{"w|c:\\users\\me\\a\\b\\c"},
         "Windows base splits both separators");
  expect(cwd_keys("..", "D:\\") == std::vector<std::string>{"w|d:\\"},
         "Windows root stays");
  expect(cwd_keys("child", "\\\\Server\\Share\\Dir") ==
             std::vector<std::string>{"w|\\\\server\\share\\dir\\child"},
         "UNC base");
  for (const char *value : {"", "   ", "C:", "C:project", "\\rooted",
                            "\\\\server"})
    expect(cwd_rejected(value, std::string("/work/base")),
           "unreadable value is rejected");
  expect(cwd_rejected(std::string("/x\0y", 4), std::string("/work/base")),
         "NUL is rejected");
  expect(cwd_rejected("child", std::nullopt), "no working directory");
  expect(cwd_rejected("child", std::string("")), "empty working directory");
  expect(cwd_rejected("child", std::string("relative")),
         "relative working directory");
  expect(cwd_rejected("child", std::string("C:")), "drive-only working directory");
  auto any = cwd_filter("/work/base");
  for (const char *recorded : {"", "   ", "relative/dir", "C:", "\\rooted"})
    expect(!any.matches(recorded), "non-absolute recorded never matches");
  bool threw = false;
  try {
    walker::search::parseArgs({"needle", "--cwd", "C:"});
  } catch (const std::runtime_error &error) {
    threw = std::string(error.what()).rfind("--cwd:", 0) == 0;
  }
  expect(threw, "parseArgs reports an unreadable --cwd");
  bool relative_ok = false;
  try {
    auto parsed = walker::search::parseArgs({"needle", "--cwd", "."});
    relative_ok = parsed.cwd.has_value();
  } catch (const std::runtime_error &) {
  }
  expect(relative_ok, "parseArgs resolves a relative --cwd");
}

void test_cwd_directory_selection() {
  fs::path dir = make_temp_dir("cwd-selection");
  fs::path transcript = dir / "session.jsonl";
  write_file(transcript, "not json \"cwd\"\n"
                         "{\"type\":\"summary\"}\n"
                         "{\"cwd\":7}\n"
                         "{\"cwd\":\"/work/alpha\"}\n"
                         "{\"message\":{\"cwd\":\"/work/nested\"}}\n"
                         "{\"cwd\":\"/work/beta\"}");
  expect(walker::search::transcriptRecordsDirectory(transcript,
                                                    cwd_filter("/work/alpha")),
         "first recorded directory selects the file");
  expect(walker::search::transcriptRecordsDirectory(transcript,
                                                    cwd_filter("/work/beta")),
         "later recorded directory selects the file");
  expect(!walker::search::transcriptRecordsDirectory(
             transcript, cwd_filter("/work/nested")),
         "nested cwd is not a recorded directory");
  expect(!walker::search::transcriptRecordsDirectory(dir / "absent.jsonl",
                                                     cwd_filter("/work/alpha")),
         "unreadable transcript never matches");
  auto candidate = [&](const fs::path &path, const char *session,
                       walker::TranscriptFormat format) {
    walker::search::DiscoveredFile file;
    file.path = path;
    file.session_id = session;
    file.format = format;
    return file;
  };
  auto selected = [&](const char *wanted) {
    std::vector<walker::search::DiscoveredFile> files;
    files.push_back(
        candidate(transcript, "claude", walker::TranscriptFormat::ClaudeCode));
    files.push_back(
        candidate(transcript, "qwen", walker::TranscriptFormat::QwenCode));
    files.push_back(candidate(dir / "never-read.jsonl", "codex",
                              walker::TranscriptFormat::Codex));
    std::string joined;
    for (const auto &file : walker::search::selectByRecordedDirectory(
             std::move(files), cwd_filter(wanted)))
      joined += file.session_id + ",";
    return joined;
  };
  expect(selected("/work/beta") == "claude,qwen,codex,",
         "selection keeps matching files and Codex files");
  expect(selected("/work/nested") == "codex,",
         "selection drops non-matching Claude and Qwen files");
  fs::remove_all(dir);
}

void test_search_regex_anchors_and_multiline() {
  using Pairs = std::vector<std::pair<size_t, size_t>>;
  auto run_regex = [](std::string_view pattern, bool case_sensitive,
                      std::string_view text) {
    walker::search::Matcher m;
    m.is_regex = true;
    m.case_sensitive = case_sensitive;
    m.re = walker::search::compileRegex(pattern, case_sensitive);
    return m.find_all(text);
  };

  expect(run_regex("^answer", false, "answer\nsecond") == Pairs{{0, 6}},
         "subject-only ^ matches at start");
  expect(run_regex("^answer", false, "\nanswer").empty(),
         "subject-only ^ does not match after newline");
  expect(run_regex("answer$", false, "first\nanswer") == Pairs{{6, 12}},
         "subject-only $ matches at end");
  expect(run_regex("answer$", false, "answer\n").empty(),
         "subject-only $ does not match before trailing newline");
  expect(run_regex("^answer|needle", false, "answer\nanswer needle\nneedle") ==
             Pairs{{0, 6}, {14, 20}, {21, 27}},
         "branch-local ^ keeps repeated hits in second branch");
  expect(run_regex("answer|needle$", false, "needle\nanswer answer\nneedle") ==
             Pairs{{7, 13}, {14, 20}, {21, 27}},
         "branch-local $ keeps repeated hits in first branch");
  expect(run_regex("(?m)^answer", false, "Answer\nanswer") ==
             Pairs{{0, 6}, {7, 13}},
         "leading (?m) enables multiline ^ (case-insensitive)");
  expect(run_regex("(?m)^answer", true, "Answer\nanswer") == Pairs{{7, 13}},
         "leading (?m) honors --case-sensitive");
  expect(run_regex("(?m)answer$", false, "answer\nAnswer") ==
             Pairs{{0, 6}, {7, 13}},
         "leading (?m) enables multiline $");

  bool threw = false;
  try {
    (void)walker::search::compileRegex("foo(?m)bar", false);
  } catch (const std::regex_error &) {
    threw = true;
  }
  expect(threw, "mid-pattern (?m) throws std::regex_error");

  expect(run_regex("^answer", false, "one\r\nanswer").empty(),
         "subject-only ^ does not match after CRLF");
  expect(run_regex("answer$", false, "answer\r\nnext").empty(),
         "subject-only $ does not match before CRLF");
  expect(run_regex("(?m)^answer", false, "one\r\nanswer") == Pairs{{5, 11}},
         "multiline ^ matches after CRLF");
  expect(run_regex("(?m)answer\\r$", false, "answer\r\nnext") == Pairs{{0, 7}},
         "multiline $ matches before the LF of CRLF");
  expect(run_regex("(?m)[$^]+$", false, "a$^\nb") == Pairs{{1, 3}},
         "anchor characters inside a class stay literal");
  expect(run_regex("^$", false, "") == Pairs{{0, 0}},
         "empty subject matches ^$");
  expect(run_regex("(?m)^$", false, "") == Pairs{{0, 0}},
         "empty subject matches multiline ^$");
#ifdef _MSC_VER
  // MSVC also ends a line at '\r'; libstdc++ multiline mode does not.
  expect(run_regex("(?m)answer$", false, "answer\r\nnext") == Pairs{{0, 6}},
         "multiline $ matches before CR");
  expect(run_regex("(?m)^answer", false, "one\ranswer") == Pairs{{4, 10}},
         "multiline ^ matches after a lone CR");
#endif

  for (const char *invalid : {"(", "[a", "a\\", "(?m)(", "^*("}) {
    bool rejected = false;
    try {
      (void)walker::search::compileRegex(invalid, false);
    } catch (const std::regex_error &) {
      rejected = true;
    }
    expect(rejected, "invalid pattern throws std::regex_error");
  }
}

// The Visual Studio 2022 adapter, tested directly so every toolchain covers it.
void test_search_line_anchor_adapter() {
  using walker::search::LineAnchorIterator;
  using walker::search::rewriteLineAnchors;

  expect(rewriteLineAnchors("^a$", false) == "^a(?![\\s\\S])",
         "subject-only $ becomes an end-of-subject lookahead");
  expect(rewriteLineAnchors("^a$", true) == "(?=^)a(?![^\\r\\n])",
         "multiline anchors are rewritten");
  expect(rewriteLineAnchors("\\^\\$[^$\\]^]", true) == "\\^\\$[^$\\]^]",
         "escapes and classes are copied unchanged");
  expect(rewriteLineAnchors("[[:alpha:]$][[.$.]^][[=a=]$]", true) ==
             "[[:alpha:]$][[.$.]^][[=a=]$]",
         "nested class syntax does not close the class");
  expect(rewriteLineAnchors("[[:a", true) == "[[:a",
         "unterminated class is left malformed");
  expect(rewriteLineAnchors("a\\", false) == "a\\",
         "trailing escape is left malformed");

  const std::string_view text = "\r\nx";
  auto steppedBack = [&](size_t offset, bool multiline) {
    LineAnchorIterator iterator(text.data() + offset, multiline);
    iterator--;
    return *iterator;
  };
  expect(steppedBack(1, true) == '\n', "multiline look behind reads CR as LF");
  expect(steppedBack(2, true) == '\n', "multiline look behind keeps LF");
  expect(steppedBack(1, false) == '\r', "subject-only look behind keeps CR");
  expect(steppedBack(2, false) == '\x01', "subject-only look behind hides LF");
  expect(steppedBack(3, false) == 'x', "look behind keeps other characters");

  LineAnchorIterator iterator(text.data() + 1, false);
  expect(*iterator == '\n', "forward read keeps LF");
  auto previous = iterator++;
  expect(previous.base() == text.data() + 1 && *iterator == 'x',
         "post-increment advances and returns the old position");
  --iterator;
  ++iterator;
  --iterator;
  expect(*iterator == '\x01' && iterator == previous,
         "position compares equal however it was reached");
}

void test_literal_prefilter_escaped_spellings() {
  struct Case {
    const char *pattern;
    bool case_sensitive;
    const char *raw;
    bool passes;
  };
  const Case cases[] = {
      {"src/main", false, R"(src\/main)", true},
      {"srcmain", false, R"(src\/main)", false},
      {"a<b", false, R"(a\u003cb)", true},
      {"a<b", true, R"(a\u003Cb)", true},
      {"zebra", false, R"(\u005Aebra)", true},
      {"zebra", true, R"(\u005Aebra)", false},
      {"quokka", false, R"(\u003c \u00e9 \uzzzz \u003z \u12)", false},
      {"kelvin", false, R"(\u212Aelvin)", true},
      {"sun", false, R"(\u017Fun)", true},
      {"kelvin", true, R"(\u212aelvin)", false},
      {"quad", false, R"(\u212a \u017f)", false},
  };
  for (const Case &entry : cases) {
    auto prefilter = walker::search::LiteralPrefilter::build(
        entry.pattern, false, entry.case_sensitive);
    expect(prefilter.mightContain(entry.raw) == entry.passes, entry.raw);
  }
  using walker::search::LiteralPrefilter;
  expect(!LiteralPrefilter::build("[7,8]", false, false, true).eligible,
         "punctuation under tool blocks: no prefilter");
  expect(LiteralPrefilter::build("[7,8]", false, false).eligible,
         "punctuation without tool blocks: prefiltered");
  expect(LiteralPrefilter::build("seven", false, false, true).eligible,
         "plain word under tool blocks: prefiltered");
}

void run_core_tests() {
  RUN_TEST(test_literal_prefilter_escaped_spellings);
  RUN_TEST(test_effective_workers);
  RUN_TEST(test_lenient_count);
  RUN_TEST(test_price_rows);
  RUN_TEST(test_price_row_branches);
  RUN_TEST(test_opus4_matcher);
  RUN_TEST(test_gemini_pro_matcher);
  RUN_TEST(test_prompt_tokens_and_saturation);
  RUN_TEST(test_parse_usage);
  RUN_TEST(test_model_selection);
  RUN_TEST(test_read_turn_planner_response);
  RUN_TEST(test_read_turn_claude_message);
  RUN_TEST(test_discover_antigravity_brain);
  RUN_TEST(test_antigravity_marker_names);
  RUN_TEST(test_antigravity_probe_skips_marker_free_slugs);
  RUN_TEST(test_pool_for_model);
  RUN_TEST(test_search_hit_order);
  RUN_TEST(test_pace_hourly_parse_args);
  RUN_TEST(test_pace_hourly_buckets_and_output);
  RUN_TEST(test_pace_hourly_walk);
  RUN_TEST(test_read_turn_rejects_incomplete_lines);
  RUN_TEST(test_incomplete_line_does_not_claim_its_id);
  RUN_TEST(test_decimal_number_grammar);
  RUN_TEST(test_pace_hourly_underflow_and_overflow);
  RUN_TEST(test_group_walk_order);
  RUN_TEST(test_parse_iso8601_separators);
  RUN_TEST(test_read_environment_variable);
  RUN_TEST(test_nudge_to_whitespace_bounds);
  RUN_TEST(test_codex_scan_messages);
  RUN_TEST(test_codex_discovery);
  RUN_TEST(test_cwd_windows_and_posix_matching);
  RUN_TEST(test_cwd_git_bash_and_unc);
  RUN_TEST(test_cwd_case_folding);
  RUN_TEST(test_cwd_relative_and_errors);
  RUN_TEST(test_cwd_directory_selection);
  RUN_TEST(test_search_regex_anchors_and_multiline);
  RUN_TEST(test_search_line_anchor_adapter);
  RUN_TEST(test_archive_name_classification);
  RUN_TEST(test_archive_root_expansion_is_sorted);
  RUN_TEST(test_load_transcript_inflates_and_rejects);
  RUN_TEST(test_beacons_tail_edges);
  RUN_TEST(test_beacons_fast_path_and_fallbacks);
  RUN_TEST(test_beacons_fast_path_decoy_counts);
}

void run_os_specific_tests() {
#ifndef _WIN32
  RUN_TEST(test_beacons_probe_error_falls_back);
  RUN_TEST(test_entry_mtime_before_dangling_symlink);
  RUN_TEST(test_discover_groups_unreadable_dirs);
  RUN_TEST(test_unreadable_transcripts);
#endif
}

} // namespace

int main(int argc, char **argv) {
  const std::string_view selection = argc > 1 ? argv[1] : "";
  if (argc > 2 ||
      (argc == 2 && selection != "--core" && selection != "--os-specific")) {
    std::fprintf(stderr, "usage: walker_unit_tests [--core | --os-specific]\n");
    return 1;
  }
  if (selection != "--os-specific") {
    run_core_tests();
  }
  if (selection != "--core") {
    run_os_specific_tests();
  }
  std::fprintf(stderr, "cpp unit tests: %d passed, %d skipped, %d failed\n",
               tests_passed, tests_skipped, tests_failed);
  if (failures != 0) {
    std::fprintf(stderr, "%d test(s) FAILED\n", failures);
    return 1;
  }
  return 0;
}
