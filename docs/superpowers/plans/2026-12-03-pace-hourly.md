# Native Hourly Pace Walk Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Move the statusline's hourly pace walk into agent-walker as a `pace-hourly` subcommand in C++, Rust, Go and Zig, on one shared price model, and delete the Python fleet walk.

**Architecture:** The contract lands first (SPEC.md, one Python price model in `shared/`, fixtures, a conformance check), so every language is built against failing fixtures. C++ is the reference implementation; Rust, Go and Zig are ported in parallel lanes afterwards. `pace-hourly` is the existing `cost` walk with a third aggregation (hourly buckets), plus Antigravity discovery and line parsing in the shared walk. The statusline then replaces its walk with one subprocess call.

**Tech Stack:** C++20 with simdjson (on-demand), Rust with serde_json and rayon, Go with sonic, Zig 0.17 with `std.json.Scanner`; Python 3 stdlib for `shared/` generators and conformance; agent-statusline (Python 3.9 floor); inference_manager (uv workspace, pytest).

**Spec:** `docs/superpowers/specs/2026-12-03-pace-hourly-design.md`

## Global Constraints

- Branching: `feat/pace-hourly` (worktree `~/agent-walker-worktrees/pace-hourly`) is the integration branch. Phases 1 and 2 commit on it directly. Each Phase 3 lane works in its own sibling worktree branched from the integration branch after Phase 2, and is merged back. One PR to Gitea `main` at the end of Phase 4. Conformance is expected to be red for unported languages on the integration branch until Phase 3 lands.
- Fixture tolerance: each `hourly` bucket within 0.01; cost within 0.01 (existing rule).
- `buckets = max(1, floor((now - win_start) / 3600) + 1)`.
- Price table, cost formula, Antigravity line shape and pool lists: copy the values from the spec verbatim. Where spec text and `agent-statusline/statusline_lib/cost.py` at `a8f8caa` disagree, the code wins and the spec is fixed.
- `cost` and `events` keep id-first dedup order. `pace-hourly` marks an id only after the line fully validates.
- Model carry-forward applies to `pace-hourly` only, among accepted turns of one file.
- No raw `subprocess` in Python (`shared/process_safe.py` wrappers); no hard-coded machine paths; full-word identifiers; no em-dashes anywhere; no regex mini-parsers for detectors.
- Coverage baselines hold: `rust=99.64, cpp=100.00, go=99.62, zig=100.00` (`shared/coverage.py`), statusline `statusline_lib` 100% lines.
- Do not create `TEST-REPORT.md` or commit logs, build output or measurement dumps.
- Commit style: `<type>: <imperative summary>`, body says why. End each commit message with `Co-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>`.
- Version strings after this work: `cpp/0.5.0`, `rust/0.2.0`, `go/0.2.0`, `zig/0.2.0`.

## Review Focus

Inputs the spec implies but does not list as fixtures. Each has a test in the task named.

1. `--now` earlier than `--win-start` (clock skew, a window that has not started): one bucket, all zeros, exit 0. Task 4 scenario `now_before_window`.
2. A very long window (`win_start` ten years before `now`, 87,601 buckets): correct length, no crash, no per-group allocation of the full array that exhausts memory. Task 4 scenario `long_window`.
3. Fractional `--win-start` and `--now` (the statusline passes floats): accepted; bucket edges computed from the fractional start. Task 4 scenario `fractional_start`.
4. Antigravity `step_index` of `0` and a non-number `step_index`: `0` yields id `agy-step:0` and dedups; a string is treated as absent (no id, never deduped). Task 4 scenario `antigravity_step_edges`.
5. Mixed-case model ids under `--pool` (`Gemini-3-Pro`, `Claude-Opus-5-5`): pool mapping is case-insensitive. Task 4 scenario `pool_mixed_case`.

---

## Phase 1: Contract (agent-walker, integration branch)

### Task 1: SPEC.md

**Files:**
- Modify: `SPEC.md` (sections "Help & usage", "Discovery", "Line-level", "Pricing", "Lenient per-field parsing", "Subcommands", "Conformance fixtures")

- [ ] **Step 1:** Replace the "Pricing" section with the spec's "Price model" section (17-row table, the two regexes, prompt-token rule, cost formula). Remove every mention of the Sonnet 5 date switch. State that `cost`, `events` and `pace-hourly` price and the beacon modes do not.
- [ ] **Step 2:** Add `usage.cache_creation` (object; `ephemeral_5m_input_tokens`, `ephemeral_1h_input_tokens`) to the token field list and to "Lenient per-field parsing" (non-object is an absent subtree).
- [ ] **Step 3:** Add the Antigravity layout to "Discovery" and the `PLANNER_RESPONSE` shape to "Line-level", as in the spec, noting it applies to `cost`, `events` and `pace-hourly` and not to `search`.
- [ ] **Step 4:** Add a `### pace-hourly` subsection under "Subcommands" with the invocation, output object, bucket rule, id-marking order, model carry-forward and `--pool` rules from the spec; add `pace-hourly` to the help subcommand list.
- [ ] **Step 5:** Add `shared/corpus/pace_hourly/<scenario>/` to "Conformance fixtures".
- [ ] **Step 6:** Commit `docs(spec): pace-hourly subcommand, shared price model, Antigravity turns`.

### Task 2: One Python price model for the generators

**Files:**
- Create: `shared/pricing_model.py`
- Create: `ci/test_pricing_model.py` (CI already runs `python -m unittest discover -s ci`)

**Interfaces:**
- Produces: `price_row(model_id: str, usage: dict | None = None) -> tuple[float, float, float]`, `prompt_tokens(usage: dict) -> int`, `cost_for(usage: dict, model_id: str) -> float`, `normalize_antigravity(entry: dict) -> dict` (returns `{"timestamp", "message": {"role", "id", "model", "usage"}}`), `pool_for_model(model_id: str) -> str` (`"3p"`, `"gemini"` or `""`). Token coercion uses the lenient rule already in `generate_corpus.py::cost_for` (`as_int`).

- [ ] **Step 1: Write the failing tests** in `ci/test_pricing_model.py`, one `assertAlmostEqual(..., places=9)` per line:

| model | usage | expected cost |
|---|---|---|
| `claude-fable-5-2` | input 1000, cache_read 1,000,000, output 1000 | 0.248 |
| `claude-mythos-5.1` | cache_read 1,000,000 | 0.25 |
| `claude-fable-5` | cache_read 1,000,000 | 1.0 |
| `claude-opus-5-5` | input 1,000,000 | 4.0 |
| `claude-opus-5-5` | cache_read 1,000,000 | 0.2 |
| `claude-opus-4-20250514` | input 1,000,000 | 15.0 |
| `claude-opus-4-1` | input 1,000,000 | 15.0 |
| `claude-opus-4-1-v1:0` | input 1,000,000 | 15.0 |
| `claude-opus-4[1m]` | input 1,000,000 | 15.0 |
| `claude-opus-4-5` | input 1,000,000 | 5.0 |
| `claude-opus-4-8` | input 1,000,000 | 5.0 |
| `claude-sonnet-5` | input 1,000,000 | 2.0 |
| `claude-sonnet-5-5` | cache_read 1,000,000 | 0.1 |
| `claude-sonnet-4-5` | input 1,000,000 | 3.0 |
| `claude-haiku-5-5` | input 100,000 | 0.01 |
| `claude-haiku-5-5` | input 100,001 | 0.0500005 |
| `claude-haiku-5-5` | input 1, cache_read 100,000 | 0.0050005 |
| `claude-3-5-haiku-20241022` | input 1,000,000 | 0.8 |
| `claude-haiku-4-5` | input 1,000,000 | 1.0 |
| `carbon-1` | input 1,000,000 | 8.0 |
| `gemini-3.5-pro` | input 1,000,000 | 3.0 |
| `gemini 3 pro` | input 1,000,000 | 3.0 |
| `gemini-pro` | input 1,000,000 | 3.0 |
| `neon` | input 1,000,000 | 3.0 |
| `argon-2` | input 1,000,000 | 2.0 |
| `gemini-3-flash` | input 1,000,000 | 0.5 |
| `mystery-model` | input 1,000,000 | 3.0 |
| `claude-sonnet-4-6` | cache_creation {ephemeral_1h: 1,000,000} | 6.0 |
| `claude-sonnet-4-6` | cache_creation {ephemeral_5m: 1,000,000} | 3.75 |
| `claude-sonnet-4-6` | cache_creation_input_tokens 1,000,000 | 3.75 |
| `claude-sonnet-4-6` | cache_creation_input_tokens 1,000,000 and cache_creation {ephemeral_1h: 400,000} | 2.4 |
| `claude-sonnet-4-6` | server_tool_use {web_search_requests: 3} | 0.03 |

  Plus: `pool_for_model("Claude-Opus-5-5") == "3p"`, `pool_for_model("Gemini-3-Pro") == "gemini"`, `pool_for_model("gpt-9") == ""`; `normalize_antigravity({"type": "PLANNER_RESPONSE", "step_index": 0, "created_at": "2026-06-01T00:00:00Z", "model": "carbon", "input_tokens": 5, "cache_read_tokens": 6, "cache_creation_tokens": 7, "output_tokens": 8})` returns id `"agy-step:0"` and usage `{input_tokens: 5, cache_read_input_tokens: 6, cache_creation_input_tokens: 7, output_tokens: 8}`; without `step_index` the id is `None`.
- [ ] **Step 2:** Run `python -m unittest discover -s ci -p "test_pricing_model.py"`; expect import failure.
- [ ] **Step 3:** Implement `shared/pricing_model.py`. Python `re` is fine here (the two regexes are fixed spellings copied from the spec).
- [ ] **Step 4:** Run the tests; expect pass.
- [ ] **Step 5: One-time parity check against the statusline.** With `~/schoen-lab/satellites/agent-statusline` on `sys.path`, run every row above through `statusline_lib.cost._cost_for_turn` and confirm equality to 1e-9. Put the command and the row count in the commit body; do not commit the script.
- [ ] **Step 6:** Commit `feat(shared): single Python price model for fixture generators`.

### Task 3: Move existing generators to the price model; price fixtures for cost and events

**Files:**
- Modify: `shared/generate_corpus.py` (delete local `rates_for`/`cost_for`/Sonnet 5 constants, import from `pricing_model`), `shared/generate_events_corpus.py` (delete local `RATES`/`_rates_for`/`cost`)
- Modify: `shared/corpus/expected.json`, `shared/corpus/events/**/expected*.json` (regenerated)
- Delete: `shared/corpus/16-sonnet5-standard/`; rename `15-sonnet5-intro` to `15-sonnet5`
- Create (via generator): `shared/corpus/18-price-rows/`, `19-cache-write-ttl/`, `20-haiku55-tiers/`, `21-antigravity/`; `shared/corpus/events/15-price-rows/`

- [ ] **Step 1:** Switch both generators to `pricing_model`, regenerate, and run `git diff --stat shared/corpus`. Expected: only fixture 15 and 16 values (and any events fixture using `claude-sonnet-5`) differ. A wider diff is a bug in `pricing_model`; stop and fix.
- [ ] **Step 2:** Add generator functions:
  - `fixture_18_price_rows`: one session, one turn per row of Task 2's table that uses `input` or `cache_read` only (distinct `message.id` each).
  - `fixture_19_cache_write_ttl`: the four cache-write rows of Task 2's table.
  - `fixture_20_haiku55_tiers`: the three Haiku 5.5 rows.
  - `fixture_21_antigravity`: a root holding one normal session (one `claude-sonnet-4-6` turn) and `brain-a/.system_generated/logs/transcript.jsonl` with three `PLANNER_RESPONSE` lines (`carbon`, steps 1 and 2, then step 2 repeated) and one `USER_INPUT` line. Expected cost counts the normal turn and two Antigravity turns.
  - events `15-price-rows`: the same turns as cost fixture 18.
- [ ] **Step 3:** Remove the conformance cases that only tested the Sonnet 5 date switch (`16-sonnet5-standard` in the per-fixture list in `shared/conformance.py`); wire the four new cost fixtures and the new events fixture into the existing per-fixture loops.
- [ ] **Step 4:** Run `python shared/conformance.py cpp` with the currently built binary. Expected: the new price fixtures and fixture 15 FAIL, everything else PASS. Record the fail list in the commit body.
- [ ] **Step 5:** Commit `test(conformance): price-model fixtures for cost and events`.

### Task 4: pace-hourly fixtures and conformance check

**Files:**
- Create: `shared/generate_pace_corpus.py`, `shared/corpus/pace_hourly/<scenario>/` (root tree plus `expected.json`)
- Modify: `shared/conformance.py` (new `check_pace_hourly`, called from `main()` for every language; CLI matrix and help checks gain `pace-hourly`)

**Interfaces:**
- Consumes: `pricing_model.cost_for`, `normalize_antigravity`, `pool_for_model`.
- Produces: each scenario's `expected.json` is `{"args": [...], "exit": 0, "hourly": [...], "buckets": N}` or `{"args": [...], "exit": 2}`. `args` are the flags after `pace-hourly`, with the token `{root}` (and `{root2}` for multi-root) replaced by the scenario path at run time. `check_pace_hourly(lang: str, binary: Path) -> bool` runs each scenario with `--no-config`, compares exit code, `buckets`, `len(hourly)`, and each bucket within 0.01, and ignores `elapsed_ms`, `files_walked`, `groups`.
- The generator computes `hourly` with its own reference walk that follows the spec's rules (id marked after validation, carry-forward among accepted turns, pool filter). All scenarios use `--now 1780000000` unless stated, and pin file mtimes with `os.utime` where the prune matters.

- [ ] **Step 1:** Write the generator with these scenarios (window is `win_start = now - 3 * 3600` unless stated, so 4 buckets):

| scenario | content | what it pins |
|---|---|---|
| `bucket_edges` | turns at `win_start - 1`, `win_start`, `win_start + 3599.999`, `win_start + 3600`, `now`, `now + 1` | first and last edges; before-window and after-now dropped |
| `single_bucket` | `win_start = now - 10`, one turn | `buckets == 1` |
| `now_before_window` | `--now` 100 s before `--win-start`, one turn | one zero bucket |
| `long_window` | `win_start = now - 315,360,000`, two turns an hour apart at the end | 87,601 buckets, last two non-zero |
| `fractional_start` | `--win-start 1779989200.5`, turns at `win_start + 3599.9` and `win_start + 3600.1` | buckets 0 and 1 |
| `subagent_dedup` | parent and `subagents/agent-x.jsonl` sharing one `message.id` | counted once |
| `id_not_poisoned` | same id three times: no timestamp, before window, then valid | the valid copy counts |
| `model_carry` | turn with model `claude-opus-5-5`, a pre-window turn with model `claude-haiku-4-5`, then an in-window turn with no model | third turn priced as Opus 5.5 |
| `antigravity` | fixture 21's tree | Antigravity group counted |
| `antigravity_step_edges` | `step_index` 0 twice, `step_index` `"7"` twice | 0 dedups to one, the string pair counts twice |
| `pool_none`, `pool_gemini`, `pool_3p` | one tree: Claude turn, Antigravity `carbon` turn, Antigravity `claude-opus-5-5` turn, Antigravity `gpt-9` turn, each in its own bucket | which buckets are non-zero per pool |
| `pool_mixed_case` | Antigravity turns with `Gemini-3-Pro` and `Claude-Opus-5-5`, run with `--pool gemini` | case-insensitive mapping |
| `pool_unknown` | `--pool banana` | exit 2 |
| `missing_win_start` | no `--win-start` | exit 2 |
| `multi_root` | `--projects-root {root} --extra-projects-root {root2}`, one session in each | both counted |
| `mtime_prune` | an in-window turn inside a file whose mtime is before `win_start` | file skipped, zeros |
| `empty_root` | empty directory | zeros at the right length |

- [ ] **Step 2:** Add `check_pace_hourly` and call it for every language in `main()`; add `pace-hourly` to the subcommand lists used by `check_help` and `check_cli_argument_matrix`.
- [ ] **Step 3:** Run `python shared/conformance.py cpp`; expect every `pace-hourly/*` case to FAIL with exit 2 (unknown subcommand).
- [ ] **Step 4:** Commit `test(conformance): pace-hourly fixtures and check`.

## Phase 2: C++ reference implementation (integration branch)

Build: `cmake -S cpp -B cpp/build -DCMAKE_BUILD_TYPE=Release && cmake --build cpp/build --config Release -j`. Verify with `python shared/conformance.py cpp` and `python shared/coverage.py cpp --baseline cpp=100.00` (Linux only; run on llamabox or leave to CI and say which).

### Task 5: Price model in C++

**Files:**
- Modify: `cpp/pricing.hpp`, `cpp/cost_walk.hpp`, `cpp/events.cpp`, `cpp/tests/unit_tests.cpp`

**Interfaces:**
- Produces, in `namespace walker`:
  - `struct PriceRow { double input_rate; double output_rate; double cache_read_multiplier; };`
  - `struct Usage { uint64_t input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cache_write_5m_tokens, cache_write_1h_tokens, web_search_requests; };` (all default 0)
  - `PriceRow price_row(std::string_view model, uint64_t prompt_tokens);`
  - `uint64_t prompt_tokens(const Usage &usage);`
  - `double cost_for(const Usage &usage, std::string_view model);`
  - `Usage parse_usage(simdjson::ondemand::object usage_object);` (lenient per field; reads nested `cache_creation` and `server_tool_use`)
- `rates_for`, `SONNET5_STANDARD_FROM` and every `date_prefix` parameter are removed.

- [ ] **Step 1:** Add `test_price_rows()` to `cpp/tests/unit_tests.cpp` asserting every row of Task 2's table through `cost_for` (within 1e-9), and `test_opus4_matcher()` for the five accepted and three rejected ids in the spec.
- [ ] **Step 2:** Build with `-DWALKER_BUILD_TESTS=ON`; expect compile failure.
- [ ] **Step 3:** Implement. The Opus 4 and `gemini ... pro` matchers are hand-written scanners over the lowercased id (no `std::regex`); match is a search anywhere in the id, as `re.search` is.
- [ ] **Step 4:** Route `cost_walk.hpp` and `events.cpp` through `parse_usage` and `cost_for`.
- [ ] **Step 5:** Build, run the unit test binary, run `python shared/conformance.py cpp`. Expected: cost fixtures 15, 18, 19, 20 and events 15 PASS; fixture 21 and `pace-hourly/*` still FAIL.
- [ ] **Step 6:** Commit `feat(cpp): shared price model with versioned rows and cache-write TTL`.

### Task 6: Antigravity turns in the C++ shared walk

**Files:**
- Modify: `cpp/discovery.hpp` (brain layout), `cpp/cost_walk.hpp`, `cpp/events.cpp` (line shape), `cpp/tests/unit_tests.cpp`

**Interfaces:**
- Produces: `struct TurnFields { std::string_view message_id; std::string_view timestamp; std::string_view model; Usage usage; bool is_assistant; bool is_antigravity; };` and `bool read_turn(simdjson::ondemand::document &line, TurnFields &out);` in a new `cpp/turn.hpp`, used by cost, events and (Task 7) pace-hourly. For a `PLANNER_RESPONSE` line `message_id` is `agy-step:<step_index>` when `step_index` is a JSON number, empty otherwise; storage for the synthesized id lives in a caller-provided `std::string`.
- Discovery: a directory directly under a root that contains `.system_generated/logs/transcript.jsonl` yields that file under group key `("antigravity", <directory name>)`, subject to the same mtime prune. Events report `slug` `"antigravity"` and `session_id` the directory name.

- [ ] **Step 1:** Unit tests: `test_read_turn_planner_response()` (fields map as in the spec; `step_index` 0, absent, and string) and `test_discover_antigravity_brain()` (temp tree; group key and path).
- [ ] **Step 2:** Build; expect failure. Implement; build; unit tests pass.
- [ ] **Step 3:** `python shared/conformance.py cpp`: fixture 21 PASSES; all previously passing cases still pass (in particular `check_discovery_oddities`).
- [ ] **Step 4:** Commit `feat(cpp): count Antigravity planner turns in the shared walk`.

### Task 7: `pace-hourly` in C++

**Files:**
- Create: `cpp/pace_hourly.hpp`, `cpp/pace_hourly.cpp`
- Modify: `cpp/main.cpp` (dispatch, help text, known-subcommand lists), `cpp/CMakeLists.txt`, `cpp/common.hpp` (`VERSION = "cpp/0.5.0"`), `cpp/tests/unit_tests.cpp`

**Interfaces:**
- Produces: `namespace walker::pace_hourly { int run(const std::vector<std::string> &argv); }`; `enum class Pool { None, Gemini, ThirdParty };` and `Pool pool_for_model(std::string_view model);` in `cpp/turn.hpp`.
- Per-group result is sparse (`std::vector<std::pair<size_t, double>>` or a small map), merged into one `std::vector<double>` of length `buckets` after the parallel walk, so `long_window` does not allocate 87,601 doubles per group.
- Output is one line built with `json_writer.hpp`, keys in the order `hourly, win_start, buckets, files_walked, groups, elapsed_ms`.

- [ ] **Step 1:** Unit test `test_pool_for_model()` with the three cases from Task 2.
- [ ] **Step 2:** Implement `run`: parse flags (`--win-start` required, `--now`, `--pool`, root flags through the existing resolver), discover with prune `mtime < win_start`, walk groups on the existing worker pool, apply the id-after-validation order and model carry-forward, emit. Exit 2 with a usage line on a missing `--win-start` or an unknown `--pool`.
- [ ] **Step 3:** Build; `python shared/conformance.py cpp`. Expected: every case PASSES, including help and CLI matrix.
- [ ] **Step 4:** Smoke on real data: `cpp/build/Release/walker.exe pace-hourly --win-start $(( $(date +%s) - 432000 ))` prints one JSON line with 121 buckets in under 2 s. Note the time in the commit body.
- [ ] **Step 5:** Commit `feat(cpp): pace-hourly subcommand`.

## Phase 3: Ports (three parallel lanes, each in its own worktree from the integration branch)

Each lane does the same three things as Tasks 5, 6 and 7 in its language, with the C++ code and the fixtures as the reference, and commits them as three commits. A lane touches only its language directory. Done means: `python shared/conformance.py <lang>` passes every case, the language's native tests pass, and the coverage baseline holds.

### Task 8: Rust

**Files:** Modify `rust/src/transcript.rs` (price model, usage, `read_turn`, discovery), `rust/src/main.rs`, `rust/src/events.rs`, `rust/Cargo.toml` (version `0.2.0`); create `rust/src/pace_hourly.rs`.

**Interfaces:** `pub struct PriceRow`, `pub struct Usage`, `pub fn price_row(model: &str, prompt_tokens: u64) -> PriceRow`, `pub fn cost_for(usage: &Usage, model: &str) -> f64`, `pub fn pool_for_model(model: &str) -> Pool`, `pub fn run(args: &[String]) -> i32` in `pace_hourly`. The `regex` crate is already a dependency and may be used for the two regexes.

- [ ] Price model with a table-driven `#[test]` over Task 2's rows; `cargo test`; conformance cost and events price fixtures pass; commit.
- [ ] Antigravity discovery and line shape with tests; fixture 21 passes; commit.
- [ ] `pace-hourly` on the rayon pool with sparse per-group buckets; all conformance passes; `cargo build --release`; commit.

### Task 9: Go

**Files:** Modify `go/main.go` (price model, usage struct, discovery), `go/events.go`, `go/workers.go` if needed; create `go/pace_hourly.go`, `go/pace_hourly_test.go`, `go/pricing.go`, `go/pricing_test.go` (move the price code out of `main.go`). Version `go/0.2.0`.

**Interfaces:** `type PriceRow struct`, `type Usage struct`, `func priceRow(model string, promptTokens uint64) PriceRow`, `func costFor(usage Usage, model string) float64`, `func poolForModel(model string) string`, `func runPaceHourly(args []string) int`. Stdlib `regexp` for the two regexes.

- [ ] Price model with a table test over Task 2's rows; `go test ./...`; price fixtures pass; commit.
- [ ] Antigravity discovery and line shape with tests; fixture 21 passes; commit.
- [ ] `pace-hourly`; note the existing 4 MiB scanner line cap applies here too and leave it (out of scope); all conformance passes; commit.

### Task 10: Zig

**Files:** Modify `zig/src/main.zig` (price model, usage, discovery), `zig/src/events.zig`; create `zig/src/pricing.zig`, `zig/src/pace_hourly.zig`. Version `zig/0.2.0`. Zig 0.17.0; check the standard library docs for anything that changed since 0.16 before assuming an API.

**Interfaces:** `pub const PriceRow`, `pub const Usage`, `pub fn priceRow(model: []const u8, prompt_tokens: u64) PriceRow`, `pub fn costFor(usage: Usage, model: []const u8) f64`, `pub fn poolForModel(model: []const u8) Pool`, `pub fn run(...)` following `events.zig`'s entry shape. Hand-written matchers for the two regexes, as in C++.

- [ ] Price model with `test` blocks over Task 2's rows; `zig build test`; price fixtures pass; commit.
- [ ] Antigravity discovery and line shape on all three platform walkers (Linux `getdents64`, Windows `FindFirstFileW`, macOS libc); fixture 21 passes; commit.
- [ ] `pace-hourly`; all conformance passes; commit.

## Phase 4: Sign-off and docs (integration branch)

### Task 11: Four-language conformance, docs, PR

**Files:** Modify `README.md`, `AGENTS.md`, `shared/bench.py` (delete `time_python_cost`, the `--no-python` flag and the Python row; it imports a walk this project deletes from a path that no longer exists), `install.sh`, `install.bat` (smoke test stays on cost mode; add a `pace-hourly --win-start 0 --now 10` check that expects exit 0).

- [ ] Merge the three lanes into the integration branch; resolve nothing by hand in `shared/` (lanes do not touch it).
- [ ] Build all four on chonkers; `python shared/conformance.py rust cpp go zig`; expect zero failures and equal case counts per language.
- [ ] Run the docs-update check across README, AGENTS.md, SPEC.md and inline comments; fix drift (pricing text, subcommand lists, the bench description).
- [ ] `ruff check .` and `bash tools/aislop-ci.sh` equivalents for this repo (see `LINTER-SETUP.md`); fix findings.
- [ ] Push `feat/pace-hourly` to Gitea as the `claude-code` bot and open the PR. Body starts with `## Problem`, lists the launches the tests need, the conformance counts per language and the reproduction command, and names issue 49 in its closing line.
- [ ] After CI is green on Linux and Windows and review is addressed, merge.

## Phase 5: Spend page key (schoen-lab `inference_manager`, own worktree, parallel with Phases 1 to 4)

### Task 12: Walker samples are identified without their amount

**Files:**
- Modify: `packages/inference_manager/src/inference_manager/dashboard/spend_sources/sample_cache.py` (the sample key function around line 165)
- Test: the existing test module for `sample_cache.py` under `packages/inference_manager/tests/`

- [ ] **Step 1: Failing test** `test_walker_event_recollected_at_new_price_replaces_old`: build two walker samples identical in source, `ts`, `model`, `meta.session_id`, `meta.slug` with `usd` 2.0 then 1.0; put both through the cache; assert one sample remains and its `usd` is 1.0. Add `test_walker_events_differing_in_timestamp_stay_distinct`.
- [ ] **Step 2:** Run it; expect two samples (fail).
- [ ] **Step 3:** In the key function, give samples from the walker source the key `(canonical_source, round(ts, 3), model, session_id, slug, *dimensions)` with no amount. Do not change the key of any other source. If on-disk dedup or load paths compare keys of already-stored samples, make sure an old-key sample and its new-key replacement collapse on load.
- [ ] **Step 4:** Run the package's suite: `COVERAGE_CORE=sysmon uv run pytest packages/inference_manager -q`; then `ruff check .` and `bash tools/aislop-ci.sh` from the workspace root.
- [ ] **Step 5:** Commit `fix: key walker spend samples without their amount`, open the PR (`## Problem` first), merge when green, and deploy to the spend page's host per `docs/deployables.md`.

## Phase 6: Statusline switch and rollout

### Task 13: agent-statusline calls `pace-hourly` (own worktree `~/agent-statusline-worktrees/pace-hourly`)

**Files:**
- Modify: `statusline_lib/pace.py`, `statusline_lib/__init__.py`, `installer.py` (`_report_walker` text), `README.md`, `AGENTS.md`
- Delete: `statusline_lib/pace_walk.py`
- Modify (rewrite against a faked `_walker_subcommand`): `scripts/verify_agy_quota.py`, `scripts/verify_multi_root_fallback.py`, `scripts/verify_pace_refresh.py`, `scripts/verify_statusline_agy_dispatch.py`, `scripts/backtest_pace.py`; `scripts/verify_model_pricing.py` pins `cost._cost_for_turn` directly

**Interfaces:**
- `pace._walk_pace_hourly(win_start_unix, pool=None) -> list[float] | None`: `[]` when `_walker_root_list()` is empty (no subprocess); otherwise `_walker_subcommand("pace-hourly", "--win-start", repr(float(win_start_unix)), "--now", repr(_now_unix()), "--projects-root", roots[0], *extra_flags, "--no-config", *pool_flags)` where `extra_flags` is `--extra-projects-root <root>` per remaining root and `pool_flags` is `("--pool", pool)` when pool is `"gemini"` or `"3p"`. Returns `data["hourly"]` when it is a list of numbers, else `None`.
- `pace.refresh_pace_hourly_cache(cache_key)`: when the walk returns `None`, writes nothing and returns the existing entry's `hourly` (or `[]`).

- [ ] **Step 1: Failing tests** in `scripts/verify_pace_refresh.py`: (a) faked subcommand returns `{"hourly": [1.0, 2.0]}` and the argv it received equals the list above for two roots and pool `"gemini"`; (b) faked subcommand returns `None` after a good entry exists: cache file is byte-identical afterwards and the function returns the old series; (c) no roots: the fake is never called and the result is `[]`; (d) `{"hourly": "x"}` is treated as failure.
- [ ] **Step 2:** Run; expect failures. Implement; delete `pace_walk.py` and its re-exports; rewrite the other scripts.
- [ ] **Step 3:** Coverage: the three commands in `AGENTS.md` "Coverage gate"; expect 100%. `python scripts/verify_render_budget.py` passes (timeout stays at 2 s).
- [ ] **Step 4:** `ruff format --check .`, `ruff check .`, `aislop ci .`.
- [ ] **Step 5:** Commit `feat: pace needle reads agent-walker pace-hourly; drop the Python fleet walk`. Do not open the PR until Task 14's gate has passed.

### Task 14: Acceptance gate and rollout (orchestrator)

- [ ] Install the merged agent-walker on chonkers (`.\install.bat`), llamabox and the steamdeck (`./install.sh` over ssh); on each, `agent-walker --version` prints `cpp/0.5.0` and `agent-walker pace-hourly --win-start <week start>` answers.
- [ ] Gate, on chonkers and llamabox, from the agent-statusline primary checkout (still has the Python walk): for the current weekly window and pools `None`, `"gemini"`, `"3p"`, compare `pace._walk_pace_hourly` with the binary's `hourly` bucket by bucket at a pinned `--now`. Pass is every bucket within 0.01, or a difference traced to one of the three discovery rules the spec allows, with the files named. Counts and the command go in the statusline PR body.
- [ ] Spend page: with Task 12 deployed and the new binary installed on the spend page's host, run one full backfill; confirm totals dropped once and no `(ts, model, session, slug)` appears twice; record the transcript cutoff date.
- [ ] Open and merge the agent-statusline PR; restart the resident statusline servers on each host; confirm the needle renders in a live session on each.
- [ ] Bump the `agent-walker` and `agent-statusline` satellite pins in schoen-lab.
- [ ] Branch finish: fold durable notes into SPEC.md and both READMEs, then delete this plan and its spec.
