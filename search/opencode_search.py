"""Read-only historical search over OpenCode's SQLite session store.

Legacy and V2 readers stay together to share the provider's filtering contract.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal


class OpenCodeSearchError(RuntimeError):
    """The OpenCode store or query is incompatible with historical search."""


@dataclass(frozen=True)
class SearchOptions:
    pattern: str
    regex: bool = False
    case_sensitive: bool = False
    role: Literal["user", "assistant", "both"] = "both"
    since: str | None = None
    until: str | None = None
    cwd: str | None = None
    context_turns: int = 1
    limit: int = 50
    count_only: bool = False
    include_tool_blocks: bool = False
    db_path: str | None = None


_LONE_SURROGATES = re.compile(r"[\ud800-\udfff]")


def _replace_lone_surrogates(text: str) -> str:
    return _LONE_SURROGATES.sub("\ufffd", text)


@dataclass
class _PartSegment:
    rowid: int
    part_id: str
    text: str

    def __post_init__(self) -> None:
        self.text = _replace_lone_surrogates(self.text)
        if isinstance(self.part_id, str):
            self.part_id = _replace_lone_surrogates(self.part_id)


@dataclass
class _Message:
    message_id: str
    session_id: str
    timestamp_ms: int
    role: str
    directory: str
    session_slug: str
    session_title: str
    text_parts: list[_PartSegment] = field(default_factory=list)
    tool_parts: list[_PartSegment] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(part.text for part in self.text_parts)

    @property
    def searchable_parts(self) -> tuple[_PartSegment, ...]:
        return (*self.text_parts, *self.tool_parts)

    @property
    def searchable_text(self) -> str:
        return "\n".join(part.text for part in self.searchable_parts)

    def source_for_offset(self, offset: int) -> _PartSegment:
        parts = self.searchable_parts
        while offset > len(parts[0].text):
            offset -= len(parts[0].text) + 1
            parts = parts[1:]
        return parts[0]


_REQUIRED_COLUMNS = {
    "session": {"id", "slug", "directory", "title"},
    "message": {"id", "session_id", "time_created", "data"},
    "part": {"id", "message_id", "session_id", "time_created", "data"},
}
_V2_REQUIRED_COLUMNS = {
    "session_v2": {"id", "slug", "directory", "title"},
    "session_message": {"id", "session_id", "type", "seq", "time_created", "data"},
}


def _database_candidates(override: str | None) -> list[Path]:
    if override:
        return [Path(override).expanduser()]
    environment_override = os.environ.get("AGENT_WALKER_OPENCODE_DB")
    if environment_override:
        return [Path(environment_override).expanduser()]
    candidates: list[Path] = []
    xdg_data_home = os.environ.get("XDG_DATA_HOME")
    if xdg_data_home:
        candidates.append(Path(xdg_data_home).expanduser() / "opencode" / "opencode.db")
    candidates.append(Path.home() / ".local" / "share" / "opencode" / "opencode.db")
    return candidates


def resolve_database(override: str | None = None) -> Path | None:
    """Return the first configured OpenCode database that exists."""
    return next(
        (path for path in _database_candidates(override) if path.is_file()), None
    )


def _open_database(path: Path) -> sqlite3.Connection:
    uri = f"{path.resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=2)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    return connection


def _validate_schema(connection: sqlite3.Connection) -> tuple[bool, bool]:
    tables = {
        row["name"]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    legacy = bool(_REQUIRED_COLUMNS.keys() & tables)
    v2 = bool(_V2_REQUIRED_COLUMNS.keys() & tables)
    schemas = ([_REQUIRED_COLUMNS] if legacy or not v2 else []) + (
        [_V2_REQUIRED_COLUMNS] if v2 else []
    )
    for schema in schemas:
        missing_tables = schema.keys() - tables
        if missing_tables:
            raise OpenCodeSearchError(
                f"OpenCode tables {', '.join(sorted(missing_tables))} are missing; "
                "missing tables prevent complete historical search"
            )
        for table, required in schema.items():
            columns = {
                row["name"] for row in connection.execute(f"PRAGMA table_info({table})")
            }
            missing_columns = required - columns
            if missing_columns:
                raise OpenCodeSearchError(
                    f"OpenCode table {table} is missing columns: "
                    f"{', '.join(sorted(missing_columns))}"
                )
    return legacy, v2


def _tool_text(part: dict[str, Any]) -> str:
    state = part.get("state")
    if not isinstance(state, dict):
        return ""
    values: list[str] = []
    if "input" in state:
        values.append(
            json.dumps(state["input"], ensure_ascii=False, separators=(",", ":"))
        )
    output = state.get("output")
    if isinstance(output, str) and output:
        values.append(output)
    content = state.get("content", [])
    if isinstance(content, list):
        values.extend(
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        )
    return "\n".join(values)


def _load_messages(
    connection: sqlite3.Connection, include_tools: bool
) -> list[_Message]:
    rows = connection.execute(
        """
        SELECT p.rowid AS part_rowid, p.id AS part_id, p.message_id, p.session_id,
               m.time_created, m.data AS message_data, p.data AS part_data,
               s.directory, s.slug, s.title
          FROM part AS p
          JOIN message AS m ON m.id = p.message_id
          JOIN session AS s ON s.id = p.session_id
         WHERE json_extract(p.data, '$.type') = 'text'
            OR (? AND json_extract(p.data, '$.type') = 'tool')
         ORDER BY p.session_id, m.time_created, p.time_created, p.rowid
        """,
        (include_tools,),
    )
    messages: dict[str, _Message] = {}
    for row in rows:
        try:
            message_data = json.loads(row["message_data"])
            part_data = json.loads(row["part_data"])
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(message_data, dict) or not isinstance(part_data, dict):
            continue
        role = message_data.get("role")
        if role not in {"user", "assistant"}:
            continue
        message = messages.get(row["message_id"])
        if message is None:
            message = _Message(
                message_id=row["message_id"],
                session_id=row["session_id"],
                timestamp_ms=row["time_created"],
                role=role,
                directory=row["directory"],
                session_slug=row["slug"],
                session_title=row["title"],
            )
            messages[row["message_id"]] = message
        part_type = part_data.get("type")
        if part_type == "text" and isinstance(part_data.get("text"), str):
            message.text_parts.append(
                _PartSegment(row["part_rowid"], row["part_id"], part_data["text"])
            )
        elif part_type == "tool":
            text = _tool_text(part_data)
            if text:
                message.tool_parts.append(
                    _PartSegment(row["part_rowid"], row["part_id"], text)
                )
    return list(messages.values())


def _load_v2_messages(
    connection: sqlite3.Connection, include_tools: bool
) -> list[_Message]:
    rows = connection.execute("""
        SELECT m.rowid AS message_rowid, m.id, m.session_id, m.type, m.time_created,
               m.data, s.directory, s.slug, s.title
          FROM session_message AS m JOIN session_v2 AS s ON s.id = m.session_id
         WHERE m.type IN ('user', 'assistant')
         ORDER BY m.session_id, m.seq
    """)
    messages = []
    for row in rows:
        try:
            data = json.loads(row["data"])
        except (TypeError, json.JSONDecodeError) as error:
            raise OpenCodeSearchError(
                f"OpenCode V2 message {row['id']} has invalid JSON"
            ) from error
        content = data.get("content") if isinstance(data, dict) else None
        if (
            row["type"] == "user"
            and isinstance(data, dict)
            and isinstance(data.get("text"), str)
        ):
            content = [{"type": "text", "text": data["text"]}]
        if not isinstance(content, list):
            raise OpenCodeSearchError(
                f"OpenCode V2 message {row['id']} has unsupported content shape"
            )
        message = _Message(
            row["id"],
            row["session_id"],
            row["time_created"],
            row["type"],
            row["directory"],
            row["slug"],
            row["title"] or "",
        )
        for index, part in enumerate(content):
            if not isinstance(part, dict):
                raise OpenCodeSearchError(
                    f"OpenCode V2 message {row['id']} has unsupported content block"
                )
            part_type = part.get("type")
            text = part.get("text") if part_type == "text" else ""
            if part_type == "tool" and include_tools:
                text = _tool_text(part)
            if isinstance(text, str) and text:
                segment = _PartSegment(
                    row["message_rowid"], part.get("id") or f"{row['id']}:{index}", text
                )
                (
                    message.tool_parts if part_type == "tool" else message.text_parts
                ).append(segment)
        messages.append(message)
    return messages


def parse_rfc3339(value: str) -> datetime:
    """Parse RFC3339 text. Before Python 3.11, fromisoformat rejects a Z suffix
    and any fraction that is not three or six digits, so normalize both."""
    normalized = re.sub(
        r"\.(\d+)",
        lambda match: "." + match.group(1)[:6].ljust(6, "0"),
        value.replace("Z", "+00:00"),
        count=1,
    )
    return datetime.fromisoformat(normalized)


def _parse_time(value: str | None, now: float) -> int | None:
    if value is None:
        return None
    cleaned = value.strip()
    relative = re.fullmatch(r"(\d+(?:\.\d+)?)([dhms])", cleaned)
    if relative:
        multipliers = {"d": 86400, "h": 3600, "m": 60, "s": 1}
        seconds = float(relative.group(1)) * multipliers[relative.group(2)]
        return int((now - seconds) * 1000)
    try:
        parsed = parse_rfc3339(cleaned)
    except ValueError as error:
        raise OpenCodeSearchError(f"bad time: {value}") from error
    if parsed.tzinfo is None:
        raise OpenCodeSearchError(f"bad time: {value} is missing a timezone")
    return int(parsed.timestamp() * 1000)


def _compile_pattern(options: SearchOptions) -> re.Pattern[str]:
    if not options.pattern:
        raise OpenCodeSearchError("pattern must be non-empty")
    if options.regex:
        raise OpenCodeSearchError(
            "regex search is not supported by the OpenCode provider; "
            "its Python runtime does not provide the native walker's linear-time RE2 semantics"
        )
    pieces = re.split(r"(\s+)", options.pattern)
    source = "".join(
        r"\s+" if piece.isspace() else re.escape(piece) for piece in pieces
    )
    flags = 0 if options.case_sensitive else re.IGNORECASE
    return re.compile(source, flags)


def _timestamp_string(timestamp_ms: int) -> str:
    value = datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc)
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _snippet(text: str, match: tuple[int, int], limit: int = 240) -> str:
    start, end = match
    half = limit // 2
    lower = max(0, start - half)
    upper = min(len(text), end + half)
    return text[lower:upper]


def _match_offsets(pattern: re.Pattern[str], text: str) -> list[list[int]]:
    offsets: list[list[int]] = []
    for match in pattern.finditer(text):
        start, end = match.span()
        offsets.append(
            [
                len(text[:start].encode("utf-8")),
                len(text[:end].encode("utf-8")),
            ]
        )
    return offsets


class CwdFilterError(ValueError):
    """A --cwd value cannot be read as a path."""


@dataclass(frozen=True)
class _Location:
    """A lexically normalized absolute directory in its own path syntax."""

    windows: bool
    root: str
    components: tuple[str, ...]

    @property
    def key(self) -> str:
        separator = "\\" if self.windows else "/"
        return (
            f"{'w' if self.windows else 'p'}|{self.root}{separator}"
            + separator.join(self.components)
        )


# Windows paths fold case with this fixed rule set on every host (SPEC.md,
# "--cwd paths"): ASCII, Latin-1, Latin Extended-A, basic Greek and Cyrillic
# simple lowercase pairs. Every implementation shares it so they agree.
def _fold_code_point(code_point: int) -> int:
    if 0x41 <= code_point <= 0x5A or (
        0xC0 <= code_point <= 0xDE and code_point != 0xD7
    ):
        return code_point + 0x20
    if (
        0x100 <= code_point <= 0x12F
        or 0x132 <= code_point <= 0x137
        or 0x14A <= code_point <= 0x177
    ):
        return code_point | 1
    if 0x139 <= code_point <= 0x148 or 0x179 <= code_point <= 0x17E:
        return (code_point + 1) if code_point % 2 else code_point
    if code_point == 0x178:
        return 0xFF
    if 0x391 <= code_point <= 0x3A9 and code_point != 0x3A2:
        return code_point + 0x20
    if 0x400 <= code_point <= 0x40F:
        return code_point + 0x50
    if 0x410 <= code_point <= 0x42F:
        return code_point + 0x20
    return code_point


def _fold_windows(text: str) -> str:
    return "".join(chr(_fold_code_point(ord(character))) for character in text)


def _split_components(text: str, windows: bool) -> list[str]:
    separators = "/\\" if windows else "/"
    components = [""]
    for character in text:
        if character in separators:
            components.append("")
        else:
            components[-1] += character
    return components


def _make_location(windows: bool, root: str, components: list[str]) -> _Location:
    """Drop empty and `.` components and apply `..` without climbing above the root."""
    kept: list[str] = []
    for component in components:
        if component in ("", "."):
            continue
        if component == "..":
            if kept:
                kept.pop()
            continue
        kept.append(_fold_windows(component) if windows else component)
    return _Location(windows, _fold_windows(root) if windows else root, tuple(kept))


def _is_drive_letter(character: str) -> bool:
    return character.isascii() and character.isalpha()


def _unc_location(text: str) -> _Location | None:
    rest = text[2:]
    if rest[:1] in ("/", "\\"):
        return None
    components = [part for part in _split_components(rest, True) if part]
    if len(components) < 2:
        return None
    return _make_location(True, f"\\\\{components[0]}\\{components[1]}", components[2:])


def _absolute_locations(text: str) -> list[_Location] | None:
    """Every reading of an absolute path, or None for a relative path.

    The first location is the literal reading. Later ones are aliases: the Git
    Bash drive spelling (`/c/...`) and the UNC reading of a leading `//`.
    """
    if len(text) >= 2 and _is_drive_letter(text[0]) and text[1] == ":":
        if len(text) == 2 or text[2] not in "/\\":
            raise CwdFilterError(
                f"--cwd {text!r} names a drive without a directory; give the full path"
            )
        return [_make_location(True, text[:2], _split_components(text[3:], True))]
    readings: list[_Location] = []
    if text.startswith("/"):
        literal = _make_location(False, "", _split_components(text, False))
        readings.append(literal)
        first = literal.components[0] if literal.components else ""
        if len(first) == 1 and _is_drive_letter(first):
            readings.append(
                _make_location(True, first + ":", list(literal.components[1:]))
            )
    if text.startswith(("//", "\\\\")):
        unc = _unc_location(text)
        if unc is not None:
            readings.append(unc)
    if readings:
        return readings
    if text.startswith("\\"):
        raise CwdFilterError(
            f"--cwd {text!r} starts with a backslash but names no drive or UNC share"
        )
    return None


def parse_cwd_filter(
    value: str, invoking_directory: str | None = None
) -> frozenset[str]:
    """Interpret a --cwd value as the directory keys it names.

    Relative values resolve against `invoking_directory` (default: the process
    working directory) in that directory's own path syntax. Raises
    CwdFilterError when the value cannot be read as a path.
    """
    if not value.strip():
        raise CwdFilterError("--cwd must not be empty")
    if "\0" in value:
        raise CwdFilterError("--cwd must not contain a NUL character")
    readings = _absolute_locations(value)
    if readings is not None:
        return frozenset(reading.key for reading in readings)
    try:
        base_text = (
            invoking_directory if invoking_directory is not None else os.getcwd()
        )
    except OSError as error:
        raise CwdFilterError(
            f"--cwd {value!r} is relative and the working directory is unavailable"
        ) from error
    base = (_absolute_locations(base_text) or [None])[0] if base_text else None
    if base is None:
        raise CwdFilterError(
            f"--cwd {value!r} is relative and the working directory is not an absolute path"
        )
    joined = [*base.components, *_split_components(value, base.windows)]
    return frozenset({_make_location(base.windows, base.root, joined).key})


def recorded_directory_key(directory: str) -> str | None:
    """The literal reading of a recorded session directory, or None when it is
    not an absolute path."""
    try:
        readings = _absolute_locations(directory) if directory.strip() else None
    except CwdFilterError:
        return None
    return readings[0].key if readings else None


def _cwd_matches(directory: str, filter_keys: frozenset[str] | None) -> bool:
    if filter_keys is None:
        return True
    return recorded_directory_key(directory) in filter_keys


def _context(
    messages: list[_Message], index: int, count: int
) -> tuple[list[dict], list[dict]]:
    def render(message: _Message) -> dict[str, str]:
        return {
            "role": message.role,
            "text": message.text,
            "timestamp": _timestamp_string(message.timestamp_ms),
        }

    before = [render(message) for message in messages[max(0, index - count) : index]]
    after = [render(message) for message in messages[index + 1 : index + 1 + count]]
    return before, after


def _build_hits(
    messages: list[_Message],
    options: SearchOptions,
    pattern: re.Pattern[str],
    database: Path,
    now: float,
    cwd_keys: frozenset[str] | None,
) -> tuple[list[dict[str, Any]], int]:
    since_ms = _parse_time(options.since, now)
    until_ms = _parse_time(options.until, now)
    sessions: dict[str, list[_Message]] = {}
    for message in messages:
        sessions.setdefault(message.session_id, []).append(message)
    hits: list[dict[str, Any]] = []
    for session_messages in sessions.values():
        for index, message in enumerate(session_messages):
            if options.role != "both" and message.role != options.role:
                continue
            if since_ms is not None and message.timestamp_ms < since_ms:
                continue
            if until_ms is not None and message.timestamp_ms > until_ms:
                continue
            if not _cwd_matches(message.directory, cwd_keys):
                continue
            text = message.searchable_text
            matches = list(pattern.finditer(text))
            if not text or not matches:
                continue
            source = message.source_for_offset(matches[0].start())
            snippet = _snippet(text, matches[0].span())
            before, after = _context(session_messages, index, options.context_turns)
            hits.append(
                {
                    "type": "hit",
                    "provider": "opencode",
                    "session_id": message.session_id,
                    "session_slug": message.session_slug,
                    "session_title": message.session_title,
                    "cwd": message.directory,
                    "cwd_slug": Path(message.directory).name,
                    "host_root": str(database.parent),
                    "file_path": str(database),
                    "source_id": source.part_id,
                    "line_number": source.rowid,
                    "timestamp": _timestamp_string(message.timestamp_ms),
                    "role": message.role,
                    "snippet": snippet,
                    "match_offsets": _match_offsets(pattern, snippet),
                    "context_before": before,
                    "context_after": after,
                }
            )
    hits.sort(
        key=lambda hit: (
            -datetime.fromisoformat(
                hit["timestamp"].replace("Z", "+00:00")
            ).timestamp(),
            hit["session_id"],
            hit["line_number"],
        )
    )
    sessions_matched = len({hit["session_id"] for hit in hits})
    return hits, sessions_matched


def search(options: SearchOptions) -> dict[str, Any]:
    """Search OpenCode sessions and return the CLI provider result shape."""
    if options.limit < 1:
        raise OpenCodeSearchError("limit must be at least 1")
    if options.context_turns < 0:
        raise OpenCodeSearchError("context_turns must not be negative")
    if options.role not in {"user", "assistant", "both"}:
        raise OpenCodeSearchError(f"unknown role: {options.role}")
    cwd_keys = None if options.cwd is None else parse_cwd_filter(options.cwd)
    started = time.monotonic()  # noqa: TID251 - elapsed output only
    database = resolve_database(options.db_path)
    if database is None:
        candidates = ", ".join(
            str(path) for path in _database_candidates(options.db_path)
        )
        return {
            "hits": [],
            "summary": {
                "type": "summary",
                "provider": "opencode",
                "available": False,
                "hits": 0,
                "sessions_matched": 0,
                "roots_walked": 0,
                "files_walked": 0,
                "truncated": False,
                "elapsed_ms": 0,
            },
            "note": f"OpenCode database not found; looked in {candidates}",
        }
    pattern = _compile_pattern(options)
    directories: list[str] = []
    try:
        with closing(_open_database(database)) as connection:
            legacy, v2 = _validate_schema(connection)
            directories = [
                row["directory"]
                for table in (["session"] if legacy else [])
                + (["session_v2"] if v2 else [])
                for row in connection.execute(f"SELECT directory FROM {table}")
            ]
            messages = (
                _load_messages(connection, options.include_tool_blocks)
                if legacy
                else []
            )
            if v2:
                migrated = {
                    row["id"] for row in connection.execute("SELECT id FROM session_v2")
                }
                messages = [
                    message
                    for message in messages
                    if message.session_id not in migrated
                ]
                messages.extend(
                    _load_v2_messages(connection, options.include_tool_blocks)
                )
    except sqlite3.Error as error:
        raise OpenCodeSearchError(
            f"cannot read OpenCode database {database}: {error}"
        ) from error
    all_hits, sessions_matched = _build_hits(
        messages,
        options,
        pattern,
        database,
        time.time(),  # noqa: TID251 - reference time for relative date filters
        cwd_keys,
    )
    notes: list[str] = []
    if cwd_keys is not None and not any(
        _cwd_matches(directory, cwd_keys) for directory in directories
    ):
        notes.append(f"no OpenCode session directory matches --cwd {options.cwd}")
    total_hits = len(all_hits)
    truncated = total_hits > options.limit
    if truncated:
        notes.append(
            f"OpenCode search truncated to limit={options.limit}; narrow with since"
        )
    returned_hits = [] if options.count_only else all_hits[: options.limit]
    elapsed_ms = int((time.monotonic() - started) * 1000)  # noqa: TID251 - elapsed output only
    summary_hits = total_hits if options.count_only else len(returned_hits)
    return {
        "hits": returned_hits,
        "summary": {
            "type": "summary",
            "provider": "opencode",
            "available": True,
            "hits": summary_hits,
            "sessions_matched": sessions_matched,
            "roots_walked": 1,
            "files_walked": 1,
            "truncated": truncated,
            "elapsed_ms": elapsed_ms,
            "database": str(database),
        },
        "note": "; ".join(notes) or None,
    }
