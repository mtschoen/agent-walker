# Native hourly pace walk: design

Working draft. Deleted with its plan at branch finish, after durable parts are
folded into `SPEC.md` and the two repos' docs.

## Intent

agent-statusline is the Python entry point; agent-walker's C++ binary is meant
to carry the critical-path transcript walks, with Rust, Go and Zig kept at
parity as a language comparison sandbox. One fleet walk never moved: the
statusline's hourly pace walk (`statusline_lib/pace.py::_walk_pace_hourly` and
`pace_walk.py`), which feeds the weekly pace needle. This project moves it into
the native walker as a new subcommand in all four languages, pins it with
conformance fixtures, and deletes the Python fleet walk.

This is project A of three. Project B (new perf tests for the capabilities
added since the 2026-06-09 board) and project C (a fresh optimization pass)
follow and get their own designs.

## Why now, and what the measurements say

Measured on chonkers, 2026-12-03, a 5-day window, medians of 3:

| walk | local root only | with the SMB extra root |
|---|---|---|
| Python `_walk_pace_hourly` (stdlib json, process pool) | about 390 ms | about 1700 ms |
| native `cost` mode, C++ 0.4.1 (same files, spawn included) | about 290 ms | about 1300 ms |

- The speedup from moving alone is modest (about 1.3x). The larger value is
  one code path, one price model, and a walk the optimization pass can then
  attack; the SMB root dominates and is a target for project C.
- The May 2026 objection (spawn cost per render) no longer applies: the walk
  now runs as a resident-server pool job behind a 15 s cache, not per render.
- **The two sides disagree on dollars by about 1.9x today** (native 386.68
  against Python 202.12 on the same local files). The native price table is
  stale (agent-walker issue 49). Price parity is therefore part of this
  project, not a follow-up.

## Goals

1. A `pace-hourly` subcommand, identical in C++, Rust, Go and Zig.
2. One price model (below) used by every pricing mode in all four
   implementations, matching the statusline's `cost.py`.
3. Antigravity transcripts and quota-pool filtering handled natively.
4. Conformance fixtures for all of the above; all four implementations pass.
5. agent-statusline calls the subcommand; `pace_walk.py` and the Python fleet
   walk are deleted.
6. The spend page shows the corrected prices without double counting.

Order of work (owner): C++ first, then Rust, Go and Zig, then conformance
sign-off across all four, then the statusline switch.

## Non-goals

- No performance work beyond not regressing. That is project C.
- No shared price file across repos. The table stays duplicated per
  implementation and in `cost.py`, pinned by fixtures.
- The statusline's per-session cost walk (`cost.py::walk_transcript`) stays in
  Python and remains the pricing reference.
- No archive (`.zst`) reading in the pace walk beyond what root flags already
  imply. The statusline passes explicit roots, so behaviour matches today.
- No Kimi, Qwen or Codex pricing.
- No fix for regex dialect differences (issue 53).

## Anti-goals

- The needle showing different dollars depending on which language was built.
- A blocked render. The render-budget invariant in agent-statusline's
  `AGENTS.md` holds: the call is a pool job with a subprocess timeout of at
  most 2 s.
- A failed or timed-out walk replacing a good cached series with an empty one.

## The subcommand

```
agent-walker pace-hourly --win-start <unix> [--now <unix>] [--pool gemini|3p]
    [--projects-root <path>] [--extra-projects-root <path>...] [--archive-root <path>...] [--no-config]
```

Output: one JSON line on stdout, exit 0.

```
{"hourly":[0.0,1.25,...],"win_start":1780000000,"buckets":121,"files_walked":116,"groups":26,"elapsed_ms":212}
```

- `buckets = max(1, floor((now - win_start) / 3600) + 1)`; `hourly` has exactly
  that many numbers; index 0 is the first hour of the window.
- `--win-start` is required (exit 2 with a usage line otherwise). `--now`
  defaults to the wall clock, as in the other modes. There is no `--period`.
- Root flags and config resolution behave exactly as in `cost` mode.
- No groups found: `hourly` is all zeros at the right length. No usable root:
  same output as the existing modes produce for an empty root (zeros, exit 0).
- Number formatting of `hourly` values is free; fixtures compare each bucket
  to within 0.01.
- A `--pool` value other than `gemini` or `3p` exits 2.

### Walk semantics

The walk is the `cost` mode walk with a different aggregation:

- Discovery, grouping by `(slug, session_id)` with subagents, and per-group
  dedup are unchanged.
- File-level prune: skip files with `mtime < win_start`.
- Line-level: the existing accept rules with cutoff `ts >= win_start`.
- **Id marking order (my call):** in `pace-hourly`, a message id is added to
  the group's seen set only after the line passes every other check (parseable
  timestamp, in window), as `pace_walk.py` does. A truncated or out-of-window
  copy must not suppress a later valid copy. `cost` and `events` keep the
  order SPEC.md gives today (id first, then timestamp); all four native walks
  and `cost.py` do it that way, and changing them is not part of this project.
  So `pace-hourly` needs its own filter order in each language.
- Each accepted turn adds its cost to bucket
  `floor((ts - win_start) / 3600)` when that index is inside `[0, buckets)`;
  turns timestamped after `now` fall outside and are dropped.
- **Model carry-forward:** within one file, a turn with an empty or missing
  model is priced with the most recent non-empty model among the turns
  already accepted from that file; lines dropped by dedup, timestamp or window
  never feed the carry (empty string if none, which prices as the sonnet
  default). This
  mirrors `pace_walk.py` and applies to `pace-hourly` only; `cost` and
  `events` keep their current per-turn model rule.

## Antigravity transcripts

Reference: `statusline_lib/agy_transcript.py::normalize_agy_assistant_entry`
and `pace_walk.py`.

- **Discovery:** under any root, a directory `<root>/<id>/` that contains
  `.system_generated/logs/transcript.jsonl` contributes that file as the group
  `("antigravity", <id>)`. This is in addition to the normal layout, and the
  same mtime prune applies.
- **Line shape:** a JSON line whose `type` is `"PLANNER_RESPONSE"` is treated
  as an assistant turn with:
  - timestamp from `created_at` (same ISO 8601 parse);
  - message id `agy-step:<step_index>` when `step_index` is present (any
    non-null value, rendered as its text, number or string), no id otherwise;
  - model from `model`;
  - `input_tokens` from `input_tokens`, cache read from `cache_read_tokens`,
    cache write from `cache_creation_tokens` (no TTL split, so the 5-minute
    multiplier applies), output from `output_tokens`; no web searches.
  Lenient per-field parsing applies as for Claude lines.
- **Scope (my call):** discovery and the line shape live in the shared walk,
  so `cost` and `events` also count Antigravity turns when a root contains
  them. `search` is untouched.
- **Pool filter:** with `--pool gemini` or `--pool 3p`, a turn counts only if
  it is an Antigravity turn and the carried-forward model maps to that pool.
  Mapping, by case-insensitive substring, first list that matches:
  - `3p`: `claude`, `opus`, `sonnet`, `haiku`, `fable`, `mythos`
  - `gemini`: `gemini`, `orchestrator`, `carbon`, `neon`, `argon`,
    `hydrogen`, `flash`
  - anything else maps to no pool and never counts under `--pool`.
  Without `--pool`, every accepted turn counts, Antigravity or not.

## Price model (replaces the Pricing section of SPEC.md)

Reference: `statusline_lib/cost.py` (`_price_row`, `_write_cost`,
`_cost_for_turn`) as of agent-statusline `a8f8caa`. Where this text and that
code disagree, the code wins and this text gets fixed.

A row is `(input per MTok, output per MTok, cache-read multiplier)`. Match on
the lowercased model id; first match wins, in this order:

| # | Matches | Input | Output | Cache read |
|---|---|---|---|---|
| 0 | Haiku 5.5 (`haiku-5-5` or `haiku-5.5`) with prompt tokens over 100,000 | 0.50 | 2.50 | 0.10 |
| 1 | `fable-5-2`, `fable-5.2`, `mythos-5-2`, `mythos-5.2` | 8.0 | 40.0 | 0.025 |
| 2 | `fable-5-1`, `fable-5.1`, `mythos-5-1`, `mythos-5.1` | 10.0 | 50.0 | 0.025 |
| 3 | `opus-5-5`, `opus-5.5` | 4.0 | 20.0 | 0.05 |
| 4 | Opus 4 and Opus 4.1 exactly (see below) | 15.0 | 75.0 | 0.10 |
| 5 | `sonnet-5-5`, `sonnet-5.5` | 2.0 | 10.0 | 0.05 |
| 6 | `sonnet-5` followed by `-`, `[` or end of string | 2.0 | 10.0 | 0.10 |
| 7 | Haiku 5.5 at or under 100,000 prompt tokens | 0.10 | 0.50 | 0.10 |
| 8 | `haiku-3-5` or `3-5-haiku` | 0.8 | 4.0 | 0.10 |
| 9 | `carbon` | 8.0 | 40.0 | 0.10 |
| 10 | `neon`, `orchestrator`, or `gemini` + optional version + `pro` (see below) | 3.0 | 15.0 | 0.10 |
| 11 | `argon` | 2.0 | 10.0 | 0.10 |
| 12 | `hydrogen` or `flash` | 0.50 | 2.50 | 0.10 |
| 13 | family `fable` or `mythos` | 10.0 | 50.0 | 0.10 |
| 14 | family `opus` | 5.0 | 25.0 | 0.10 |
| 15 | family `haiku` | 1.0 | 5.0 | 0.10 |
| 16 | anything else (sonnet default) | 3.0 | 15.0 | 0.10 |

- Row 4 is the regex
  `opus-4(?:-1)?(?:[-@]\d{8})?(?:-v\d+(?::\d+)?)?(?:\[|$)`: `opus-4`, optional
  `-1`, optional date suffix, optional Bedrock version suffix, then `[` or end
  of string. `opus-4-5`, `opus-4-6` and later must not match it.
- Row 10's third form is the regex
  `gemini[\s-]*(?:\d+(?:\.\d+)?[\s-]*)?pro`.
- Implementations without a regex engine on this path (C++, Zig) hand-write
  these matchers; the fixtures below are what holds them to the regexes.
- The Sonnet 5 date switch is removed. Sonnet 5 is 2.0/10.0 on every date.
- Prompt tokens, for the Haiku 5.5 tier only:
  `input_tokens + cache_read_input_tokens + write`, where `write` is
  `cache_creation_input_tokens` if non-zero, else the sum of
  `cache_creation.ephemeral_5m_input_tokens` and `ephemeral_1h_input_tokens`.

Cost of one turn:

```
write_cost = (five * 1.25 + hour * 2.0) * input_rate / 1e6      if five or hour is non-zero
           = cache_creation_input_tokens * 1.25 * input_rate / 1e6   otherwise
cost = (input_tokens * input_rate
        + cache_read_input_tokens * input_rate * read_mult
        + output_tokens * output_rate) / 1e6
       + write_cost
       + web_search_requests * 0.01
```

`five` and `hour` are `usage.cache_creation.ephemeral_5m_input_tokens` and
`ephemeral_1h_input_tokens`. A non-object `cache_creation` is an absent
subtree. The lenient per-field rules already in SPEC.md apply to the new
fields.

This model applies to every mode that prices: `cost`, `events` and
`pace-hourly` (the beacon modes price nothing). New in every implementation:
the per-row cache-read multiplier (today a flat 0.10) and parsing of the
nested `usage.cache_creation` object.

**Visible effect:** `cost` and `events` totals drop to match the statusline
(roughly half on current Fable-heavy usage). The spend page reads `events`;
see "Spend page" below for what that needs.

## Conformance

- New fixture family `shared/corpus/pace_hourly/<scenario>/` with a sibling
  `expected.json`, generated by `shared/generate_corpus.py` or a sibling
  generator, wired into `shared/conformance.py` for all four languages.
- Scenarios, at minimum: bucket boundaries (a turn exactly on an hour edge, a
  turn before `win_start`, a turn after `now`, the single-bucket window);
  parent and subagent dedup; id not poisoned by a truncated first copy; model
  carry-forward; an Antigravity brain directory; `--pool gemini`, `--pool 3p`
  and no pool over a root mixing Claude and Antigravity turns; an unknown
  `--pool` value; multi-root; empty root.
- Price fixtures: at least one turn per row of the table, both Haiku 5.5
  tiers including exactly 100,000 prompt tokens, the Opus 4 matcher's accept
  and reject cases (`claude-opus-4`, `claude-opus-4-1`,
  `claude-opus-4-20250514`, `claude-opus-4-1-v1:0`, `claude-opus-4[1m]`
  accepted; `claude-opus-4-5`, `claude-opus-4-6`, `claude-opus-4-8` rejected),
  `sonnet-5` against `sonnet-4-5` and `sonnet-5-5`, the three `gemini ... pro`
  spellings, and the 5-minute, 1-hour and flat cache-write forms.
- Expected dollar values come from running the fixture turns through the
  statusline's `_cost_for_turn` once at generation time and committing the
  numbers; the generator does not import the statusline at test time.
- The generators keep their own Python copy of the price model, as today
  (`generate_corpus.py`, `generate_events_corpus.py`); that copy is rewritten
  to the new model, and the PR records a one-time check of it against
  `cost.py::_cost_for_turn` over every fixture turn.
- Existing fixtures barely move: of the models in the corpus only
  `claude-sonnet-5` hits a changed row, so cost fixtures 15 and 16 (and their
  events equivalents) change and become one case. Everything else must stay
  byte-for-byte in `expected.json`; a wider diff means a bug.
- Version strings bump in all four implementations.

## The statusline switch (agent-statusline)

- `_walk_pace_hourly(win_start, pool)` becomes one `_walker_subcommand(
  "pace-hourly", ...)` call that passes the statusline's own resolved roots
  explicitly (`--projects-root` for the first, `--extra-projects-root` for the
  rest, `--no-config`) so the native side needs no knowledge of `app_dir()`
  routing, plus `--pool` when set. It returns the `hourly` list. When the
  statusline resolves no roots it does not call the binary and returns `[]`,
  as today.
- Timeout stays at the 2 s ceiling. Measured headroom on chonkers with the SMB
  root is thin (about 1.3 s); project C targets it.
- On any failure (no binary, old binary without the subcommand, timeout,
  bad JSON) the refresh job leaves the previous cache entry untouched and the
  needle keeps showing the last good series, or nothing if there never was one.
- `pace_walk.py` (including `agy_pool_for_model`, which has no other caller)
  and its re-exports in `pace.py` and `__init__.py` are deleted. The verify
  scripts that reach into it are rewritten, not dropped:
  `verify_model_pricing.py` pins `cost.py` directly; `verify_agy_quota.py`,
  `verify_multi_root_fallback.py`, `verify_pace_refresh.py`,
  `verify_statusline_agy_dispatch.py` and `backtest_pace.py` move to a faked
  `_walker_subcommand`. Coverage stays at 100% of `statusline_lib`.
- The installer's "optional native walker, Python fallback" text is replaced:
  without the binary, the pace needle and beacon ETA are absent, and the
  message says how to install agent-walker. (Owner: keep a Python fallback only
  if one is really in use. None is: pace never used the binary, and beacons
  have no Python path.)
- `shared/bench.py` in agent-walker loses its Python reference column, which
  imports the walk being deleted from a path that no longer exists.

## Spend page (schoen-lab `inference_manager`)

Owner decision, 2026-12-03: fix and reprice.

The spend page's `claude_walker` source reads `agent-walker events`. Its
samples carry no event identity, so `sample_cache.py` keys them on
`round(sample.usd, 6)` among other fields. After the price fix, a re-collected
event would sit beside its old-priced copy and count twice.

- Change the key for walker samples so the amount is not part of the identity
  (source, timestamp, model, session id, slug and the account and project
  dimensions remain), the same rule the file already applies to event-priced
  samples: a re-collected event replaces its earlier copy.
- Regression test: the same walker event collected at two prices leaves one
  sample, at the newer price.
- At rollout, after the new binary is installed on the spend page's host, run
  one full backfill so stored history is repriced as far back as transcripts
  exist. Samples older than the transcripts keep their old prices; say so in
  the PR with the cutoff date.
- This PR lands and deploys before the new binary is installed on that host.

### Acceptance gate before deleting the Python walk

On chonkers and llamabox, with the new binary installed, run the Python walk
and `pace-hourly` over the live roots for the current weekly window, with no
pool and with each pool. Every bucket must agree to within 0.01. Record the
counts and the command in the PR; any disagreement is fixed before the
deletion merges, except one traced to a discovery rule the native walk keeps
on purpose, which is recorded with the files involved:

- a session present in two roots is read from the first root only (Python
  reads both copies and dedups by id);
- a `.jsonl.zst` parent in a live root is read (Python reads only `.jsonl`);
- a file whose mtime cannot be read is included (Python excludes it).

### Rollout

1. agent-walker PRs merge (C++ first, then the ports, then conformance
   sign-off across all four). In parallel, the `inference_manager` key change
   merges and deploys.
2. Install the new binary on chonkers, llamabox and the steamdeck; confirm
   `agent-walker pace-hourly --win-start <t>` answers on each. Run the spend
   page re-backfill on its host and confirm the totals dropped once, with no
   doubled samples.
3. Run the acceptance gate.
4. Merge the agent-statusline PR, restart the resident statusline servers,
   confirm the needle renders on each host.
5. Bump the satellite pins in schoen-lab.

## Left to the builder

- Internal structure in each language (how the shared walk is factored for a
  third aggregation; where the price table lives).
- Fixture file names and generator layout.
- Whether Antigravity discovery reuses the existing fused directory walk or
  adds a probe per directory, as long as conformance holds.
- Exact `--help` text.
