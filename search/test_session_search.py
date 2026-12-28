"""Tests for the session-search CLI and provider result shaping.

Run from the repo root:
    python -m pytest search/test_session_search.py

Native binary calls are faked, so the suite needs neither a compiled walker nor
live sessions. The process boundary returns process_safe.ProcessResult and
raises process_safe.ProcessTimeout, matching the production wrapper's contract.
"""

import io
import json
import sqlite3
import sys
from pathlib import Path

import pytest

import session_search
from process_safe import ProcessResult, ProcessTimeout


_REAL_RESOLVER = session_search._resolve_binary


def _fake_result(returncode=0, stdout="", stderr=""):
    return ProcessResult(returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.fixture(autouse=True)
def _stub_binary(monkeypatch):
    monkeypatch.setattr(session_search, "_resolve_binary", lambda: Path("walker"))


def test_real_binary_discovery_rejects_retired_names_and_finds_canonical(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(session_search, "_resolve_binary", _REAL_RESOLVER)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))
    retired_override = tmp_path / "retired-override"
    retired_override.write_text("retired", encoding="utf-8")
    alias = tmp_path / ".local" / "bin" / "claude-walker"
    alias.parent.mkdir(parents=True)
    alias.write_text("retired", encoding="utf-8")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "claude-walker").write_text("retired", encoding="utf-8")
    monkeypatch.setattr(
        session_search.shutil,
        "which",
        lambda name: str(alias) if name == "claude-walker" else None,
    )
    monkeypatch.delenv("AGENT_WALKER_BINARY", raising=False)
    monkeypatch.setenv("CLAUDE_WALKER_BINARY", str(retired_override))

    with pytest.raises(RuntimeError, match="agent-walker binary not found"):
        _REAL_RESOLVER()

    canonical = alias.with_name("agent-walker")
    canonical.write_text("canonical", encoding="utf-8")
    assert _REAL_RESOLVER() == canonical


def test_stdout_none_raises_runtimeerror_not_attributeerror(monkeypatch):
    # The original bug: stdout came back None on a clean exit and the shim
    # did completed.stdout.splitlines() -> AttributeError. Must now raise a
    # descriptive RuntimeError instead.
    monkeypatch.setattr(
        session_search,
        "run_captured",
        lambda *a, **k: _fake_result(0, None, "trunc hint"),
    )
    with pytest.raises(RuntimeError) as excinfo:
        session_search._run_search(["anything"])
    assert "no output" in str(excinfo.value).lower()
    assert "trunc hint" in str(excinfo.value)


def test_empty_stdout_on_clean_exit_raises(monkeypatch):
    monkeypatch.setattr(
        session_search, "run_captured", lambda *a, **k: _fake_result(0, "   \n", "")
    )
    with pytest.raises(RuntimeError):
        session_search._run_search(["anything"])


def test_parses_hits_and_summary(monkeypatch):
    stdout = (
        '{"type": "hit", "session_id": "s1", "snippet": "found it"}\n'
        '{"type": "summary", "hits": 1, "truncated": false}\n'
    )
    monkeypatch.setattr(
        session_search,
        "run_captured",
        lambda *a, **k: _fake_result(0, stdout, "narrow with --since"),
    )
    result = session_search._run_search(["pattern"])
    assert len(result["hits"]) == 1
    assert result["hits"][0]["snippet"] == "found it"
    assert result["summary"]["hits"] == 1
    assert result["note"] == "narrow with --since"


def test_nonzero_exit_raises_with_stderr(monkeypatch):
    monkeypatch.setattr(
        session_search, "run_captured", lambda *a, **k: _fake_result(2, "", "bad regex")
    )
    with pytest.raises(RuntimeError) as excinfo:
        session_search._run_search(["("])
    assert "exit 2" in str(excinfo.value)
    assert "bad regex" in str(excinfo.value)


def test_no_hits_still_succeeds_via_summary_line(monkeypatch):
    # A real "zero matches" run still emits a summary line, so it must NOT be
    # treated as the empty-stdout failure case.
    monkeypatch.setattr(
        session_search,
        "run_captured",
        lambda *a, **k: _fake_result(0, '{"type": "summary", "hits": 0}\n', ""),
    )
    result = session_search._run_search(["pattern"])
    assert result["hits"] == []
    assert result["summary"]["hits"] == 0
    assert result["note"] is None


def test_timeout_raises_runtimeerror_not_process_timeout(monkeypatch):
    # process_safe.run_captured raises ProcessTimeout (not
    # subprocess.TimeoutExpired) when the walker binary wedges past
    # SUBPROCESS_TIMEOUT_SECONDS; _run_search must translate it into the CLI's
    # RuntimeError contract rather than leaking a process_safe-specific type.
    def _raise_timeout(command, *, timeout, **kwargs):
        assert timeout == 120
        raise ProcessTimeout(command, timeout)

    monkeypatch.setattr(session_search, "run_captured", _raise_timeout)
    with pytest.raises(RuntimeError) as excinfo:
        session_search._run_search(["anything"])
    message = str(excinfo.value)
    assert f"timed out after {session_search.SUBPROCESS_TIMEOUT_SECONDS}s" in message
    assert "archive" in message
    assert "--since" in message
    assert "unreachable" in message


def test_agent_search_merges_and_sorts_providers(monkeypatch):
    native_formats = []

    def search_native(arguments):
        format_value = arguments[arguments.index("--transcript-format") + 1]
        native_formats.append(format_value)
        return {
            "hits": [
                {
                    "session_id": format_value,
                    "timestamp": (
                        "2024-01-01T00:00:00Z"
                        if format_value == "claude-code"
                        else "2024-06-01T00:00:00Z"
                    ),
                    "line_number": 1,
                }
            ],
            "summary": {
                "hits": 1,
                "sessions_matched": 1,
                "roots_walked": 1,
                "files_walked": 2,
                "truncated": False,
            },
            "note": None,
        }

    monkeypatch.setattr(
        session_search,
        "_run_search",
        search_native,
    )
    monkeypatch.setattr(
        session_search,
        "search_opencode",
        lambda options: {
            "hits": [
                {
                    "provider": "opencode",
                    "session_id": "oc",
                    "timestamp": "2025-01-01T00:00:00Z",
                    "line_number": 2,
                }
            ],
            "summary": {
                "hits": 1,
                "sessions_matched": 1,
                "roots_walked": 1,
                "files_walked": 1,
                "truncated": False,
            },
            "note": None,
        },
    )
    result = session_search._run_agent_search(
        session_search.SearchOptions(pattern="needle"), None
    )
    assert native_formats == ["claude-code", "codex", "qwen-code", "kimi-code"]
    assert [hit["provider"] for hit in result["hits"]] == [
        "opencode",
        "codex",
        "kimi",
        "qwen",
        "claude",
    ]
    assert result["summary"]["hits"] == 5
    assert set(result["summary"]["providers"]) == {
        "claude",
        "codex",
        "qwen",
        "kimi",
        "opencode",
    }


def test_agent_search_degrades_when_one_provider_fails(monkeypatch):
    monkeypatch.setattr(
        session_search,
        "_run_search",
        lambda arguments: (_ for _ in ()).throw(RuntimeError("binary missing")),
    )
    monkeypatch.setattr(
        session_search,
        "search_opencode",
        lambda options: {
            "hits": [],
            "summary": {
                "hits": 0,
                "sessions_matched": 0,
                "roots_walked": 1,
                "files_walked": 1,
                "truncated": False,
            },
            "note": None,
        },
    )
    result = session_search._run_agent_search(
        session_search.SearchOptions(pattern="needle"), None
    )
    assert result["hits"] == []
    assert "claude: binary missing" in result["note"]
    assert "codex: binary missing" in result["note"]
    assert "qwen: binary missing" in result["note"]
    assert "kimi: binary missing" in result["note"]
    assert result["summary"]["providers"]["claude"]["available"] is False
    assert result["summary"]["providers"]["claude"]["error"] == "binary missing"
    assert result["summary"]["providers"]["codex"]["available"] is False
    assert result["summary"]["providers"]["kimi"]["available"] is False


def test_agent_search_raises_when_every_provider_fails(monkeypatch):
    def fail_native(arguments):
        source = arguments[arguments.index("--transcript-format") + 1]
        provider = "claude" if source == "claude-code" else source
        raise RuntimeError(f"{provider} failed")

    monkeypatch.setattr(
        session_search,
        "_run_search",
        fail_native,
    )
    monkeypatch.setattr(
        session_search,
        "search_opencode",
        lambda options: (_ for _ in ()).throw(
            session_search.OpenCodeSearchError("opencode failed")
        ),
    )
    with pytest.raises(
        RuntimeError,
        match="all selected.*claude failed.*codex failed.*kimi-code failed.*opencode failed",
    ):
        session_search._run_agent_search(
            session_search.SearchOptions(pattern="needle"), None
        )


def test_agent_search_rejects_unknown_or_empty_providers():
    options = session_search.SearchOptions(pattern="needle")
    with pytest.raises(ValueError, match="unknown"):
        session_search._run_agent_search(options, ["pi"])
    with pytest.raises(ValueError, match="empty"):
        session_search._run_agent_search(options, [])


def test_search_argument_builder_maps_every_option():
    options = session_search.SearchOptions(
        pattern="needle",
        regex=True,
        case_sensitive=True,
        role="user",
        since="7d",
        until="1h",
        cwd="project",
        context_turns=2,
        limit=3,
        count_only=True,
        include_tool_blocks=True,
    )
    assert session_search._search_arguments(options) == [
        "needle",
        "--regex",
        "--case-sensitive",
        "--role",
        "user",
        "--since",
        "7d",
        "--until",
        "1h",
        "--cwd",
        "project",
        "--context",
        "2",
        "--limit",
        "3",
        "--count-only",
        "--include-tool-blocks",
    ]
    assert session_search._search_arguments(options, "codex")[-2:] == [
        "--transcript-format",
        "codex",
    ]


def test_merge_count_only_and_global_truncation():
    result = session_search._merge_provider_results(
        {
            "claude": {
                "hits": [
                    {"timestamp": "bad-time", "session_id": "a", "line_number": 1},
                    {
                        "timestamp": "2025-01-01T00:00:00Z",
                        "session_id": "b",
                        "line_number": 2,
                    },
                ],
                "summary": {"hits": 7, "sessions_matched": 2, "truncated": False},
                "note": "note",
            },
        },
        limit=1,
        count_only=True,
        elapsed_ms=4,
    )
    assert result["hits"] == []
    assert result["summary"]["hits"] == 7
    assert result["summary"]["truncated"] is True
    assert result["note"] == "claude: note"


@pytest.mark.parametrize(
    "provider, format_value",
    [("codex", "codex"), ("qwen", "qwen-code"), ("kimi", "kimi-code")],
)
def test_agent_search_applies_global_limit_after_native_source_selection(
    monkeypatch, provider, format_value
):
    calls = []

    def search_native(arguments):
        source = arguments[arguments.index("--transcript-format") + 1]
        calls.append(arguments)
        hit = {
            "session_id": source,
            "timestamp": (
                "2024-01-01T00:00:00Z"
                if source == "claude-code"
                else "2025-01-01T00:00:00Z"
            ),
            "line_number": 1,
        }
        if source == "kimi-code":
            hit["session_title"] = "Kimi Title"
            hit["session_created_at"] = "2025-01-01T00:00:00.000Z"
            hit["session_updated_at"] = "2025-01-01T00:01:00.000Z"
        return {
            "hits": [hit],
            "summary": {"hits": 1, "sessions_matched": 1, "truncated": True},
            "note": None,
        }

    monkeypatch.setattr(session_search, "_run_search", search_native)
    result = session_search._run_agent_search(
        session_search.SearchOptions(pattern="needle", limit=1), ["claude", provider]
    )
    assert [call[call.index("--transcript-format") + 1] for call in calls] == [
        "claude-code",
        format_value,
    ]
    assert all(call[call.index("--limit") + 1] == "1" for call in calls)
    assert [hit["provider"] for hit in result["hits"]] == [provider]
    if provider == "kimi":
        assert result["hits"][0]["session_title"] == "Kimi Title"
        assert result["hits"][0]["session_created_at"] == "2025-01-01T00:00:00.000Z"
        assert result["hits"][0]["session_updated_at"] == "2025-01-01T00:01:00.000Z"
    assert set(result["summary"]["providers"]) == {"claude", provider}
    assert result["summary"]["truncated"] is True


@pytest.mark.parametrize(
    "providers", [["claude", "codex"], ["claude", "qwen"], ["claude", "kimi"]]
)
def test_agent_search_count_only_sums_separate_native_sources(monkeypatch, providers):
    calls = []

    def search_native(arguments):
        calls.append(arguments)
        return {
            "hits": [],
            "summary": {"hits": 7, "sessions_matched": 2, "truncated": False},
            "note": None,
        }

    monkeypatch.setattr(session_search, "_run_search", search_native)
    result = session_search._run_agent_search(
        session_search.SearchOptions(pattern="needle", count_only=True),
        providers,
    )
    assert len(calls) == 2
    assert all("--count-only" in call for call in calls)
    assert result["hits"] == []
    assert result["summary"]["hits"] == 14
    assert result["summary"]["sessions_matched"] == 4


def test_agent_search_validates_numeric_options():
    with pytest.raises(ValueError, match="limit"):
        session_search._run_agent_search(
            session_search.SearchOptions(pattern="x", limit=0), ["opencode"]
        )
    with pytest.raises(ValueError, match="context_turns"):
        session_search._run_agent_search(
            session_search.SearchOptions(pattern="x", context_turns=-1), ["opencode"]
        )


@pytest.mark.parametrize(
    "provider, format_value",
    [
        ("claude", "claude-code"),
        ("codex", "codex"),
        ("qwen", "qwen-code"),
        ("kimi", "kimi-code"),
        ("opencode", "opencode"),
    ],
)
def test_agent_search_honors_single_provider_selection(
    monkeypatch, provider, format_value
):
    calls = []
    monkeypatch.setattr(
        session_search,
        "_run_search",
        lambda arguments: (
            calls.append(arguments[arguments.index("--transcript-format") + 1])
            or {
                "hits": [],
                "summary": {},
                "note": None,
            }
        ),
    )
    monkeypatch.setattr(
        session_search,
        "search_opencode",
        lambda options: (
            calls.append("opencode")
            or {
                "hits": [],
                "summary": {},
                "note": None,
            }
        ),
    )
    options = session_search.SearchOptions(pattern="x")
    result = session_search._run_agent_search(options, [provider])
    assert calls == [format_value]
    assert set(result["summary"]["providers"]) == {provider}


def _legacy_console(monkeypatch):
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp1252", errors="strict")
    monkeypatch.setattr(sys, "stdout", stream)
    return raw


def test_cli_json_maps_every_flag_and_returns_provider_result(monkeypatch):
    raw = _legacy_console(monkeypatch)
    captured = {}
    payload = {
        "hits": [
            {"provider": "claude", "session_id": "session-1", "snippet": "日本語 🎉"}
        ],
        "summary": {"type": "summary", "hits": 1},
        "note": None,
    }

    def fake_search(options, providers):
        captured["options"] = options
        captured["providers"] = providers
        return payload

    monkeypatch.setattr(session_search, "_run_agent_search", fake_search)
    exit_code = session_search.main(
        [
            "--query",
            "find me",
            "--providers",
            "claude",
            "opencode",
            "--regex",
            "--case-sensitive",
            "--role",
            "user",
            "--since",
            "7d",
            "--until",
            "1h",
            "--cwd",
            "project",
            "--context-turns",
            "2",
            "--limit",
            "3",
            "--count-only",
            "--include-tool-blocks",
            "--opencode-db",
            "db.sqlite",
            "--json",
        ]
    )

    assert exit_code == 0
    assert json.loads(raw.getvalue().decode("utf-8")) == payload
    assert captured["providers"] == ["claude", "opencode"]
    assert captured["options"] == session_search.SearchOptions(
        pattern="find me",
        regex=True,
        case_sensitive=True,
        role="user",
        since="7d",
        until="1h",
        cwd="project",
        context_turns=2,
        limit=3,
        count_only=True,
        include_tool_blocks=True,
        db_path="db.sqlite",
    )


def test_cli_defaults_to_human_output(monkeypatch):
    raw = _legacy_console(monkeypatch)
    captured = {}

    def fake_search(options, providers):
        captured["options"] = options
        captured["providers"] = providers
        return {
            "hits": [
                {
                    "provider": "claude",
                    "session_id": "session-1",
                    "timestamp": "2025-01-01T00:00:00Z",
                    "snippet": "the decision 日本語 🎉",
                }
            ],
            "summary": {"hits": 1, "sessions_matched": 1, "truncated": False},
            "note": "narrow the search",
        }

    monkeypatch.setattr(session_search, "_run_agent_search", fake_search)
    assert session_search.main(["--query", "decision"]) == 0

    output = raw.getvalue().decode("utf-8")
    assert "claude session-1 2025-01-01T00:00:00Z" in output
    assert "the decision 日本語 🎉" in output
    assert "hits: 1" in output
    assert "sessions_matched: 1" in output
    assert "note: narrow the search" in output
    assert captured == {
        "options": session_search.SearchOptions(pattern="decision"),
        "providers": None,
    }


def test_cli_reports_search_errors_without_a_traceback(monkeypatch, capsys):
    monkeypatch.setattr(
        session_search,
        "_run_agent_search",
        lambda options, providers: (_ for _ in ()).throw(
            RuntimeError("all selected search providers failed")
        ),
    )

    assert session_search.main(["--query", "decision", "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "all selected search providers failed" in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize(
    "providers", [["claude"], ["codex"], ["qwen"], ["opencode"], None]
)
@pytest.mark.parametrize("value", ["", "C:", "\\\\server", "\\rooted"])
def test_invalid_cwd_fails_before_any_provider_runs(monkeypatch, providers, value):
    def forbidden(*arguments, **keywords):
        raise AssertionError("a provider ran for an invalid --cwd")

    monkeypatch.setattr(session_search, "_run_search", forbidden)
    monkeypatch.setattr(session_search, "search_opencode", forbidden)
    options = session_search.SearchOptions(pattern="needle", cwd=value)
    with pytest.raises(ValueError, match="--cwd"):
        session_search._run_agent_search(options, providers)


def test_invalid_cwd_is_a_command_error_even_when_the_database_is_missing(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("AGENT_WALKER_OPENCODE_DB", str(tmp_path / "missing.db"))
    exit_code = session_search.main(
        ["--query", "needle", "--cwd", "C:project", "--json"]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert captured.out == ""
    assert "--cwd" in captured.err
    assert "Traceback" not in captured.err


def test_valid_cwd_is_forwarded_verbatim_and_notes_survive_every_output(
    monkeypatch, tmp_path
):
    forwarded = []

    def fake_run_search(arguments):
        forwarded.append(arguments)
        return {
            "hits": [],
            "summary": {"type": "summary", "hits": 0, "sessions_matched": 0},
            "note": "walker: search: no transcript matching --cwd C:/Work/Proj",
        }

    monkeypatch.setattr(session_search, "_run_search", fake_run_search)
    monkeypatch.setenv("AGENT_WALKER_OPENCODE_DB", str(tmp_path / "missing.db"))
    result = session_search._run_agent_search(
        session_search.SearchOptions(pattern="needle", cwd="C:/Work/Proj"), None
    )
    assert all(
        arguments[arguments.index("--cwd") + 1] == "C:/Work/Proj"
        for arguments in forwarded
    )
    assert len(forwarded) == 4
    assert "claude: walker: search: no transcript matching --cwd" in result["note"]
    assert "note: " in session_search._format_human(result)
    assert json.loads(json.dumps(result))["note"] == result["note"]


def test_hit_order_reads_any_rfc3339_fraction_length():
    key = session_search._hit_sort_key({"timestamp": "1970-01-01T00:00:01.5Z"})
    assert key[0] == -1.5


@pytest.mark.parametrize("terminator", ["\n", "\r\n"])
def test_run_search_preserves_unicode_line_separators(monkeypatch, terminator):
    snippet = "needle one\u0085two\u2028three\u2029four"
    context = "ctx\u0085a\u2028b\u2029c"
    hit_line = json.dumps(
        {
            "type": "hit",
            "session_id": "s1",
            "snippet": snippet,
            "context_before": [{"role": "user", "text": context}],
        },
        ensure_ascii=False,
    )
    summary_line = json.dumps({"type": "summary", "hits": 1, "truncated": False})
    stdout = hit_line + terminator + summary_line + terminator
    monkeypatch.setattr(
        session_search,
        "run_captured",
        lambda *a, **k: _fake_result(0, stdout, ""),
    )
    result = session_search._run_search(["needle"])
    assert len(result["hits"]) == 1
    assert result["hits"][0]["snippet"] == snippet
    assert result["hits"][0]["context_before"][0]["text"] == context
    assert result["summary"]["hits"] == 1


@pytest.mark.parametrize(
    "bad_stdout", ['{"type": "hit", "snippet": "broken\n', '"scalar"\n', "[1, 2]\n"]
)
def test_run_search_wraps_unreadable_jsonl_as_runtime_error(monkeypatch, bad_stdout):
    monkeypatch.setattr(
        session_search,
        "run_captured",
        lambda *a, **k: _fake_result(0, bad_stdout, ""),
    )
    with pytest.raises(RuntimeError, match="JSONL record"):
        session_search._run_search(["needle"])


def test_agent_search_isolates_unreadable_provider_and_fails_when_all_unreadable(
    monkeypatch, capsys
):
    def fake_run_captured(command, **kwargs):
        fmt = command[command.index("--transcript-format") + 1]
        if fmt == "claude-code":
            return _fake_result(0, '{"type": "hit", "snippet": "unterminated\n', "")
        stdout = (
            json.dumps(
                {
                    "type": "hit",
                    "session_id": "codex-1",
                    "timestamp": "2026-05-10T12:00:00Z",
                    "line_number": 1,
                    "snippet": "healthy needle",
                }
            )
            + "\n"
            + json.dumps({"type": "summary", "hits": 1, "sessions_matched": 1})
            + "\n"
        )
        return _fake_result(0, stdout, "")

    monkeypatch.setattr(session_search, "run_captured", fake_run_captured)
    result = session_search._run_agent_search(
        session_search.SearchOptions(pattern="needle"), ["claude", "codex"]
    )
    assert [hit["provider"] for hit in result["hits"]] == ["codex"]
    assert result["hits"][0]["snippet"] == "healthy needle"
    assert result["summary"]["providers"]["codex"]["available"] is True
    assert result["summary"]["providers"]["claude"]["available"] is False
    assert (
        "unreadable JSONL record" in result["summary"]["providers"]["claude"]["error"]
    )
    assert "claude:" in result["note"]

    exit_code = session_search.main(
        ["--query", "needle", "--providers", "claude", "--json"]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert captured.out == ""
    assert "unreadable JSONL record" in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize("case", ["before_match", "context_after"])
@pytest.mark.parametrize("as_json", [True, False])
def test_cli_survives_opencode_lone_surrogates(monkeypatch, tmp_path, case, as_json):
    db = tmp_path / "opencode.db"
    second = r'{"type":"text","text":"cut \ud83d needle"}' if case == "before_match" else r'{"type":"text","text":"cut \ud83d"}'
    with sqlite3.connect(db) as conn:
        conn.executescript(
            "CREATE TABLE session (id TEXT, slug TEXT, directory TEXT, title TEXT);"
            "CREATE TABLE message (id TEXT, session_id TEXT, time_created INT, data TEXT);"
            "CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INT, data TEXT);"
        )
        conn.execute("INSERT INTO session VALUES ('oc1','oc','/work/a','OC')")
        conn.executemany(
            "INSERT INTO message VALUES (?,'oc1',?,?)",
            [("m1", 1_700_000_000_000, '{"role":"user"}'), ("m2", 1_700_000_001_000, '{"role":"assistant"}')],
        )
        conn.executemany(
            "INSERT INTO part VALUES (?,?,'oc1',?,?)",
            [("p1", "m1", 1_700_000_000_000, '{"type":"text","text":"normal opencode needle"}'), ("p2", "m2", 1_700_000_001_000, second)],
        )
    monkeypatch.setattr(
        session_search,
        "_run_search",
        lambda _args: {
            "hits": [{"session_id": "cl1", "timestamp": "2025-01-01T00:00:00Z", "line_number": 1, "snippet": "normal claude needle"}],
            "summary": {"hits": 1, "sessions_matched": 1, "truncated": False},
            "note": None,
        },
    )
    raw = _legacy_console(monkeypatch)
    argv = ["--query", "needle", "--providers", "claude", "opencode", "--opencode-db", str(db)] + (["--json"] if as_json else [])
    assert session_search.main(argv) == 0
    text = raw.getvalue().decode("utf-8")
    if as_json:
        payload = json.loads(text)
        snippets = [hit["snippet"] for hit in payload["hits"]]
        assert {"normal claude needle", "normal opencode needle"} <= set(snippets)
        if case == "before_match":
            assert "cut \ufffd needle" in snippets
        else:
            oc_hit = next(h for h in payload["hits"] if h["provider"] == "opencode")
            assert oc_hit["context_after"][0]["text"] == "cut \ufffd"
    else:
        assert "normal claude needle" in text and "normal opencode needle" in text
        if case == "before_match":
            assert "cut \ufffd needle" in text
