"""Tests for the read-only OpenCode SQLite search provider.

Legacy and V2 fixtures stay together to exercise the same search contract.
"""

import json
import sqlite3
import sys
from pathlib import Path

import pytest

import opencode_search
from opencode_search import (
    CwdFilterError,
    OpenCodeSearchError,
    SearchOptions,
    parse_cwd_filter,
    recorded_directory_key,
    resolve_database,
    search,
)

SHARED = Path(__file__).resolve().parent.parent / "shared"
sys.path.insert(0, str(SHARED))

from generate_search_corpus import build_opencode_database  # noqa: E402

CWD_CASES = json.loads(
    (SHARED / "corpus" / "search_cwd" / "cases.json").read_text(encoding="utf-8")
)


def _json(value):
    return json.dumps(value, separators=(",", ":"))


@pytest.fixture
def opencode_db(tmp_path: Path) -> Path:
    path = tmp_path / "opencode.db"
    connection = sqlite3.connect(path)
    connection.executescript("""
        CREATE TABLE session (
            id TEXT PRIMARY KEY, slug TEXT NOT NULL, directory TEXT NOT NULL,
            title TEXT NOT NULL
        );
        CREATE TABLE message (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL, data TEXT NOT NULL
        );
        CREATE TABLE part (
            id TEXT PRIMARY KEY, message_id TEXT NOT NULL, session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL, data TEXT NOT NULL
        );
    """)
    connection.executemany(
        "INSERT INTO session VALUES (?, ?, ?, ?)",
        [
            ("ses_old", "quiet-fox", "/work/alpha", "Alpha session"),
            ("ses_new", "bright-owl", "/work/beta", "Beta session"),
        ],
    )
    messages = [
        ("m1", "ses_old", 1_700_000_000_000, _json({"role": "user"})),
        ("m2", "ses_old", 1_700_000_001_000, _json({"role": "assistant"})),
        ("m3", "ses_new", 1_710_000_000_000, _json({"role": "user"})),
        ("m4", "ses_new", 1_710_000_001_000, _json({"role": "assistant"})),
    ]
    connection.executemany("INSERT INTO message VALUES (?, ?, ?, ?)", messages)
    parts = [
        (
            "p1",
            "m1",
            "ses_old",
            1_700_000_000_000,
            _json({"type": "text", "text": "Remember the violet lighthouse"}),
        ),
        (
            "p2",
            "m2",
            "ses_old",
            1_700_000_001_000,
            _json({"type": "text", "text": "I will remember it"}),
        ),
        (
            "p3",
            "m3",
            "ses_new",
            1_710_000_000_000,
            _json({"type": "text", "text": "VIOLET\nlighthouse appears again"}),
        ),
        (
            "p4",
            "m4",
            "ses_new",
            1_710_000_001_000,
            _json({"type": "text", "text": "No prose match here"}),
        ),
        (
            "p5",
            "m4",
            "ses_new",
            1_710_000_001_001,
            _json(
                {
                    "type": "tool",
                    "state": {
                        "input": {"query": "violet lighthouse"},
                        "output": "tool found the beacon",
                    },
                }
            ),
        ),
    ]
    connection.executemany("INSERT INTO part VALUES (?, ?, ?, ?, ?)", parts)
    connection.commit()
    connection.close()
    return path


def test_resolve_database_honors_environment(monkeypatch, opencode_db):
    monkeypatch.setenv("AGENT_WALKER_OPENCODE_DB", str(opencode_db))
    assert resolve_database() == opencode_db


def test_database_candidates_honor_xdg_then_default(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENT_WALKER_OPENCODE_DB", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(opencode_search.Path, "home", lambda: tmp_path / "home")
    assert opencode_search._database_candidates(None) == [
        tmp_path / "xdg" / "opencode" / "opencode.db",
        tmp_path / "home" / ".local" / "share" / "opencode" / "opencode.db",
    ]
    monkeypatch.delenv("XDG_DATA_HOME")
    assert opencode_search._database_candidates(None) == [
        tmp_path / "home" / ".local" / "share" / "opencode" / "opencode.db",
    ]


@pytest.fixture(
    params=["legacy", "v2", "mixed"], ids=["legacy", "v2-issue-59", "mixed-issue-59"]
)
def searchable_db(request, opencode_db):
    if request.param == "legacy":
        return opencode_db
    with sqlite3.connect(opencode_db) as connection:
        connection.executescript("""
            CREATE TABLE session_v2 AS SELECT * FROM session;
            CREATE TABLE session_message (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, type TEXT NOT NULL,
                seq INTEGER NOT NULL, time_created INTEGER NOT NULL, data TEXT NOT NULL
            );
        """)
        for identifier, session_id, timestamp, data in connection.execute(
            "SELECT * FROM message"
        ):
            role = json.loads(data)["role"]
            parts = [
                json.loads(row[0])
                for row in connection.execute(
                    "SELECT data FROM part WHERE message_id = ? ORDER BY time_created",
                    (identifier,),
                )
            ]
            content = (
                {"text": parts[0]["text"]} if role == "user" else {"content": parts}
            )
            if role == "assistant":
                for part in parts:
                    if part["type"] == "tool":
                        part["id"] = "tool-59"
                        part["state"]["content"] = [
                            {"type": "text", "text": part["state"].pop("output")}
                        ]
            connection.execute(
                "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?)",
                (identifier, session_id, role, timestamp, timestamp, _json(content)),
            )
        if request.param == "v2":
            connection.executescript(
                "DROP TABLE part; DROP TABLE message; DROP TABLE session;"
            )
        else:
            connection.execute("DELETE FROM session_v2 WHERE id = 'ses_old'")
            connection.execute(
                "DELETE FROM session_message WHERE session_id = 'ses_old'"
            )
    return opencode_db


def test_search_returns_newest_first_with_context(searchable_db):
    result = search(
        SearchOptions(
            pattern="violet lighthouse",
            db_path=str(searchable_db),
            context_turns=1,
        )
    )
    assert [hit["session_id"] for hit in result["hits"]] == ["ses_new", "ses_old"]
    newest = result["hits"][0]
    assert newest["provider"] == "opencode"
    assert newest["cwd"] == "/work/beta"
    assert newest["session_title"] == "Beta session"
    assert newest["context_after"][0]["text"] == "No prose match here"
    assert newest["match_offsets"] == [[0, 17]]
    assert result["summary"]["sessions_matched"] == 2
    assert result["summary"]["available"] is True


def test_filters_count_and_truncation(searchable_db):
    result = search(
        SearchOptions(
            pattern="remember",
            role="user",
            cwd="/work/alpha",
            db_path=str(searchable_db),
            since="2023-01-01T00:00:00Z",
            until="2024-01-01T00:00:00Z",
            context_turns=0,
            limit=1,
            count_only=True,
        )
    )
    assert result["hits"] == []
    assert result["summary"]["hits"] == 1
    assert result["summary"]["truncated"] is False


def test_case_sensitivity_and_tool_blocks(opencode_db):
    without_tools = search(SearchOptions(pattern="beacon", db_path=str(opencode_db)))
    assert without_tools["hits"] == []
    with_tools = search(
        SearchOptions(
            pattern="beacon",
            db_path=str(opencode_db),
            include_tool_blocks=True,
        )
    )
    assert len(with_tools["hits"]) == 1
    assert with_tools["hits"][0]["source_id"] == "p5"
    assert with_tools["hits"][0]["line_number"] == 5
    case_sensitive = search(
        SearchOptions(
            pattern="VIOLET lighthouse",
            case_sensitive=True,
            db_path=str(opencode_db),
        )
    )
    assert len(case_sensitive["hits"]) == 1


def test_regex_is_rejected_without_backtracking(opencode_db):
    with pytest.raises(OpenCodeSearchError, match="linear-time RE2"):
        search(
            SearchOptions(
                pattern="(a+)+$",
                regex=True,
                db_path=str(opencode_db),
            )
        )


def test_reads_committed_rows_from_live_wal(opencode_db):
    writer = sqlite3.connect(opencode_db)
    writer.execute("PRAGMA journal_mode = WAL")
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    writer.execute(
        "INSERT INTO message VALUES (?, ?, ?, ?)",
        ("m_wal", "ses_new", 1_720_000_000_000, _json({"role": "user"})),
    )
    writer.execute(
        "INSERT INTO part VALUES (?, ?, ?, ?, ?)",
        (
            "p_wal",
            "m_wal",
            "ses_new",
            1_720_000_000_000,
            _json({"type": "text", "text": "visible from the live wal"}),
        ),
    )
    writer.commit()
    try:
        result = search(SearchOptions(pattern="live wal", db_path=str(opencode_db)))
    finally:
        writer.close()
    assert [hit["source_id"] for hit in result["hits"]] == ["p_wal"]


def test_missing_database_is_reported_without_failure(tmp_path):
    result = search(
        SearchOptions(pattern="anything", db_path=str(tmp_path / "missing.db"))
    )
    assert result["summary"]["available"] is False
    assert "not found" in result["note"]


def test_schema_drift_has_actionable_error(tmp_path):
    path = tmp_path / "bad.db"
    sqlite3.connect(path).execute("CREATE TABLE session (id TEXT)").connection.close()
    with pytest.raises(OpenCodeSearchError, match="missing tables"):
        search(SearchOptions(pattern="anything", db_path=str(path)))


def test_missing_required_column_has_actionable_error(opencode_db):
    connection = sqlite3.connect(opencode_db)
    connection.execute("ALTER TABLE session RENAME TO old_session")
    connection.execute("CREATE TABLE session (id TEXT, slug TEXT, directory TEXT)")
    connection.commit()
    connection.close()
    with pytest.raises(OpenCodeSearchError, match="session is missing columns: title"):
        search(SearchOptions(pattern="anything", db_path=str(opencode_db)))


@pytest.mark.parametrize("field", ["message_data", "part_data"])
@pytest.mark.parametrize("value", [None, [], "valid JSON scalar"])
def test_valid_non_object_json_rows_are_skipped(field, value):
    row = {
        "part_rowid": 1,
        "part_id": "p_scalar",
        "message_id": "m_scalar",
        "session_id": "ses_scalar",
        "time_created": 1_730_000_000_000,
        "message_data": _json({"role": "user"}),
        "part_data": _json({"type": "text", "text": "must not crash"}),
        "directory": "/work/scalar",
        "slug": "scalar-session",
        "title": "Scalar session",
    }
    row[field] = _json(value)

    class Connection:
        @staticmethod
        def execute(*_args):
            return [row]

    assert opencode_search._load_messages(Connection(), include_tools=False) == []


def test_malformed_message_and_non_chat_role_are_skipped(opencode_db):
    connection = sqlite3.connect(opencode_db)
    connection.executemany(
        "INSERT INTO message VALUES (?, ?, ?, ?)",
        [
            ("m_bad", "ses_new", 1_730_000_000_000, "not-json"),
            ("m_system", "ses_new", 1_730_000_001_000, _json({"role": "system"})),
            ("m_numeric", "ses_new", 1_730_000_002_000, _json({"role": "user"})),
        ],
    )
    connection.executemany(
        "INSERT INTO part VALUES (?, ?, ?, ?, ?)",
        [
            (
                "p_bad",
                "m_bad",
                "ses_new",
                1_730_000_000_000,
                _json({"type": "text", "text": "should be skipped"}),
            ),
            (
                "p_system",
                "m_system",
                "ses_new",
                1_730_000_001_000,
                _json({"type": "text", "text": "should be skipped"}),
            ),
            (
                "p_numeric",
                "m_numeric",
                "ses_new",
                1_730_000_002_000,
                _json({"type": "text", "text": 42}),
            ),
        ],
    )
    connection.commit()
    connection.close()
    result = search(
        SearchOptions(pattern="should be skipped", db_path=str(opencode_db))
    )
    assert result["hits"] == []


def test_tool_parts_without_searchable_state_are_skipped(opencode_db):
    connection = sqlite3.connect(opencode_db)
    connection.executemany(
        "INSERT INTO part VALUES (?, ?, ?, ?, ?)",
        [
            ("p_no_state", "m4", "ses_new", 1_710_000_001_002, _json({"type": "tool"})),
            (
                "p_empty_state",
                "m4",
                "ses_new",
                1_710_000_001_003,
                _json({"type": "tool", "state": {"output": ""}}),
            ),
            (
                "p_input_only",
                "m4",
                "ses_new",
                1_710_000_001_004,
                _json({"type": "tool", "state": {"input": "input-only-needle"}}),
            ),
        ],
    )
    connection.commit()
    connection.close()
    result = search(
        SearchOptions(
            pattern="input-only-needle",
            db_path=str(opencode_db),
            include_tool_blocks=True,
        )
    )
    assert len(result["hits"]) == 1


@pytest.mark.parametrize("value", ["nonsense", "2024-01-01T00:00:00"])
def test_bad_time_is_rejected(opencode_db, value):
    with pytest.raises(OpenCodeSearchError, match="bad time"):
        search(SearchOptions(pattern="violet", since=value, db_path=str(opencode_db)))


def test_relative_time_and_filters_exclude_messages(searchable_db, monkeypatch):
    monkeypatch.setattr(opencode_search.time, "time", lambda: 1_720_000_000.0)
    result = search(
        SearchOptions(
            pattern="violet lighthouse",
            since="180d",
            cwd="/work/beta",
            db_path=str(searchable_db),
        )
    )
    assert [hit["session_id"] for hit in result["hits"]] == ["ses_new"]
    cwd_filtered = search(
        SearchOptions(
            pattern="remember",
            cwd="/work/beta",
            db_path=str(searchable_db),
        )
    )
    assert cwd_filtered["hits"] == []


def test_empty_pattern_and_sqlite_read_error(opencode_db, monkeypatch):
    with pytest.raises(OpenCodeSearchError, match="non-empty"):
        search(SearchOptions(pattern="", db_path=str(opencode_db)))
    monkeypatch.setattr(
        opencode_search,
        "_open_database",
        lambda path: (_ for _ in ()).throw(sqlite3.OperationalError("locked")),
    )
    with pytest.raises(OpenCodeSearchError, match="locked"):
        search(SearchOptions(pattern="x", db_path=str(opencode_db)))


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (SearchOptions(pattern="x", limit=0), "limit"),
        (SearchOptions(pattern="x", context_turns=-1), "context_turns"),
        (SearchOptions(pattern="x", role="system"), "role"),
    ],
)
def test_invalid_options_are_rejected(options, message):
    with pytest.raises(OpenCodeSearchError, match=message):
        search(options)


@pytest.mark.parametrize(
    ("pattern", "include_tools", "source"),
    [
        ("No prose", False, "m4:0"),
        ("beacon", False, None),
        ("beacon", True, "tool-59"),
        ("violet lighthouse", True, "tool-59"),
    ],
)
def test_v2_assistant_provenance(opencode_db, pattern, include_tools, source):
    # Build the same schema as the live V2 store without requiring user data.
    with sqlite3.connect(opencode_db) as connection:
        connection.executescript("""
            CREATE TABLE session_v2 AS SELECT * FROM session;
            CREATE TABLE session_message (
                id TEXT, session_id TEXT, type TEXT, seq INTEGER, time_created INTEGER, data TEXT
            );
        """)
        connection.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?)",
            (
                "m4",
                "ses_new",
                "assistant",
                1,
                1_710_000_001_000,
                _json(
                    {
                        "content": [
                            {"type": "text", "text": "No prose match here"},
                            {
                                "type": "tool",
                                "id": "tool-59",
                                "state": {
                                    "input": {"query": "violet lighthouse"},
                                    "content": [
                                        {
                                            "type": "text",
                                            "text": "tool found the beacon",
                                        }
                                    ],
                                },
                            },
                        ]
                    }
                ),
            ),
        )
    result = search(
        SearchOptions(
            pattern=pattern,
            role="assistant",
            db_path=str(opencode_db),
            include_tool_blocks=include_tools,
            limit=1,
        )
    )
    assert [hit["source_id"] for hit in result["hits"]] == (
        [] if source is None else [source]
    )
    assert result["summary"]["truncated"] is False
    if source:
        assert result["hits"][0]["line_number"] == 1
        assert result["hits"][0]["file_path"] == str(opencode_db)


@pytest.mark.parametrize(
    "schema",
    [
        "CREATE TABLE session_v2 (id TEXT)",
        "CREATE TABLE session_v2 AS SELECT * FROM session; CREATE TABLE session_message (id TEXT)",
    ],
)
def test_incomplete_v2_schema_is_not_silently_ignored(opencode_db, schema):
    with sqlite3.connect(opencode_db) as connection:
        connection.executescript(schema)
    with pytest.raises(OpenCodeSearchError, match="session_message.*missing"):
        search(SearchOptions(pattern="violet", db_path=str(opencode_db)))


@pytest.mark.parametrize("data", ["not-json", "[]", "{}", '{"content":[null]}'])
def test_unsupported_v2_message_has_actionable_error(searchable_db, data):
    with sqlite3.connect(searchable_db) as connection:
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS session_v2 AS SELECT * FROM session;
            CREATE TABLE IF NOT EXISTS session_message (
                id TEXT, session_id TEXT, type TEXT, seq INTEGER, time_created INTEGER, data TEXT
            );
        """)
        connection.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?)",
            ("bad-59", "ses_new", "assistant", 99, 1_710_000_002_000, data),
        )
    with pytest.raises(OpenCodeSearchError, match="V2 message bad-59"):
        search(SearchOptions(pattern="violet", db_path=str(searchable_db)))


@pytest.mark.parametrize("count_only", [False, True])
def test_schema_results_respect_limit(searchable_db, count_only):
    result = search(
        SearchOptions(
            pattern="violet lighthouse",
            db_path=str(searchable_db),
            limit=1,
            count_only=count_only,
        )
    )
    assert result["summary"]["sessions_matched"] == 2
    assert result["summary"]["truncated"] is True
    assert result["summary"]["hits"] == (2 if count_only else 1)
    assert [hit["session_id"] for hit in result["hits"]] == (
        [] if count_only else ["ses_new"]
    )


@pytest.fixture
def cwd_db(tmp_path: Path) -> Path:
    path = tmp_path / "cwd.db"
    build_opencode_database(
        path, [(entry["id"], entry["directory"]) for entry in CWD_CASES["projects"]]
    )
    return path


@pytest.mark.parametrize("case", CWD_CASES["cases"], ids=lambda case: case["name"])
def test_shared_path_cases_select_the_expected_sessions(cwd_db, case):
    result = search(
        SearchOptions(
            pattern=CWD_CASES["pattern"],
            cwd=case["cwd"],
            db_path=str(cwd_db),
            context_turns=0,
            limit=100,
        )
    )
    assert sorted(hit["session_id"] for hit in result["hits"]) == sorted(
        f"{project}-opencode" for project in case["projects"]
    )
    assert ("--cwd" in (result["note"] or "")) == (not case["projects"])


def test_matching_directory_without_searchable_text_is_not_reported_missing(cwd_db):
    result = search(
        SearchOptions(
            pattern=CWD_CASES["pattern"],
            cwd=CWD_CASES["silent_directories"][0],
            db_path=str(cwd_db),
        )
    )
    assert result["hits"] == []
    assert result["note"] is None


def test_matching_project_without_matching_text_is_not_reported_missing(cwd_db):
    result = search(
        SearchOptions(pattern="absentneedle", cwd="/work/Project", db_path=str(cwd_db))
    )
    assert result["hits"] == []
    assert result["note"] is None


@pytest.mark.parametrize("case", CWD_CASES["invalid"], ids=lambda case: case["name"])
def test_invalid_cwd_fails_before_the_database_is_read(tmp_path, case):
    with pytest.raises(CwdFilterError, match="--cwd"):
        search(
            SearchOptions(
                pattern="x", cwd=case["cwd"], db_path=str(tmp_path / "missing.db")
            )
        )


def test_cwd_with_embedded_nul_is_rejected():
    with pytest.raises(CwdFilterError, match="NUL"):
        parse_cwd_filter("/work/pro\0ject")


@pytest.mark.parametrize(
    ("value", "invoking", "expected"),
    [
        (".", "/work/base", "/work/base"),
        ("child", "/work/base", "/work/base/child"),
        ("a/../b/./c", "/work/base", "/work/base/b/c"),
        ("../../../..", "/work/base", "/"),
        ("child", "C:\\Dev\\Me", "c:\\dev\\me\\child"),
        ("a\\b/c", "C:\\Dev\\Me", "c:\\dev\\me\\a\\b\\c"),
        ("..", "D:\\", "d:\\"),
        ("a\\b", "/work/base", "/work/base/a\\b"),
        ("child", "\\\\Server\\Share\\Dir", "\\\\server\\share\\dir\\child"),
    ],
)
def test_relative_values_resolve_in_the_invoking_directorys_syntax(
    value, invoking, expected
):
    (key,) = parse_cwd_filter(value, invoking)
    assert key[2:] == expected


@pytest.mark.parametrize("invoking", ["", "relative/dir", "C:"])
def test_relative_value_needs_an_absolute_invoking_directory(invoking):
    with pytest.raises(CwdFilterError, match="--cwd"):
        parse_cwd_filter("child", invoking)


def test_unavailable_working_directory_is_a_loud_error(monkeypatch):
    def unavailable():
        raise FileNotFoundError

    monkeypatch.setattr(opencode_search.os, "getcwd", unavailable)
    with pytest.raises(CwdFilterError, match="unavailable"):
        parse_cwd_filter("child")
    monkeypatch.undo()
    assert parse_cwd_filter("child")


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("C:\\Dir\\\u00c9t\u00e9", "c:/dir/\u00e9t\u00e9"),
        ("C:\\\u0141\u00f3d\u017a", "c:\\\u0142\u00f3d\u017a"),
        ("C:\\\u0178", "C:\\\u00ff"),
        ("C:\\\u0391\u0392", "C:\\\u03b1\u03b2"),
        ("C:\\\u0416\u0401", "C:\\\u0436\u0451"),
        ("D:\\\u0130", "D:\\\u0130"),
    ],
)
def test_windows_case_folding_covers_the_documented_alphabets(first, second):
    assert parse_cwd_filter(first) == parse_cwd_filter(second)


def test_posix_case_and_unrelated_alphabets_stay_distinct():
    assert parse_cwd_filter("/work/\u00c9") != parse_cwd_filter("/work/\u00e9")
    assert parse_cwd_filter("C:\\\u00d7") != parse_cwd_filter("C:\\\u00f7")
    assert parse_cwd_filter("C:\\\u0138") == parse_cwd_filter("c:\\\u0138")


def test_recorded_directories_are_read_literally_and_best_effort():
    assert recorded_directory_key("") is None
    assert recorded_directory_key("relative/dir") is None
    assert recorded_directory_key("C:") is None
    assert recorded_directory_key("\\rooted") is None
    assert recorded_directory_key("/c/Dev/X") == "p|/c/Dev/X"
    assert recorded_directory_key("C:\\Dev\\X") in parse_cwd_filter("/c/dev/x")


def test_time_bound_accepts_any_rfc3339_fraction_length():
    # fromisoformat before Python 3.11 rejects one, two or nine fraction digits.
    assert opencode_search._parse_time("1970-01-01T00:00:01.5Z", 0.0) == 1500
    assert opencode_search._parse_time("1970-01-01T00:00:01.123456789Z", 0.0) == 1123


@pytest.mark.parametrize("schema", ["legacy", "v2"])
def test_lone_surrogates_are_replaced_on_load(tmp_path, schema):
    db = tmp_path / f"{schema}.db"
    tool_json = (
        r'{"type":"tool","id":"tool-\ud83d","state":{"input":{"q":"cut \ud83d toolneedle"},'
        r'"output":"out \ude00","content":[{"type":"text","text":"blk \ud83d"}]}}'
    )
    with sqlite3.connect(db) as conn:
        if schema == "legacy":
            conn.executescript(
                "CREATE TABLE session (id TEXT, slug TEXT, directory TEXT, title TEXT);"
                "CREATE TABLE message (id TEXT, session_id TEXT, time_created INT, data TEXT);"
                "CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INT, data TEXT);"
            )
            conn.execute("INSERT INTO session VALUES ('s1','s','/work/a','T')")
            conn.executemany(
                "INSERT INTO message VALUES (?,'s1',?,?)",
                [("m1", 1000, '{"role":"user"}'), ("m2", 2000, '{"role":"assistant"}'), ("m3", 3000, '{"role":"assistant"}')],
            )
            conn.executemany(
                "INSERT INTO part VALUES (?,?,'s1',?,?)",
                [
                    ("p1", "m1", 1000, r'{"type":"text","text":"cut \ud83d needle"}'),
                    ("p2", "m2", 2000, r'{"type":"text","text":"plain \ud83d\ude00 needle"}'),
                    ("p3", "m3", 3000, r'{"type":"text","text":"cut \ud83d and \ude00"}'),
                    ("p4", "m3", 3001, tool_json),
                ],
            )
        else:
            conn.executescript(
                "CREATE TABLE session_v2 (id TEXT, slug TEXT, directory TEXT, title TEXT);"
                "CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, seq INT, time_created INT, data TEXT);"
            )
            conn.execute("INSERT INTO session_v2 VALUES ('s1','s','/work/a','T')")
            conn.executemany(
                "INSERT INTO session_message VALUES (?,'s1',?,?,?,?)",
                [
                    ("m1", "user", 1, 1000, r'{"text":"cut \ud83d needle"}'),
                    ("m2", "assistant", 2, 2000, r'{"content":[{"type":"text","text":"plain \ud83d\ude00 needle"}]}'),
                    ("m3", "assistant", 3, 3000, '{"content":[{"type":"text","text":"cut \\ud83d and \\ude00"},' + tool_json + "]}"),
                ],
            )
    result = search(SearchOptions(pattern="needle", db_path=str(db), context_turns=1))
    assert len(result["hits"]) == 2
    normal, surrogate = result["hits"]
    assert normal["snippet"] == "plain \U0001f600 needle"
    assert normal["context_after"][0]["text"] == "cut \ufffd and \ufffd"
    assert surrogate["snippet"] == "cut \ufffd needle"
    assert surrogate["match_offsets"] == [[8, 14]]
    tools = search(SearchOptions(pattern="toolneedle", db_path=str(db), include_tool_blocks=True))
    assert len(tools["hits"]) == 1
    assert tools["hits"][0]["snippet"] == 'cut \ufffd and \ufffd\n{"q":"cut \ufffd toolneedle"}\nout \ufffd\nblk \ufffd'
    if schema == "v2":
        assert tools["hits"][0]["source_id"] == "tool-\ufffd"
