---
name: session-search
description: Use when the user refers to an earlier conversation, asks what was decided before, or wants to find a past agent session.
---

# Session search

Use `agent-walker-search` to recall historical Claude Code, Codex, Qwen Code, Kimi Code, and OpenCode sessions. Always request `--json` when another agent will consume the result.

Search all providers for a decision:

```bash
agent-walker-search --query "what we decided about cache invalidation" --limit 10 --json
```

Scope recall to Claude Code and Codex, with two neighboring messages of context:

```bash
agent-walker-search --query "migration rollback" --providers claude codex --context-turns 2 --limit 5 --json
```

Use `--regex` for an RE2 pattern, `--case-sensitive` for exact case, `--role user|assistant|both` to select speakers, and `--since` or `--until` for RFC3339 or relative time bounds such as `7d` or `12h`. Use `--count-only` to count matches without returning hits.

The JSON result contains `hits`, `summary`, and `note`. Each hit retains its provider and source provenance. Per-provider availability and errors live under `summary.providers`; inspect them before treating an empty result as evidence that a conversation did not happen.

Narrow to one project with `--cwd <path>`, a real directory path compared exactly with each session's recorded working directory. Spell it however is natural: `C:\Dev\me\proj`, `C:/Dev/me/proj` and `c:\dev\me\proj` select the same sessions (Windows paths ignore case and separator style on every host), `/home/me/proj` is case-sensitive, the Git Bash form `/c/Dev/me/proj` also reads as a Windows drive path, and a relative path such as `.` resolves against the current directory. A Claude project folder name such as `C--Dev-me-proj` is not a path and matches nothing. The value must be a path: an empty value, `C:` or a backslash-rooted path with no drive fails with an error naming `--cwd`. A well-formed path that matches no recorded session succeeds with zero hits and a `note` saying so:

```bash
agent-walker-search --query "migration rollback" --cwd "C:\Dev\me\proj" --json
agent-walker-search --query "migration rollback" --cwd . --json
```

Select `--providers qwen` for Qwen Code prose under `~/.qwen/projects/*/chats/*.jsonl`, or `--providers kimi` for Kimi Code prose under `~/.kimi-code` (`session_index.jsonl` and `sessions/*/session_*/agents/*/wire.jsonl`); reasoning, tool payloads, injected context, and attachments are excluded even with tool inclusion.

OpenCode supports literal substring search. For regex queries, Claude Code, Codex, Qwen, and Kimi continue normally while OpenCode is reported unavailable. Use `AGENT_WALKER_OPENCODE_DB` or `--opencode-db` to override OpenCode database discovery.

This command is for historical recall only. Do not use it for statusline costs, events, progress beacons, or active-session state.
