# agent-walker (formerly claude-walker)

Fast native walking for Claude Code statusline data, plus provider-neutral
historical session search. The native walker is implemented side-by-side in
**Rust**, **C++**, **Zig**, and **Go** as a language comparison.

## What it does

Walks `~/.claude/projects/**/*.jsonl` (parent transcripts + their
`subagents/agent-*.jsonl` siblings), filters to a time range, dedupes
assistant turns by `message.id`, and prices each turn against the canonical
per-MTok rate table (Anthropic models plus the Gemini rows used by Antigravity
turns, whose transcripts live at `<root>/<id>/.system_generated/logs/transcript.jsonl`).
An Antigravity turn that names no model takes the one chosen by the latest
model-selection settings line earlier in its transcript; with no such line it
has no model to price or pool by.
Emits two dollar totals on stdout. The `pace-hourly` subcommand emits the same
spend as hourly buckets since a window start, for the weekly pace needle.

The `agent-walker-search` CLI is broader: it searches Claude Code JSONLs, Codex
rollouts, Qwen Code chat JSONLs, Kimi Code wire JSONLs, and OpenCode's SQLite session store by default, labels every hit by
provider, and merges results newest-first. This aggregation is intentionally
limited to historical recall. OpenCode sessions do not enter Claude statusline
costs, events, progress beacons, or active-session calculations.

```bash
agent-walker-search --query "cache decision" --providers claude codex --limit 10 --json
```

The structured result contains `hits`, `summary`, and `note`. See
[`SPEC.md`](SPEC.md) for every flag and the output contract.

`--cwd` takes a real project path (`C:\Dev\app`, `C:/Dev/app`, `/home/me/app`,
`/c/Dev/app` or a relative path) and matches each session's recorded working
directory by the path's own syntax on every host; an unreadable value is an
error, and a well-formed path that matches nothing succeeds with a `note`.

OpenCode discovery uses `~/.local/share/opencode/opencode.db`. Override it with
the CLI's `--opencode-db` flag or `AGENT_WALKER_OPENCODE_DB`. The provider
opens SQLite read-only and validates legacy `session` / `message` / `part`
and V2 `session_v2` / `session_message` columns. Both schemas are searched when
present, preferring V2 for duplicate session IDs. See [`docs/provider-roadmap.md`](docs/provider-roadmap.md)
for the Pi, Hermes, and Agy aggregation phases.

OpenCode search currently supports literal substring matching. With `--regex`,
the CLI still searches Claude, Codex, Qwen, and Kimi with the native engine and reports
OpenCode as unavailable rather than substituting Python's potentially
backtracking regex engine.

The walker reads a configurable set of project roots (default
`~/.claude/projects` plus any extras listed in `~/.claude/walker-roots.json`;
cost, events and pace-hourly also read the Antigravity brain folder, see below).
Search also includes `$CODEX_HOME/sessions` when `CODEX_HOME` is non-empty (otherwise
`~/.codex/sessions`) and accepts tagged Codex
roots in that config, so the same subscription used from multiple machines can
be aggregated by the host that has filesystem access to all of them. See
"Multi-host setup" below and the `## Roots` section in [`SPEC.md`](SPEC.md).

Antigravity writes its transcripts to
`~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript.jsonl`.
The brain folder is a default root, so `cost`, `events` and `pace-hourly` count
those turns with no root flags. An explicit `--projects-root` leaves it out;
add it back with `--extra-projects-root ~/.gemini/antigravity/brain` or a
`walker-roots.json` entry.

Native search accepts `--transcript-format claude-code|codex|qwen-code|kimi-code` to select a provider
before discovery, counts, and limits. Codex search supports current
`response_item` messages and legacy `event_msg` conversation records; system and
developer messages and `item_completed` mirrors are ignored. The search CLI
selects each native format explicitly so its provider labels match the source.

Qwen historical search defaults to `~/.qwen/projects/<slug>/chats/<session>.jsonl`.
It reads ordered `message.parts[].text`, maps assistant `role: model` to
`assistant`, and excludes `thought: true` parts. System/tool-result records,
function calls/responses and attachments are not searched, even with tool
inclusion enabled. Qwen does not enter cost, event or beacon calculations.
An explicit `--projects-root` suppresses implicit Qwen, Kimi, and Codex roots; add
mounted Qwen projects with `{"path": "/mnt/archive/.qwen/projects", "format": "qwen-code"}`
or Kimi roots with `{"path": "/mnt/archive/.kimi-code", "format": "kimi-code"}`
in `walker-roots.json` instead.

Kimi Code historical search defaults to `~/.kimi-code`, discovering sessions from
`session_index.jsonl` unioned with the bounded fallback layout
`sessions/*/session_*/agents/*/wire.jsonl` (deduplicated by canonical wire path).
It reads user prose from `context.append_message` (`origin` absent or
`origin.kind: user`) and assistant prose from `context.append_loop_event`
(`event.type: content.part`, `part.type: text`), surfacing optional `state.json`
metadata (`session_title`, `session_created_at`, `session_updated_at`) and
working directory (`cwd`, legacy `workDir`, or index `workDir`). Prompt mirrors,
reasoning (`think`), injected context, tool payloads, system profiles, and logs
are excluded even with tool/queue flags. Kimi does not enter cost, event, pace,
or beacon calculations.

```bash
agent-walker search "cache decision" --transcript-format qwen-code --format jsonl
agent-walker search "cache decision" --transcript-format kimi-code --format jsonl
agent-walker-search --query "cache decision" --providers qwen kimi --json
```

Drop-in optional speedup for [schoen-claude-status](https://github.com/mtschoen/schoen-claude-status)
(the Python statusline does this in ~250ms with an `orjson` +
`ProcessPoolExecutor` walk; the goal here is **30-80ms**).

## Multi-host setup

The sliding-window pace projection only works correctly if the walker
sees every transcript billed to the subscription. When the same plan is
used from two machines, neither machine's `~/.claude/projects` is a
complete picture on its own.

Make the other machine's transcripts reachable via the filesystem
(SMB/NFS mount, sync, whatever), then point the walker at the mounted
path via `~/.claude/walker-roots.json`:

```json
{
  "extra_roots": [
    "/mnt/other-host/Users/mtsch/.claude/projects",
    {
      "path": "/mnt/other-host/Users/mtsch/.codex/sessions",
      "format": "codex"
    }
  ]
}
```

The file is per-host and lives outside any synced memory — chonkers'
config points at llamabox's mount, llamabox's config points at chonkers'.

**Latency caveat.** Walking JSONLs over a remote mount is slower than
the local case. On a representative Windows-→-Linux SMB mount the
cost-mode walk goes from ~200ms (local-only) to ~3s (with the SMB extra
root). The statusline pace cache (15s TTL) absorbs the cost so the user
sees one slow render per cache window, but if the remote host is asleep
or the mount times out, the walker still exits 0 with primary-only
totals — it never blocks the caller indefinitely.

## Why four languages

The work is small, well-defined, CPU-bound, parallelizable, and
performance-sensitive — a tight benchmark for "what does it actually feel
like to ship a fast CLI in $LANG." Comparison axes are tracked in
[`RESULTS.md`](RESULTS.md): runtime, binary size, lines of code, build
time, distribution friction.

## Layout

```
shared/
  corpus/        JSONL fixtures with expected outputs (the ground truth)
  conformance.py runs each binary, asserts ±$0.01 agreement
  bench.py       times each binary on a fixed synthetic corpus (or --live)
rust/            cargo, simd-json or sonic-rs
go/              go modules, encoding/json or sonic-go
cpp/             cmake, simdjson
zig/             build.zig, std.json or hand-rolled
```

See [`SPEC.md`](SPEC.md) for the CLI contract every implementation must
honor and the correctness rules they all share.

## Status

The C++ walker is the installed production binary; Rust, Go, and Zig remain
conformance-tested comparison implementations. Native cost, event, beacon, and
search modes are implemented across all four. The search CLI adds
provider-neutral historical recall for Claude Code, Codex, Qwen Code, Kimi Code, and OpenCode;
remaining providers are tracked in [`docs/provider-roadmap.md`](docs/provider-roadmap.md).
