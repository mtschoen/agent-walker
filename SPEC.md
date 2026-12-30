# agent-walker — Interface & Correctness Spec

Every implementation in this repo MUST honor this spec. The conformance
harness (`shared/conformance.py`) verifies it.

## CLI contract

### Invocation

```
walker --period <seconds> --win-start <unix-epoch> [--projects-root <path>]
```

| Flag             | Required | Type    | Default                 |
| ---------------- | -------- | ------- | ----------------------- |
| `--period`       | yes      | u64     | —                       |
| `--win-start`    | yes      | f64     | —                       |
| `--projects-root`| no       | path    | `~/.claude/projects`    |
| `--now`          | no       | f64     | current wall clock      |

`--win-start` and `--now` accept Unix epochs with optional fractional
seconds. `--now` exists so conformance tests can pin "now" to a
fixed moment; production callers omit it.

### Output

One JSON line on stdout, exit 0:

```json
{"trailing_usd": 1480.150500, "window_usd": 1480.150500, "files_walked": 294, "groups": 129, "elapsed_ms": 47}
```

Fields:

| Field         | Required | Type | Notes                                       |
| ------------- | -------- | ---- | ------------------------------------------- |
| `trailing_usd`| yes      | f64  | Cost in `[now - period, now]`               |
| `window_usd`  | yes      | f64  | Cost in `[win_start, ∞)`                    |
| `files_walked`| no       | u32  | Diagnostic — files that survived mtime skip |
| `groups`      | no       | u32  | Diagnostic — distinct (slug, session) keys  |
| `elapsed_ms`  | no       | u64  | Diagnostic — wall-clock from arg parse to print |

Unknown fields are reserved; consumers ignore them.

### Errors

Anything other than exit 0 with a single JSON line on stdout is "fall back
to caller's reference path." Stderr is for diagnostics. The walker MUST
NOT panic, hang, or write partial output. Bad input means clean error +
non-zero exit.

On a usage error (unknown flag, missing required flag, bad value, unknown
subcommand) the stderr diagnostic is followed by a pointer line:

```
walker: --period is required
Run 'agent-walker --help' for usage.
```

### Help & usage

A human running the binary with no arguments (or asking for help) gets a
friendly overview on **stdout** and exit **0** (not the terse error the
status-line caller never sees, since that caller always passes `--period`).

Help is shown (full overview to stdout, exit 0) when **any** of:

1. No arguments are given, OR
2. The first argument is `-h` or `--help`, OR
3. The first argument is a known subcommand and the *next* argument is
   `-h` or `--help` (e.g. `walker search --help`).

The overview lists every subcommand with a one-line description, the
**cost**-mode flag table (the common case) and a short `PACE-HOURLY OPTIONS`
block, since that mode takes `--pool` and no `--period`. Other
per-subcommand flag tables are out of scope for now: `walker search --help`
shows the same overview.
Exact wording is per-impl and NOT conformance-pinned; the parity guard
asserts only structure: exit 0, and stdout containing `USAGE`, every
subcommand name, and `--period`. The reference text:

```
agent-walker - fast cost & progress walker over Claude Code transcripts

USAGE:
    agent-walker [SUBCOMMAND] [OPTIONS]

With no subcommand it runs `cost` (back-compat for the status line).

SUBCOMMANDS:
    cost              Trailing + window USD over the transcript fleet (default)
    search <pattern>  Cross-root/-machine content search over transcripts
    events            One NDJSON line per assistant turn (ts, usd, model, session)
    beacons-latest    Most recent <progress-beacon> for a session
    beacons-history   Calibration bias_factor over begin/end beacon pairs
    pace-hourly       Hourly USD buckets since --win-start (weekly pace needle)

COST OPTIONS (default mode):
    --period <seconds>            Required. Trailing-window length.
    --win-start <unix>            Required. Cost-window start (unix epoch).
    --projects-root <path>        Transcript root (default: ~/.claude/projects).
    --extra-projects-root <path>  Additional root; repeatable.
    --archive-root <path>         Compressed archive root; repeatable.
    --no-config                   Skip ~/.claude/walker-roots.json extras.
    --now <unix>                  Pin "now" (default: wall clock; for tests).

PACE-HOURLY OPTIONS:
    --win-start <unix>            Required. Window start; bucket 0 begins here.
    --pool <gemini|3p>            Count only Antigravity turns in that quota pool.
    (plus the root flags and --now above; no --period)

GLOBAL:
    -h, --help     Show this help.
    --version      Print <lang>/<version>.

Full contract: SPEC.md in the source tree.
```

## Roots

Every root carries a transcript format tag: `claude-code`, `codex`, `qwen-code`,
`kimi-code`, or `claude-archive`. Cost, events, pace-hourly, and beacon modes
accept `claude-code` and `claude-archive` roots. Search accepts all five and
selects discovery and parsing from the tag.

An archive root at `<path>` is not walked directly. It contributes one
`claude-code` layout root per immediate subdirectory `<path>/<hostname>/`,
taken as found in ascending byte order of the directory name; no hostname
validation is performed. A missing or unreadable `<path>` supplied on the CLI
or in the config is skipped with the stderr line
`walker: archive root not a directory, skipping: <path>` and is never an
error. The implicit `~/claude-archive` root is skipped silently when it does
not exist.

Every subcommand walks an effective set of project roots assembled as:

1. **Primary root.** From `--projects-root <path>` if given, else
   `~/.claude/projects`. When `--projects-root` is omitted, the Antigravity
   brain folder `~/.gemini/antigravity/brain` is added directly after it if
   the directory exists, and skipped silently otherwise. Search has no use
   for this root.
2. **CLI extras.** Zero or more `--extra-projects-root <path>` flags.
3. **Config extras.** Read from `~/.claude/walker-roots.json` unless
   `--no-config` is passed.
4. **Archive roots**, expanded per the rule above and appended after every
   root from 1-3, in the order: implicit, CLI, config.
   - **Implicit.** When `--projects-root` is omitted, `~/claude-archive` is
     added as a `claude-archive` root if the directory exists. This holds for
     every mode, mirroring how search adds `~/.codex/sessions`. Supplying
     `--projects-root` keeps single-primary behavior and adds no archive root.
   - **CLI.** `--archive-root <path>`, repeatable, on every subcommand.
   - **Config.** A tagged object in `~/.claude/walker-roots.json`:
     `{"path": "...", "format": "claude-archive"}`. `--no-config` skips it as
     it skips every config extra.

Dedup by canonical path applies to the expanded `<path>/<hostname>/` roots,
not to the archive root itself, so an archive root that overlaps a live extra
root is handled by session-key dedup in `## Discovery` rather than by path.

For search only, when `--projects-root` is omitted, a second implicit root is
added with path `$CODEX_HOME/sessions` when `CODEX_HOME` is non-empty, otherwise
`~/.codex/sessions`, and format `codex`. Supplying
`--projects-root` preserves the historical single-primary behavior and tags
that path `claude-code`. CLI extra roots are also `claude-code`; use a tagged
config object for an additional Codex root. The implicit Codex root is inserted
directly after the primary root, followed by the implicit `qwen-code` root
`~/.qwen/projects`, followed by the implicit `kimi-code` root `~/.kimi-code`.
The Qwen and Kimi defaults follow the same home precedence and relative
fallbacks (`.qwen/projects` and `.kimi-code`). An explicit primary suppresses
all three implicit search roots. Tagged config extras can still add any format;
archive roots come last.

### Home directory

`~` in the default roots (`~/.claude/projects`, the Antigravity brain folder,
the archive root) and in the config path (`~/.claude/walker-roots.json`)
resolves identically across subcommands:

- **Windows:** `USERPROFILE`, falling back to `HOME`. `USERPROFILE` is the
  canonical Windows home; `HOME` is frequently unset, or set by git-bash to a
  POSIX-style path (`/c/Users/...`) that is not a valid native path.
- **Other platforms:** `HOME`, falling back to `USERPROFILE`.
- Neither set → the relative path `.claude/...` (empty-fleet / CI fallback).

### Config file shape

`~/.claude/walker-roots.json`:

```json
{
  "extra_roots": [
    "/mnt/chonkers/Users/mtsch/.claude/projects",
    {
      "path": "/mnt/chonkers/Users/mtsch/.codex/sessions",
      "format": "codex"
    },
    {
      "path": "/mnt/llamabox/home/schoen/claude-archive",
      "format": "claude-archive"
    }
  ]
}
```

Single key `extra_roots`: array of absolute path strings or tagged root
objects. A string is backward-compatible shorthand for
`{"path":"...","format":"claude-code"}`. Object `format` is exactly
`claude-code`, `codex`, `qwen-code`, `kimi-code`, or `claude-archive`; malformed
objects and unknown formats are skipped. Non-search modes ignore `codex`,
`qwen-code`, and `kimi-code` roots but honor `claude-archive` roots.

### Resolution

The combined list is:

- Deduplicated by `fs::canonical` (realpath); if `canonical` fails for
  an entry, fall back to its lexically-normalized form. The canonical form is
  used **only as the dedup key** — the path actually handed to discovery must
  stay in an enumerable form. (On Windows, canonicalizing a mapped network
  drive can yield a UNC / `\\?\` verbatim path that some directory walkers
  cannot enumerate; walk the original path, dedup by the canonical.)
- Filtered to existing directories. Non-existent extras are skipped
  silently with a stderr diagnostic. (This is the SMB-mount-unreachable
  case — walker must keep going.)
- Order: primary first, CLI extras in order, config extras in order.
  Root order decides only which file discovery keeps when two roots offer
  the same session key (`## Discovery`). It never changes the walk order
  inside a group, which follows file names alone (`## Dedup scope`).

Per-group dedup (`seen_ids` on `message.id`) is unchanged. Per-file
mtime filter is unchanged. All applied uniformly across roots.

## Discovery

Within any claude-code layout root, live or expanded from an archive, a
parent qualifies when its name is `<session_id>.jsonl` or
`<session_id>.jsonl.zst`, and a subagent when it is `agent-<agent_id>.jsonl`
or `agent-<agent_id>.jsonl.zst` under `<session_id>/subagents/`. The session
id is the file name with both suffixes stripped; the agent id is the same
with the leading `agent-` also stripped. Any other suffix is ignored.

A root expanded from a `claude-archive` root counts the files it ignored and
emits one stderr line per root,
`walker: <root>: skipped <N> files with an unrecognized suffix`, and only when
`N > 0`. A live `claude-code` root ignores stray files silently, as it always
has: the status line runs cost mode on every tick against the live tree, and a
stray file there must not add stderr to every invocation. `beacons-latest`
probes exact filenames (first `<slug>/<session_id>.jsonl` across immediate
project directories on its live-parent fast path, and exact parent/subagent
`.jsonl`/`.jsonl.zst` names on fallback) instead of scanning stray files, and
emits no such line at all.

Group by `(parent_dir_name, session_id)` where `session_id` is the parent
file's stem or the subagent's grandparent dir name.

**Antigravity layout.** In addition to the layout above, under any root (live
or expanded from an archive) a directory `<root>/<id>/` that contains
`.system_generated/logs/transcript.jsonl` contributes that file as the group
`("antigravity", <id>)`, with session key `("antigravity", <id>)`. The same
mtime prune applies. Antigravity discovery applies to `cost`, `events` and
`pace-hourly`; `search` ignores Antigravity transcripts.

Every discovered file carries a session key:

- parent: `(slug, session_id)`
- subagent: `(slug, session_id, agent_id)`

Discovery runs root by root in effective order and keeps the first file to
claim a key. Later duplicates are dropped before any file is opened. Live
roots precede archive roots, so a session present in both is read once from
its live `.jsonl` and no archive is inflated only to be discarded by the
existing `message.id` dedup. Two archive roots offering the same session
resolve the same way: first root wins.

Keys are claimed per file, so one group can hold files kept from different
roots, for example a live parent and an archived subagent. Those files are
still walked in the in-group order of `## Dedup scope`: parent first, then
subagents by file name, whatever root each came from.

The mtime prune below runs BEFORE the session-key claim: a file the prune
skips does not claim its key.

**Input size.** Neither the length of a transcript line nor the length of its
path limits what any mode reads: a multi-megabyte line does not end the walk of
its file, and a path past Windows' 260-character `MAX_PATH` is listed and read
like any other.

## Filters

### File-level (mtime)

Skip any file where `mtime < min(now - period, win_start)`. Prunes the
~80% of historical transcripts that can't possibly contain in-range
entries.

### File-level (compressed transcripts)

A file whose name ends in `.zst` is read whole into memory and decoded as a
single zstd frame sequence into a byte buffer; the existing per-line parser
then runs on that buffer instead of the raw file bytes. Streaming
decompression is out of scope: transcripts are single-digit MB and whole-file
inflate matches how all four impls already read live files.

A file that fails to decode (truncated, not zstd, out of memory) is skipped
with the single stderr line
`walker: unreadable archive file, skipping: <path>`; the walk continues and
the exit code stays 0. This mirrors the existing "unreadable file errs on the
side of exclusion, malformed line is skipped silently" posture: a bad archive
file must never fail a statusline tick.

### Line-level

Within each surviving file, accept a line iff:

1. The line is exactly one complete JSON value, followed by nothing but
   JSON whitespace (space, tab, CR, LF), and is valid UTF-8 throughout,
   including inside strings. Anything else is skipped silently: a truncated
   line (such as a final line cut off before its closing brace), trailing
   bytes after the value (`{...} xyz`, `{...}}`), two values on one line
   (`{...}{...}`), and a line with an invalid UTF-8 byte. A skipped line
   claims no message id.
2. `entry.message.role == "assistant"` (skip otherwise).
3. If `entry.message.id` is set and already seen **in this group's
   dedup set**, skip.
4. `entry.timestamp` parses as ISO 8601 (with optional `Z` suffix,
   interpreted as UTC). Skip otherwise.
5. `entry.timestamp >= min(period_cutoff, win_start)`.

Keys match exactly and case-sensitively at every depth. `Message`, `Usage`,
`INPUT_TOKENS`, `TIMESTAMP` and `Type` are unknown keys and are ignored like
any other, so an object holding both `"model"` and `"Model"` prices by
`model` alone.

**Antigravity lines.** A JSON line whose `type` is `"PLANNER_RESPONSE"` is
treated as an assistant turn, in place of rule 2, with these fields:

| Turn field          | Source                                                  |
| ------------------- | ------------------------------------------------------- |
| timestamp           | `created_at` (same ISO 8601 parse)                      |
| message id          | `agy-step:<step_index>` when `step_index` is an integer or string (see below), none otherwise |
| model               | `model`, else the selected model (below)                |
| `input_tokens`      | `input_tokens`                                          |
| cache read          | `cache_read_tokens`                                     |
| cache write         | `cache_creation_tokens` (no TTL split: flat write form) |
| `output_tokens`     | `output_tokens`                                         |
| web searches        | none (0)                                                |

`step_index` renders as text only for a JSON integer that fits a signed or
unsigned 64-bit value (printed in decimal) or a JSON string (its decoded text,
possibly empty). Floats (`7.0`, `7e0`), booleans, null, arrays, objects and
integers outside the 64-bit range give no id, so the turn skips dedup.

Lenient per-field parsing applies as for Claude lines. The remaining rules
(dedup, timestamp, window) apply unchanged. A planner line that has no `model`
after **model selection** and, in `pace-hourly`, nothing to carry forward
prices at the default row (row 16) and maps to no `--pool`. This shape applies
to `cost`, `events` and `pace-hourly`; `search` ignores Antigravity
transcripts.

**Antigravity model selection.** A planner line's model is, first match wins:

1. its own non-empty string `model`;
2. the latest selection made by a settings-change line earlier in the same
   transcript file;
3. otherwise none (`events` reports `""`, and `pace-hourly` applies its model
   carry-forward).

The selection never applies to Claude lines or to another file. A settings-change
line is not a turn: it prices nothing, emits no event and claims no id. It
selects whatever its `created_at`, so one before `--win-start` still applies. It
is a line that meets rule 1 of **Line-level**, has `type` equal to
`"USER_INPUT"` and a string `content` holding `<USER_SETTINGS_CHANGE>`, and
names a model as follows:

- Take the text of `content` after the first
  ``The user changed setting `Model Selection` from ``, then after the first
  `" to "` in that.
- Cut it at the first line feed, then at the first `". "`. Trim ASCII
  whitespace (space, tab, LF, CR, VT, FF) and drop one trailing `.`.
- The text `None` selects nothing.
- Otherwise it is a display name. Its model id is the words between ASCII
  whitespace and parentheses, joined with `-`, with ASCII letters lowercased:
  `Gemini 4 Hydrogen (Medium)` is `gemini-4-hydrogen-medium`, and
  `Claude Opus 5.5 (High)` is `claude-opus-5.5-high`. A name with no words
  selects nothing.

A line that selects nothing leaves the earlier selection in place.

**Where Antigravity transcripts live.** Antigravity writes each conversation
to `~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript.jsonl`.
`~/.gemini/antigravity/brain` is a default root (see "## Roots"), so `cost`,
`events` and `pace-hourly` count these turns with no root flags. With an
explicit `--projects-root`, a caller that wants them adds the brain folder
with `--extra-projects-root` or a `walker-roots.json` entry.

## Pricing

Reference: `statusline_lib/cost.py` (`_price_row`, `_write_cost`,
`_cost_for_turn`) in agent-statusline. Where this text and that code disagree,
the code wins and this text gets fixed.

A row is `(input per MTok, output per MTok, cache-read multiplier)`. Match on
the lowercased model id; first match wins, in this order:

| # | Matches | Input | Output | Cache read |
| - | ------- | ----- | ------ | ---------- |
| 0 | Haiku 5.5 (`haiku-5-5` or `haiku-5.5`) with prompt tokens over 100,000 | 0.50 | 2.50 | 0.10 |
| 1 | `fable-5-2`, `fable-5.2`, `mythos-5-2`, `mythos-5.2` | 8.0 | 40.0 | 0.025 |
| 2 | `fable-5-1`, `fable-5.1`, `mythos-5-1`, `mythos-5.1` | 10.0 | 50.0 | 0.025 |
| 3 | `opus-5-5`, `opus-5.5`, `opus-5-6`, `opus-5.6` | 4.0 | 20.0 | 0.05 |
| 4 | Opus 4 and Opus 4.1 exactly (see below) | 15.0 | 75.0 | 0.10 |
| 5 | `sonnet-5-5`, `sonnet-5.5`, `sonnet-5-6`, `sonnet-5.6` | 2.0 | 10.0 | 0.05 |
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
  `opus-4(?:[-.]1)?(?:[-@]\d{8})?(?:-v\d+(?::\d+)?)?(?:-(?:thinking|low|medium|high))?(?:\[|$)`:
  `opus-4`, optional `-1` or `.1`, optional date suffix, optional Bedrock
  version suffix, optional tier word (as in Antigravity ids such as
  `claude-opus-4.1-thinking`), then `[` or end of string. `opus-4-5`,
  `opus-4-6` and later must not match it.
- Row 10's third form is the regex
  `gemini[\s-]*(?:\d+(?:\.\d+)?[\s-]*)?pro`.
- Implementations without a regex engine on this path (C++, Zig) hand-write
  these matchers; the fixtures hold them to the regexes.
- Model ids are lowercased and scanned as ASCII (ASCII whitespace and digits
  only), so every language matches the C++ reference on unusual ids.
- Sonnet 5 is 2.0/10.0 on every date; no other row consults the timestamp.
- Prompt tokens, for the Haiku 5.5 tier only:
  `input_tokens + cache_read_input_tokens + write`, where `write` is
  `cache_creation_input_tokens` if non-zero, else the sum of
  `cache_creation.ephemeral_5m_input_tokens` and `ephemeral_1h_input_tokens`.
- Opus 1M-tier doubling is **not** applied here; the harness does not apply it
  in practice (measured 0% error vs authoritative `costUSD` on big-context Opus,
  incl. 26M-cache-read sessions), so token rates alone match.
- **Web search:** each server-side web search request is charged a flat
  **$0.01** (billed at $10 / 1,000), added on top of token cost and NOT
  divided by 1M. The count comes from
  `usage.server_tool_use.web_search_requests` (nested object; absent -> 0).
  Verified to the cent against the authoritative per-model `costUSD` in
  `~/.claude.json`.

This model applies to every mode that prices: `cost`, `events` and
`pace-hourly`. The beacon modes price nothing.

Cost for one assistant turn (all token counts default to 0 if missing):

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
`usage.cache_creation.ephemeral_1h_input_tokens`.

Token field names in the JSONL `usage` object:
`input_tokens`, `output_tokens`, `cache_read_input_tokens`,
`cache_creation_input_tokens`, and the nested object `cache_creation` with
`ephemeral_5m_input_tokens` and `ephemeral_1h_input_tokens`. The web-search
count is nested one level deeper: `usage.server_tool_use.web_search_requests`
(uint, default 0 when the object or field is absent).

### Lenient per-field parsing

Wrong-typed fields inside an otherwise-valid JSONL entry MUST NOT poison
the line. A turn that passes the line filters (assistant role, parseable
timestamp, window) is priced from whatever fields are usable; in the
worst case it is emitted/counted as a zero-usd record. Decided 2026-06-10
(closes the strict-vs-lenient divergence: rust/go previously dropped the
whole line on any type mismatch, cpp/zig already parsed per-field):

- A wrong-typed leaf is treated as **absent**. Non-string `model`, `id`,
  `timestamp`, `role` behave exactly like a missing field (so a
  non-string `timestamp` still skips the line via the existing
  missing-timestamp filter, and a non-string `id` simply does not
  participate in dedup).
- A non-object `usage`, `server_tool_use` or `cache_creation` is treated as
  an absent subtree (all counts 0).
- A token-count field accepts any JSON **number**: the value used is
  `trunc(n)` (toward zero) when `0 <= trunc(n) <= u64::MAX`, otherwise
  the field is treated as absent (0). So `1.5` counts 1, `2e2` counts
  200, `-5`, `1e300`, and 24-digit integers count 0. Out-of-range values
  MUST NOT panic, saturate, or abort the walker. Non-number tokens
  (strings, objects, …) are treated as absent.
- Unknown keys inside `usage`, `server_tool_use` and `cache_creation` are
  skipped.

These rules apply wherever the pricing formula is applied (cost, events,
pace-hourly; they share one parser per impl).

## Bucketing

For each accepted assistant turn:

```
if ts >= now - period:   trailing += cost
if ts >= win_start:      window   += cost
```

Both can be true (overlapping ranges); the same cost contributes to both
buckets.

## Dedup scope

Per **session group**. The dedup `seen_ids` set is local to one
`(slug, session_id)` group; it covers `parent.jsonl` and any
`subagents/agent-*.jsonl` under the same session_id. Cross-session dedup
is NOT performed — the only collision pattern observed in real corpora
is parent ↔ its-own-acompact-subagent, which session-grouping handles.

Within a group, the parent transcript `<session_id>.jsonl` is walked
first, then the `subagents/agent-*.jsonl` files in ascending byte order of
file name. An archive file orders by its logical name, the name without
`.zst`. The order depends on these names alone, never on which root a file
came from, on root order, or on directory enumeration order. A single
shared `seen_ids` set is consulted before counting, so when copies of one
message id differ in usage or timestamp, the copy walked first that claims
the id decides the result. Real transcripts do hold such copies, and copies
with different timestamps can land in different buckets, so this order is
part of the contract.

## Concurrency

Free choice per implementation. Goal: pin all available cores on the
parse work. Recommended starting point: spawn min(8, ncpu) workers; one
group per work unit; merge sums after.

Determinism: the same input MUST produce the same output regardless of
how groups are scheduled. Float addition order within a group is
deterministic (sequential walk inside a group); cross-group sums use
fully-associative addition over a small set so reordering is acceptable
within float epsilon (±$0.01 budget covers it).

## Subcommands

The bare `walker --period ... --win-start ...` invocation maps to the
`cost` subcommand and stays the back-compat shape for existing callers.
A subcommand is introduced when the first positional argument matches
a known name; otherwise the bare-flag invocation is treated as `cost`.

### `beacons-latest --session-id <id> [--projects-root <path>] [--now <unix>]`

Finds the latest assistant message containing a
`<progress-beacon>...</progress-beacon>` block for `<id>`. The JSON inside must
parse and contain the required fields `kind` and `summary`.
`eta_seconds` is required for `begin`/`report` but **optional when
`kind` is `"end"`**, defaulting to `0`: an end beacon carries no
remaining-time estimate, agents routinely omit the field in practice,
and rejecting those beacons left lifecycles permanently open (the
status line and the recency-nudge hook then treat the session as
forever mid-turn). `drift` is **optional** — accepted and passed
through when present, but its absence no longer rejects the beacon
(`beats_left` is likewise optional). When the source beacon omits
`drift`, the returned `beacon` object omits it too; an omitted
`eta_seconds` on an end beacon IS normalized to `0` in the output.

**Unique live plain-parent fast path.** Before full discovery, the walker
enumerates each effective root's immediate project directories once and probes
`<slug>/<id>.jsonl` as a regular plain file without listing project, session,
or `subagents/` directories and without probing `.jsonl.zst` files. When across
all effective roots there is **exactly one** matching plain parent file and it
belongs to a live root (not an archive root), the walker reads that file
backwards from EOF and returns the **first valid beacon-bearing assistant
record** encountered (taking the last valid beacon block within that entry). On
a hit, that physical tail record wins even if an earlier physical line in the
same file has a higher `timestamp` or a same-ID nested subagent or compressed
archive file has a newer `timestamp`.

**Fallback lookup.** If no plain parent matches, more than one plain parent
matches across the effective roots, the only plain parent belongs to an archive
root, root enumeration or tail reading cannot establish a hit, or the unique
live plain parent contains no valid beacon, the walker falls back to searching
all matching parent (`<slug>/<id>.jsonl[.zst]`) and subagent
(`<slug>/<session>/subagents/agent-<id>.jsonl[.zst]`) transcripts across
effective roots and returns the valid beacon with the highest `timestamp`.

Output:

```json
{"beacon": {...} | null, "emitted_at": <unix> | null, "age_seconds": <num> | null, "elapsed_ms": <u64>}
```

Malformed JSON or missing required fields → silently skip (treated as no
beacon).

`--now` exists for conformance determinism (otherwise `age_seconds`
varies per wall clock); production callers omit it.

### `beacons-history --period <seconds> [--win-start <unix>] [--projects-root <path>] [--now <unix>]`

Walks the full fleet under the time window. For each session group
(same grouping as `cost` mode), iterate that group's beacons in
**timestamp-ascending order** (stable on ties), tracking a single
in-flight `pending_begin` (a `(timestamp, beacon)` or null):

- On `kind: "begin"`: if a `pending_begin` is already held, **orphan
  it** (emit no pair for that prior begin) and replace it with this
  one; otherwise just record it.
- On `kind: "end"`: if a `pending_begin` is held and the end's
  `timestamp > pending_begin.timestamp`, emit one pair (fields below)
  and clear `pending_begin`. An `end` with no held begin is
  **orphaned** (no pair).
- On `kind: "report"` (or any other kind): ignored for pairing.

This emits **one pair per properly-closed begin→end lifecycle**, so a
session with N lifecycles yields up to N pairs. (The previous rule —
"earliest begin + latest end per group" — collapsed every lifecycle in
a session into one oversized span, dividing whole-session wall-clock by
the first lifecycle's eta; this replaces that bug.) Each emitted pair
has three elapsed fields:

- `actual_elapsed = end_timestamp - begin_timestamp` (wall-clock)
- `idle_excluded` = sum of gaps inside that pair's `[begin_ts, end_ts]`
  that immediately precede a real user prompt (`type: "user"` entries
  with non-`tool_result` content). Tool-result entries don't count as
  idle because they're agent-active time waiting on tool execution.
- `active_elapsed = max(0, actual_elapsed - idle_excluded)`

A pair qualifies for the window when its `begin_ts` survives the
per-beacon collection filter `begin_ts >= window_lo`, where
`window_lo = max(now - period, win_start)`. The window filters on the
begin timestamp; the derived span may extend past it.

Computes `bias_factor = median(active_elapsed / begin_eta)` across all
emitted pairs. Even-count median is the mean of the two middle values.
The calculation excludes user-idle time because including it makes the
bias unrepresentative of the agent's actual estimation accuracy — a
session where the user walked away for an hour shouldn't punish the
agent's ETA the same as one where the agent genuinely worked an hour.

Output:

```json
{"pairs": [{"begin_eta": <num>, "actual_elapsed": <num>, "idle_excluded": <num>, "active_elapsed": <num>}, ...], "session_count": <num>, "n_pairs": <num>, "bias_factor": <f64> | null, "elapsed_ms": <u64>}
```

If `n_pairs == 0`, `bias_factor` is `null`.

### `events --period <seconds> [--win-start <unix>] [--projects-root <path>] [--no-config] [--extra-projects-root <path>...] [--now <unix>]`

Emits one JSON object per line (NDJSON) on stdout — one entry per
accepted assistant turn. Reuses cost-mode's parse, dedup, filter, and
pricing logic verbatim; only aggregation differs (per-turn output
instead of accumulated totals).

Flag summary:

| Flag                    | Required | Type    | Default              |
| ----------------------- | -------- | ------- | -------------------- |
| `--period`              | yes      | u64     | —                    |
| `--win-start`           | no       | f64     | `now - period`       |
| `--projects-root`       | no       | path    | `~/.claude/projects` |
| `--no-config`           | no       | bool    | false                |
| `--extra-projects-root` | no       | path[]  | (empty)              |
| `--archive-root`        | no       | path[]  | (empty)              |
| `--now`                 | no       | f64     | current wall clock   |

`--no-config` suppresses loading `~/.claude/walker-roots.json`.
`--extra-projects-root` may be repeated; each value appends an extra
root (same semantics as cost mode). `--now` exists for conformance
determinism; production callers omit it.

**Window predicate.** A turn is emitted iff:

```
ts >= min(now - period, win_start)
```

When `--win-start` is omitted, `win_start` defaults to `now - period`,
so the predicate simplifies to `ts >= now - period`.

Every turn that passes this predicate (the same one used by cost
mode's step-5 line filter) is emitted as its own NDJSON line. There
is no further bucketing into `trailing` vs `window` totals — that
split is cost mode's aggregation, not events'.

**Output format.** One JSON object per accepted turn, field order
fixed (matters for line-equality conformance):

```json
{"ts": 1716480000.123, "usd": 0.004217, "model": "claude-sonnet-4-6", "session_id": "abc123", "slug": "C--Users-mtsch--claude-projects--myproject", "id": "msg_01AbCdEf"}
```

Fields:

| Field        | Type   | Notes                                                        |
| ------------ | ------ | ------------------------------------------------------------ |
| `ts`         | f64    | Unix epoch (seconds, fractional) of the assistant turn       |
| `usd`        | f64    | Cost of this turn in USD, computed by the Pricing formula    |
| `model`      | string | Lowercased model id from the transcript; empty string if absent |
| `session_id` | string | Session identifier — same grouping key as cost mode          |
| `slug`       | string | Parent directory name of the `.jsonl` file                   |
| `id`         | string | Stable turn id: the turn's dedup message id, or `""` (see below) |

**Turn id.** `id` is the same message id that dedup uses (see Line-level):
`entry.message.id` for a Claude line, `agy-step:<step_index>` for an
Antigravity `PLANNER_RESPONSE` line. It is always the last field. A turn
with no dedup identity (an absent, empty or non-string `message.id`, or an
Antigravity `step_index` that gives no id) is emitted with `"id": ""`; such
turns are never deduplicated and an empty id says nothing about turn
identity. The id depends only on the turn's content: the same turn has the
same id on every run and in every implementation, whether it is read from a
live transcript or from a `.jsonl.zst` archive of it, and it does not depend
on price, file path or walk order. Distinct turns in one `(slug, session_id)`
session group share an id only when dedup treats them as one turn (see Dedup
scope), so `(slug, session_id, id)` identifies a turn whenever `id` is
non-empty.

No summary or final line is emitted. The consumer reads until EOF.
Exit 0 even when the output stream is empty.

**Ordering.** Implementations MAY emit lines in any order. Conformance
compares event sets as a multiset, sorted by `(ts, session_id, model)`
for tie-breaking stability.

### `pace-hourly --win-start <unix> [--now <unix>] [--pool gemini|3p] [--projects-root <path>] [--extra-projects-root <path>...] [--archive-root <path>...] [--no-config]`

The `cost` walk with a third aggregation: hourly buckets of cost since
`--win-start`. Feeds the statusline's weekly pace needle.

Flag summary:

| Flag                    | Required | Type    | Default              |
| ----------------------- | -------- | ------- | -------------------- |
| `--win-start`           | yes      | f64     | -                    |
| `--now`                 | no       | f64     | current wall clock   |
| `--pool`                | no       | string  | (none)               |
| `--projects-root`       | no       | path    | `~/.claude/projects` |
| `--extra-projects-root` | no       | path[]  | (empty)              |
| `--archive-root`        | no       | path[]  | (empty)              |
| `--no-config`           | no       | bool    | false                |

There is no `--period`. A missing `--win-start` is a usage error (exit 2 with
a usage line). A `--pool` value other than `gemini` or `3p` exits 2. Root
flags and config resolution behave exactly as in `cost` mode.

**Output.** One JSON line on stdout, exit 0:

```json
{"hourly":[0.0,1.25],"win_start":1780000000,"buckets":2,"files_walked":116,"groups":26,"elapsed_ms":212}
```

| Field          | Required | Type    | Notes                                          |
| -------------- | -------- | ------- | ---------------------------------------------- |
| `hourly`       | yes      | f64[]   | Exactly `buckets` numbers; index 0 is the first hour of the window |
| `win_start`    | yes      | number  | The `--win-start` value                        |
| `buckets`      | yes      | u32     | `max(1, floor((now - win_start) / 3600) + 1)`  |
| `files_walked` | no       | u32     | Diagnostic                                     |
| `groups`       | no       | u32     | Diagnostic                                     |
| `elapsed_ms`   | no       | u64     | Diagnostic                                     |

`--win-start` and `--now` parse strictly: the whole value must be a decimal
number, so trailing text such as `12abc` exits 2 with a usage line. The
grammar is an optional sign (`+` or `-`), digits with an optional fraction
(`5.`, `.5` and `5.25` all count) and an optional exponent (`e` or `E`, an
optional sign, digits). Hex (`0x10`, `0x1p3`), digit separators (`1_0`),
surrounding whitespace and the empty string exit 2 in every implementation.
A value that underflows to zero, such as `1e-400`, is accepted as `0`.
A non-finite `--win-start` or `--now` (nan, inf), or a window of more than
1,000,000 buckets, exits 2 with a usage line.

No groups found: `hourly` is all zeros at the right length. No usable root
produces the same output as the other modes produce for an empty root (zeros,
exit 0). Number formatting of `hourly` values is free; conformance compares
each bucket to within 0.01.

**Walk.** Discovery, grouping by `(slug, session_id)` with subagents, the
in-group walk order and per-group dedup are as in `cost`, including the
Antigravity layout.

- File-level prune: skip files with `mtime < win_start`.
- Line-level: the accept rules above with cutoff `ts >= win_start`.
- **Bucket rule.** Each accepted turn adds its cost to bucket
  `floor((ts - win_start) / 3600)` when that index is inside `[0, buckets)`.
  A turn timestamped after `now` is dropped only when its index is at or past
  `buckets`; a turn up to the end of the last bucket (for example `now + 1`)
  still counts there. There is no separate `ts > now` check.
- **Id-marking order.** A message id is added to the group's seen set only
  after the line passes the line checks (parseable timestamp, not before
  `--win-start`). A truncated copy, or a copy before `--win-start`, must not
  suppress a later valid copy.
  `cost` and `events` keep the order in Line-level (id check before the
  timestamp), so `pace-hourly` has its own filter order in each language.
- **Model carry-forward.** Within one file, a turn with an empty or missing
  model (a planner line: after **Antigravity model selection**) is priced with
  the most recent non-empty model among the turns already
  accepted from that file. Lines dropped by dedup, by an unparseable timestamp
  or by a timestamp before `--win-start` never feed the carry. With no such model the model is the empty string, which
  prices as the sonnet default. `cost` and `events` keep their per-turn model
  rule.
- **`--pool`.** With `--pool gemini` or `--pool 3p`, a turn counts only if it
  is an Antigravity turn and its carried-forward model maps to that pool. The
  mapping is by case-insensitive substring, first list that matches:
  - `3p`: `claude`, `opus`, `sonnet`, `haiku`, `fable`, `mythos`
  - `gemini`: `gemini`, `orchestrator`, `carbon`, `neon`, `argon`,
    `hydrogen`, `flash`

  Anything else maps to no pool and never counts under `--pool`. Without
  `--pool`, every accepted turn counts, Antigravity or not.
- **Bucket and pool checks come last.** A turn at or after `--win-start`
  whose bucket index is past the last bucket, or that `--pool` filters out, still claims its
  message id and still feeds the model carry-forward; those two checks
  decide only whether its cost is added to a bucket.

### `search <pattern> [flags]`

Content search over transcripts for the recall problem ("you said X a few
sessions ago, but didn't commit it to memory"). The differentiator is
**cross-root / cross-machine** lookup: search inherits the multi-root
resolution from `## Roots`, so a query reaches into mounted remote-host
transcripts when configured. Read-only — search MUST NOT write to a
transcript or to memory. `<pattern>` is required and positional; an empty
pattern is an error.

| Flag | Default | Notes |
| ---- | ------- | ----- |
| `--regex` | false | Treat pattern as a regex (subject-only `^`/`$` by default; leading `(?m)` enables multiline anchors; no lookaround/backreferences). |
| `--case-sensitive` | false | Default is case-insensitive (the usual recall case). |
| `--role <user\|assistant\|both>` | both | Restrict by message role. |
| `--since <t>` / `--until <t>` | none / now | RFC3339 timestamp or relative (`7d`, `12h`). |
| `--cwd <path>` | any | Restrict to sessions whose recorded working directory is this real path (see `--cwd` paths below). |
| `--context <N>` | 1 | Turns of context before AND after each hit (`0` = hit only). |
| `--limit <N>` | 50 | Soft cap; overflow sets `truncated` and emits a stderr narrowing hint. |
| `--count-only` | false | Emit only the summary record — a cheap pre-flight to size a query. |
| `--include-tool-blocks` | false | Also search inside `tool_use` / `tool_result` blocks. |
| `--include-queue-ops` | false | Also index content-bearing `queue-operation` entries as `role: user`. |
| `--format <pretty\|jsonl>` | pretty | `jsonl` is agent-consumable (one record per line). |
| `--snippet-chars <N>` | 240 | Max snippet preview chars per hit. |
| `--archive-root <path>` | none | Compressed archive root; repeatable. Adds a `claude-archive` root. |
| `--transcript-format <claude-code\|codex\|qwen-code\|kimi-code>` | all | Restrict roots before discovery, matching, counts, and limits. |

**Discovery.** Search ignores Antigravity transcripts. For `claude-code`
roots, search walks parent transcripts (`<root>/<slug>/<sid>.jsonl`) AND
subagent transcripts (`<root>/<slug>/<session>/subagents/agent-*.jsonl`) in
every resolved root, mirroring `## Discovery`. A subagent hit reports `session_id` =
the enclosing session directory name (its parent session), so subagent
hits group with their parent in `sessions_matched`. `--cwd <path>`
restricts both forms by each transcript's recorded directories (see
`--cwd` paths below); the `--since` mtime fast-path prune applies per
file to parents and subagents alike.

When `--transcript-format` is set, it filters format-tagged resolved roots
before discovery. This applies to the implicit defaults and tagged config
extras, so source-specific search cannot lose hits to another format's per-call
limit or count. For `codex` roots, search walks exactly
`<root>/YYYY/MM/DD/rollout-<iso>-<uuid>.jsonl`; there is no slug directory and
no subagent layout. The first record must be `type: "session_meta"`. Its
`payload.session_id` (or legacy `payload.id`) is the result `session_id`, and
its string `payload.cwd` is the result `cwd_slug` and the recorded directory
`--cwd` is matched against. Files without valid metadata or without the
`rollout-*.jsonl` name are skipped.

For `qwen-code` roots, search walks only direct files at
`<root>/<slug>/chats/<session>.jsonl`. The filename stem supplies `session_id`,
the project directory supplies `cwd_slug`, and the configured projects root
supplies `host_root`. Metadata, runtime sidecars and JSONL files outside `chats`
are not transcripts. Recorded-directory filtering and per-file mtime pruning
apply.

For `kimi-code` roots, search discovers sessions from `<root>/session_index.jsonl`
(line-delimited JSON objects with non-empty string `sessionId`, `sessionDir`, and
optional string `workDir`; malformed rows and nonexistent/unreadable directories
are skipped individually) unioned with the bounded fallback layout
`<root>/sessions/<wd>/session_<suffix>/agents/<agentId>/wire.jsonl`. Within each
session directory, only direct `agents/<agentId>/wire.jsonl` files are walked;
directory symlinks are not followed and wire paths are deduplicated by canonical
path (index entries first, then fallback). `session_id` is the index `sessionId`
for indexed sessions, else non-empty `state.json.id`, else the `session_`
directory suffix; parent and child agents share the parent `session_id`, while
`file_path` identifies the specific agent wire file and context remains within
one wire file. Optional `<sessionDir>/state.json` supplies working directory
(`cwd`, then legacy `workDir`, then index `workDir`) for `cwd_slug` and `--cwd`
filtering, plus optional `session_title` (non-empty string `title`),
`session_created_at` (`createdAt`), and `session_updated_at` (`updatedAt`,
normalized to UTC RFC3339 from finite numeric milliseconds or RFC3339 strings).
Missing or malformed `state.json` does not discard valid wire files. Per-file
`--since` mtime pruning uses each `wire.jsonl` file's mtime, not the index or
state file.

Filters apply cheapest-first per `## Filters`: file mtime, recorded
directory, role, tool-block exclusion, time window, then the pattern match.

**`--cwd` paths.** `--cwd` takes a real filesystem path; there is no slug mode.
A transcript is selected when a recorded directory equals the filter path after
lexical normalization. Comparison is exact equality of the normalized
directory, never substring, basename, ancestor or glob matching, and never
requires the directory to exist on the searching host.

- *Recorded directories.* Codex: the first record's `payload.cwd`. Kimi:
  `state.json`'s `cwd`, then legacy `state.json`'s `workDir`, then
  `session_index.jsonl`'s `workDir`. Claude and Qwen: the top-level string `cwd`
  of any record in the transcript, wherever the record sits in the file and
  whatever its role or text; a file recording several directories is selected
  when any one matches, and the selection covers the whole file (parents,
  subagents and `.jsonl.zst` archives alike). A transcript with no usable
  recorded `cwd` is searchable without `--cwd` but never matches a `--cwd`
  filter. `cwd_slug` in results is unchanged.
- *Syntax, not host.* A path is read by its own syntax on every host. A Windows
  drive path (`C:\...` or `C:/...`) accepts either separator, any case and
  trailing separators; a UNC path (`\\server\share\...`, or `//server/share/...`)
  does the same. POSIX paths stay case-sensitive.
- *Windows case folding* is a fixed rule set so every implementation agrees:
  simple lowercase for ASCII `A-Z`, U+00C0-U+00DE (except U+00D7), the Latin
  Extended-A pairs (U+0100-U+012F, U+0132-U+0137 and U+014A-U+0177 upper = even
  code point; U+0139-U+0148 and U+0179-U+017E upper = odd code point; U+0178 to
  U+00FF), Greek U+0391-U+03A9 (except U+03A2), and Cyrillic U+0400-U+042F.
  Other characters compare as written.
- *Normalization* is lexical: empty and `.` components are dropped, `..` removes
  the previous component and never climbs above the root, trailing separators
  are ignored, spaces and non-ASCII characters are preserved, and symlinks are
  not resolved.
- *Git Bash and double slashes.* `/c/Dev/x` is read both as the literal POSIX
  path and as the Windows path `C:\Dev\x`; a leading `//server/share/...`
  is read both as a POSIX path (`//` collapses) and as that UNC path. The
  filter matches a recorded directory equal to any of its readings. The
  recorded side is read once, literally, so a recorded `/c/Dev/x` does not
  match the query `C:\Dev\x`.
- *Relative values* (including `.`, `..` and bare names) resolve against the
  process working directory in that directory's own syntax: a Windows working
  directory splits on both separators, a POSIX one only on `/`. A string that
  resembles an old project slug is an ordinary relative path.
- *Errors (exit 2, `--cwd` named in the diagnostic).* An empty or blank value, a
  NUL byte, a drive with no directory (`C:`, `C:project`), a backslash-rooted
  path with no drive or UNC share (`\work`), a relative value when the working
  directory is unavailable or not absolute. An omitted flag is the only way to
  skip filtering; `--cwd ""` is an error.
- *Misses.* A well-formed path that no recorded directory matches is a normal
  success. When the filter selects no transcript while at least one root was
  readable, search writes one stderr line
  `walker: search: no transcript under the reachable roots records a working directory matching --cwd <value>`
  (the wrapper carries it as `note`). The line is derived from directory
  selection, never from zero text hits, so a matching project whose text does
  not match the pattern produces none.

**Content extraction.** `message.content` is sometimes a bare string (older
user-prompt format) and sometimes an array of content blocks; parse it untyped
and concatenate the `{"type":"text"}` blocks — strict typed deserialization
silently drops ~10% of older user prompts. Search reaches `role: user` and
`role: assistant` messages only.

For Codex, search indexes legacy `type: "event_msg"` records whose payload is
`{"type":"user_message","message":"..."}` or
`{"type":"agent_message","message":"..."}`. They map to roles `user` and
`assistant`, respectively. It also indexes current `type: "response_item"`
records whose payload has `type: "message"`: a `user` record contributes its
string `input_text` blocks and an `assistant` record contributes its string
`output_text` blocks, newline-joined in content order. Other roles, block types,
wrong-typed fields, and non-`response_item` envelopes are ignored. In particular,
`item_completed` message mirrors are not indexed, so they cannot duplicate the
canonical assistant response. The record's top-level `timestamp` supplies search
ordering and time filtering. Claude Code extraction remains unchanged.
Empty string blocks contribute separators; only messages whose joined text is
empty (including zero accepted string blocks) are skipped, so two empty blocks
remain a turn containing `"\n"`.

Search preserves distinct `event_msg` and `response_item` records even when
their role and text match. These envelopes do not provide a shared message
identity, so text equality alone cannot distinguish a mirror from a repeated
prompt. Counts and context are record-based; no cross-envelope text deduplication
is performed. Only the known `item_completed` mirror envelope is excluded.

For Qwen, top-level `type: user` with `message.role: user` maps to user;
`type: assistant` with `message.role: model` maps to assistant. String `text`
values in `message.parts` are newline-joined in order, without requiring a
Claude-style `type: text` tag. Parts with `thought: true` are excluded.
Malformed records and wrong-typed parts are skipped; empty strings contribute
separators, so two empty parts yield a searchable newline while zero parts or
one empty part yield no turn. Physical line numbers and top-level timestamps
are preserved. Search is record-based without branch replay or text deduplication.
System and `tool_result` records, function calls/responses, attachments and
reasoning are excluded even with `--include-tool-blocks` or `--include-queue-ops`.
Qwen contributes only historical prose, never cost, events or beacons.

For Kimi (`wire.jsonl`), `type: "context.append_message"` with `message.role:
"user"` contributes bare string `message.content` or newline-joined string `text`
from `{"type":"text","text":"..."}` blocks when `message.origin` is absent or has
`origin.kind == "user"` (non-user origins such as `injection` or
`skill_activation` are excluded). `type: "context.append_loop_event"` contributes
assistant prose only when `event.type == "content.part"` and `event.part.type ==
"text"` with non-empty string `event.part.text`. Each accepted physical record is
preserved as a distinct turn (no cross-record joining or content deduplication).
`turn.prompt`, prompt-status envelopes, reasoning (`think`), tool calls/results,
configuration/system profiles, usage, logs, snapshots, attachments, unknown
events, and malformed lines are excluded, including with `--include-tool-blocks`
and `--include-queue-ops`. Finite numeric event `time` (epoch milliseconds)
normalizes to the numeric timestamp and UTC RFC3339 millisecond string
(`YYYY-MM-DDTHH:MM:SS.mmmZ`); missing or invalid event times keep existing
undated-record filtering semantics and are never replaced by session timestamps.
Kimi hits may include optional `session_title`, `session_created_at`, and
`session_updated_at` fields when valid in `state.json`; absent or invalid
metadata is omitted and never added to other formats. Kimi contributes only
historical prose, never cost, events, pace, or beacons.

**Queue operations.** When you type into the prompt while the agent is busy,
Claude Code queues the input as a `type: "queue-operation"` entry with no
`message` object — invisible to search by default. With `--include-queue-ops`,
such an entry is indexed as `role: user`, reading the **root-level `content`
field** (not `message.content`) and the root `timestamp`; an entry with empty
or absent `content` is skipped, so only the content-bearing `enqueue` and
`popAll` operations surface (`remove`/`dequeue` carry none). There is no
task-notification filtering and no dedup — the flag is the only gate. Queue-ops
count as `role: user` (so `--role assistant` excludes them even with the flag
on) and the time-window filter applies.

Output (`--format jsonl`): one hit record per line, a summary record last.

```json
{"type":"hit","session_id":"...","cwd_slug":"...","host_root":"...","file_path":"...","line_number":147,"timestamp":"...","role":"assistant","snippet":"...","match_offsets":[[1,16]],"context_before":[{"role":"...","text":"...","timestamp":"..."}],"context_after":[{"role":"...","text":"...","timestamp":"..."}]}
{"type":"summary","hits":3,"sessions_matched":4,"roots_walked":2,"files_walked":218,"truncated":false,"elapsed_ms":142}
```

`host_root` is the killer field — it names which machine's mount the hit came
from, closing the "agent didn't think to check the other host" gap. Ordering
is newest-first: `(timestamp DESC, session_id ASC, line_number ASC, file_path
ASC)`, with `session_id` and `file_path` compared bytewise on the strings as
emitted (not path component by path component, and without case folding). The
path makes the order total when one session sits under several project folders,
so `--limit` keeps the same hits on every run. `pretty` mode renders the same
data human-readably.

**`file_path` spelling.** Every walker emits `file_path` cleaned lexically,
so one root spelling gives one path, and one tie order, in all four: empty and
`.` components are dropped, `..` removes the component before it (and never
climbs above the root; a relative path keeps its leading `..`), and on Windows
every separator is `\`. A relative root stays relative, a drive letter keeps
its case, a UNC share keeps its `\\server\share` prefix, and no filesystem call
or symlink resolution is involved. This cleaning does not affect root dedup
or `--cwd` matching.

**`host_root` spelling.** Every walker emits the effective root verbatim,
preserving relative form, `.` and `..` components, trailing and doubled
separators, and the original separator characters. Root canonicalization or
trailing separator removal applies only to the root dedup key (see
[Resolution](#resolution)), not to the emitted `host_root`.

**Pretty format** (`--format pretty`, the default). Decided 2026-06-10
(previously the highlight spacing, the summary shape, and go's dropped
post-match suffix diverged per impl). Per hit, in order:

```
[<timestamp>] cwd=<slug> role=<role> session=<session_id>
  <file_path>:<line_number>
  before: <context text, truncated to 120 chars + ellipsis>
  >>> <pre>[<match>]<post> <<<
  after:  <context text>
<blank line>
```

The highlight line brackets the FIRST `match_offsets` pair with the full
snippet on both sides: exactly `  >>> `, `[`, `]`, ` <<<`. (Offsets are
always produced by re-running the matcher on the snippet, which is built
around the first match; in the never-expected empty case the snippet line
is omitted.) After the hits comes ONE human-readable summary line — never
a JSONL record:

```
<hits> hits in <sessions> sessions across <roots> roots (<files> files). truncated=<true|false> elapsed <N>ms.
```

`--count-only` suppresses hit rendering but keeps the summary line. The
truncation warning on stderr is shared verbatim across impls:
`walker: search: truncated to --limit=<N> (had <M> total); narrow with --since`.

**Tool blocks.** With `--include-tool-blocks`, an entry's searchable text
additionally includes, newline-joined in content order (decided
2026-06-10; previously rust sorted dump keys while cpp dropped non-string
inputs and unwrapped string inputs):

- `tool_use.input` — the input value's compact JSON serialization (no
  added whitespace), object key order preserved from the source. A bare
  string input keeps its JSON quotes.
- `tool_result.content` — a string contributes its raw text; an array
  contributes each `{"type":"text"}` block's `text`.

**Raw-byte pre-filter.** A walker may skip parsing a file whose bytes rule out
a match, but matching is defined on the decoded searchable text: an occurrence
spelled with JSON escapes (`\/`, `\uXXXX`), or one that spans whitespace removed
by compacting a `tool_use.input`, is still a hit.

**Snippet boundaries.** `match_offsets` and the snippet window are byte
offsets. The snippet is the byte range `[match_start − ⌊snippet_chars/2⌋,
match_end + ⌊snippet_chars/2⌋)` clamped to the text, with each end then (1)
nudged **forward to the next UTF-8 character boundary**, (2) if it was clipped
(not already at text start/end), nudged outward to the nearest ASCII whitespace
within ±20 bytes, then (3) nudged forward to a character boundary again. The
character-boundary nudge is mandatory — offsets are byte offsets, and slicing
mid-codepoint would emit invalid UTF-8 in `snippet`. The emitted `match_offsets`
are byte offsets **within the snippet** (the matcher is re-run against the
snippet text), not within the original message.

**Regex semantics (`--regex`).** Across all four implementations:

- By default, `^` and `$` match only at the start and end of the subject text
  (message or snippet), never at interior newlines.
- An explicit leading `(?m)` enables multiline mode so `^` matches at
  start-of-subject or immediately after `\n`, and `$` matches at end-of-subject
  or immediately before `\n`.
- Alternation (`|`) scopes anchors to their branch (for example,
  `^answer|needle` anchors only `answer` and `answer|needle$` anchors only
  `needle`), and matching continues across all non-overlapping hits.
- Escaped `\^` and `\$` match literal `^` and `$`.

Cross-implementation boundary: leading `(?m)` is the portable multiline form
(mid-pattern or scoped inline flag groups such as `foo|(?m)^bar`, `(?m:...)`,
or `(?-m)` are rejected with exit 2 in C++ and Zig). Rust and Go use RE2; C++
uses ECMAScript `std::regex` (compiled with `_REGEX_LEGACY_MULTILINE_MODE=0` on
MSVC 14.50+ and `std::regex::multiline` when leading `(?m)` is present, where
ECMAScript multiline mode on MSVC also treats `\r` as a line terminator; the
Visual Studio 2022 STL has no such flag, so `cpp/regex_anchors.hpp` reproduces
both anchor modes there); Zig implements a minimal matcher supporting `^`/`$`,
top-level `|`, leading `(?m)`, character classes, escapes, and `*`/`+`/`?`, while
rejecting grouping `(...)`, bounded repetition `{m,n}`, quantified anchors, and
lookaround/backreferences with exit 2.

Errors (exit 2, stderr diagnostic): empty pattern (`pattern must be
non-empty`), unparseable regex (`bad regex: <why>`), unparseable
`--since`/`--until` (`bad time: ...`), unreadable `--cwd` (`--cwd: ...`).
Malformed JSONL lines are skipped, never a panic.

Decided constraints: substring matching treats newlines as whitespace and
`--regex` follows the portable anchor, alternation, and leading `(?m)` rules
above across all four impls (no lookaround/backreferences). No on-disk index,
no semantic search, no mutation.

## Session-search CLI

`search/session_search.py` is a stdlib-only Python 3.9+ CLI exposing
provider-neutral historical recall. The installed `agent-walker-search` command
searches Claude Code, Codex, Qwen Code, Kimi Code, and OpenCode by default, normalizes each hit with a
`provider` field, and sorts the merged result newest-first. Callers scope it
with `--providers` followed by one or more of `claude`, `codex`, `qwen`, `kimi`, or `opencode`.

This aggregation boundary is search-only. Cost, events, beacons, active-session
tracking, and every native bare-flag invocation remain Claude-specific.

- **Binary discovery** (first hit wins): `$AGENT_WALKER_BINARY`,
  `~/.claude/walker[.exe]`, `~/.local/bin/agent-walker[.exe]`, then `PATH`.
- **Claude provider:** subprocesses `walker search ... --format jsonl`, retaining
  native multi-root and mounted-host behavior.
- **Codex provider:** runs the same native search with
  `--transcript-format codex`, so its pre-discovery selection happens before
  per-provider limits and counts.
- **Qwen provider:** runs native search with `--transcript-format qwen-code`,
  using the Qwen discovery and prose-only contract above.
- **Kimi provider:** runs native search with `--transcript-format kimi-code`,
  using the Kimi discovery, prose-only extraction, and optional session metadata
  contract above.
- **OpenCode provider:** opens `~/.local/share/opencode/opencode.db` read-only,
  validates legacy `session` / `message` / `part` and V2
  `session_v2` / `session_message` schemas, searches prose and optional tool
  input/output, and reads the live WAL through SQLite. V2 user text comes from
  `data.text`; assistant text and tools come from `data.content`. Tool output
  includes text blocks in `state.content`. Mixed stores use V2 messages for
  session IDs present in both schemas; V2-only stores are available. V2 provenance
  uses the message rowid and block ID, or `message_id:block_index` when no block
  ID exists. Incomplete schemas and unsupported V2 message shapes raise a
  compatibility error rather than returning incomplete history. Non-chat rows,
  reasoning, and non-text attachments are not searched. Override discovery with
  `AGENT_WALKER_OPENCODE_DB` or `--opencode-db`. Literal matching is supported.
  Regex queries report this provider unavailable until a linear-time
  RE2-compatible matcher is available; they never fall back to Python's
  backtracking regex engine.
- **Flags:** `--query` (required), `--providers`, `--regex`,
  `--case-sensitive`, `--role`, `--since`, `--until`, `--cwd`,
  `--context-turns`, `--limit`, `--count-only`, `--include-tool-blocks`,
  `--opencode-db`, and `--json`. Defaults match the provider `SearchOptions`:
  role `both`, one context turn, limit 50, and all providers.
- **`--cwd`:** a real path, read by the native contract above. The wrapper
  validates it before any provider runs and forwards the original spelling to
  the native walker. OpenCode compares each session's `directory` (legacy and
  V2) with the same exact-equality rules; a filter that matches no recorded
  session directory (including sessions without searchable text) adds a note.
- **Output:** `--json` emits `{hits, summary, note}` with per-provider summaries
  under `summary.providers`. Without `--json`, the CLI prints each hit's
  provider, session, timestamp, and snippet, followed by hit and session counts,
  truncation state when true, and any note.
- **Errors:** argument parsing failures exit 2. An unreadable `--cwd` exits 1
  before any provider runs, even if another provider would be unavailable or
  empty. If every selected provider
  fails, the CLI prints the combined error to stderr and exits 1. A non-zero
  walker exit includes walker stderr in the provider error when available.
  If the 120 s subprocess hang guard expires, the provider error reports the
  timeout and its possible causes (an archive walk that is too large or an
  unreachable root) and suggests narrowing the walk with `--since`.
  If another provider succeeds, the failed provider is
  marked unavailable in `summary.providers` and its error is included in `note`.
  A successful walker's truncation hint is also passed through as `note`.
- **Installation:** `install.sh` and `install.bat` copy the CLI, its OpenCode
  provider, and its process wrapper into `~/.local/bin`. POSIX copies
  `agent-walker-search.py` and writes an executable `agent-walker-search`
  launcher; Windows installs `agent-walker-search.py`, an
  `agent-walker-search.bat` launcher, and an extensionless
  `agent-walker-search` Git Bash shim. The agent-facing skill lives at
  `skills/session-search/SKILL.md`.

## Conformance fixtures

`shared/corpus/<NN>-<name>/<sid>.jsonl` (and optional `<NN>-<name>/subagents/`)
plus `shared/corpus/expected.json` mapping fixture name → expected
output for cost mode. Beacon fixtures live under
`shared/corpus/beacons/<scenario>/<sid>.jsonl` with sibling
`expected_latest.json` and `expected_history.json`. Search fixtures live under
`shared/corpus/search/<scenario>/` with sibling `expected.json`; the harness
structurally compares the JSONL hit/summary records, ignoring `elapsed_ms` and
`files_walked` (they vary per run). The harness
invokes each binary against the corpus and asserts agreement to
±$0.01 for cost and ±0.001 for `bias_factor`.

Pace-hourly fixtures live under `shared/corpus/pace_hourly/<scenario>/` with a
sibling `expected.json`; the harness compares each `hourly` bucket to within
0.01 and ignores `elapsed_ms`, `files_walked` and `groups`. Scenarios cover the
bucket boundaries, the bucket limit, dedup, the in-group walk order, the
id-marking order, line shapes, model carry-forward, Antigravity directories,
model selection and step ids, the `--pool` filter, multi-root and empty roots.
Price fixtures cover every row of the Pricing table.

The default Antigravity root is checked against a scratch home built at run
time (`shared/conformance_antigravity_root.py`).

Archive fixtures live under `shared/corpus/cost_archive/<scenario>/` and
`shared/corpus/search_archive/<scenario>/`. Each scenario holds a `live/`
subtree (passed as `--projects-root`) and an `archive/` subtree (passed as
`--archive-root`), plus a sibling `expected.json`. The `.jsonl.zst` files are
committed binaries written by `shared/generate_corpus.py` and
`shared/generate_search_corpus.py` using the Python `zstandard` module at
compression level 10 (replica's `ZSTD_LEVEL`).

## Versioning

Each binary supports `--version` printing `<lang>/<version>` (e.g.
`rust/0.1.0`). Future ABI changes bump a `spec_version` field in the
output JSON.
