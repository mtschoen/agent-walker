import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from shared.pricing_model import (
    antigravity_selected_model,
    apply_selected_model,
    cost_for,
    normalize_antigravity,
    pool_for_model,
)

MILLION = 1_000_000

COST_CASES = (
    (
        "claude-fable-5-2",
        {
            "input_tokens": 1000,
            "cache_read_input_tokens": MILLION,
            "output_tokens": 1000,
        },
        0.248,
    ),
    ("claude-mythos-5.1", {"cache_read_input_tokens": MILLION}, 0.25),
    ("claude-fable-5", {"cache_read_input_tokens": MILLION}, 1.0),
    ("claude-opus-5-5", {"input_tokens": MILLION}, 4.0),
    ("claude-opus-5-5", {"cache_read_input_tokens": MILLION}, 0.2),
    ("claude-opus-5-6", {"input_tokens": MILLION}, 4.0),
    ("claude-opus-5-6", {"cache_read_input_tokens": MILLION}, 0.2),
    ("claude-opus-4-20250514", {"input_tokens": MILLION}, 15.0),
    ("claude-opus-4-1", {"input_tokens": MILLION}, 15.0),
    ("claude-opus-4-1-v1:0", {"input_tokens": MILLION}, 15.0),
    ("claude-opus-4[1m]", {"input_tokens": MILLION}, 15.0),
    ("claude-opus-4-5", {"input_tokens": MILLION}, 5.0),
    ("claude-opus-4-8", {"input_tokens": MILLION}, 5.0),
    ("claude-opus-4.1", {"input_tokens": MILLION}, 15.0),
    ("claude-opus-4.1-thinking", {"input_tokens": MILLION}, 15.0),
    ("claude-opus-4-1-thinking", {"input_tokens": MILLION}, 15.0),
    ("claude-opus-4-thinking", {"input_tokens": MILLION}, 15.0),
    ("claude-opus-4.1-low", {"input_tokens": MILLION}, 15.0),
    ("claude-opus-4.1-medium", {"input_tokens": MILLION}, 15.0),
    ("claude-opus-4-1-high", {"input_tokens": MILLION}, 15.0),
    ("claude-opus-4.5-thinking", {"input_tokens": MILLION}, 5.0),
    ("claude-opus-4.6-high", {"input_tokens": MILLION}, 5.0),
    ("claude-sonnet-5", {"input_tokens": MILLION}, 2.0),
    ("claude-sonnet-5-5", {"cache_read_input_tokens": MILLION}, 0.1),
    ("claude-sonnet-5-6", {"cache_read_input_tokens": MILLION}, 0.1),
    ("claude-sonnet-4-5", {"input_tokens": MILLION}, 3.0),
    ("claude-haiku-5-5", {"input_tokens": 100_000}, 0.01),
    ("claude-haiku-5-5", {"input_tokens": 100_001}, 0.0500005),
    (
        "claude-haiku-5-5",
        {"input_tokens": 1, "cache_read_input_tokens": 100_000},
        0.0050005,
    ),
    ("claude-3-5-haiku-20241022", {"input_tokens": MILLION}, 0.8),
    ("claude-haiku-4-5", {"input_tokens": MILLION}, 1.0),
    ("carbon-1", {"input_tokens": MILLION}, 8.0),
    ("gemini-3.5-pro", {"input_tokens": MILLION}, 3.0),
    ("gemini 3 pro", {"input_tokens": MILLION}, 3.0),
    ("gemini-pro", {"input_tokens": MILLION}, 3.0),
    ("neon", {"input_tokens": MILLION}, 3.0),
    ("argon-2", {"input_tokens": MILLION}, 2.0),
    ("gemini-3-flash", {"input_tokens": MILLION}, 0.5),
    ("mystery-model", {"input_tokens": MILLION}, 3.0),
    (
        "claude-sonnet-4-6",
        {"cache_creation": {"ephemeral_1h_input_tokens": MILLION}},
        6.0,
    ),
    (
        "claude-sonnet-4-6",
        {"cache_creation": {"ephemeral_5m_input_tokens": MILLION}},
        3.75,
    ),
    ("claude-sonnet-4-6", {"cache_creation_input_tokens": MILLION}, 3.75),
    (
        "claude-sonnet-4-6",
        {
            "cache_creation_input_tokens": MILLION,
            "cache_creation": {"ephemeral_1h_input_tokens": 400_000},
        },
        2.4,
    ),
    ("claude-sonnet-4-6", {"server_tool_use": {"web_search_requests": 3}}, 0.03),
)


class CostForTests(unittest.TestCase):
    def test_price_table(self) -> None:
        for model_id, usage, expected in COST_CASES:
            with self.subTest(model=model_id, usage=usage):
                self.assertAlmostEqual(cost_for(usage, model_id), expected, places=9)

    def test_lenient_token_coercion(self) -> None:
        usage = {
            "input_tokens": "5",
            "output_tokens": True,
            "cache_read_input_tokens": -1,
        }
        self.assertEqual(cost_for(usage, "claude-sonnet-4-6"), 0.0)
        self.assertAlmostEqual(
            cost_for({"input_tokens": 1_000_000.9}, "claude-sonnet-4-6"), 3.0, places=9
        )

    def test_model_ids_match_as_ascii(self) -> None:
        # SPEC "Pricing": ids are lowercased and scanned as ASCII. Like the
        # native matchers, `$` accepts one final newline; non-ASCII digits are
        # not digits, and a non-ASCII letter does not fold into an ASCII one.
        cases = (
            ("claude-opus-4\n", 15.0),
            ("claude-sonnet-5\n", 2.0),
            ("claude-opus-4-٢٠٢٥٠٥١٤", 5.0),
            ("claude-haiKu-4-5", 3.0),
            ("CLAUDE-OPUS-4", 15.0),
        )
        for model_id, expected in cases:
            with self.subTest(model=model_id):
                self.assertAlmostEqual(
                    cost_for({"input_tokens": MILLION}, model_id), expected, places=9
                )


class PoolTests(unittest.TestCase):
    def test_pools(self) -> None:
        self.assertEqual(pool_for_model("Claude-Opus-5-5"), "3p")
        self.assertEqual(pool_for_model("Gemini-3-Pro"), "gemini")
        self.assertEqual(pool_for_model("gpt-9"), "")


class NormalizeAntigravityTests(unittest.TestCase):
    ENTRY = {
        "type": "PLANNER_RESPONSE",
        "step_index": 0,
        "created_at": "2026-06-01T00:00:00Z",
        "model": "carbon",
        "input_tokens": 5,
        "cache_read_tokens": 6,
        "cache_creation_tokens": 7,
        "output_tokens": 8,
    }

    def test_maps_fields(self) -> None:
        turn = normalize_antigravity(self.ENTRY)
        self.assertEqual(turn["timestamp"], "2026-06-01T00:00:00Z")
        self.assertEqual(turn["message"]["role"], "assistant")
        self.assertEqual(turn["message"]["id"], "agy-step:0")
        self.assertEqual(turn["message"]["model"], "carbon")
        self.assertEqual(
            turn["message"]["usage"],
            {
                "input_tokens": 5,
                "cache_read_input_tokens": 6,
                "cache_creation_input_tokens": 7,
                "output_tokens": 8,
            },
        )

    def test_missing_step_index_has_no_id(self) -> None:
        entry = {key: value for key, value in self.ENTRY.items() if key != "step_index"}
        self.assertIsNone(normalize_antigravity(entry)["message"]["id"])

    def test_step_index_renders_per_spec(self) -> None:
        # SPEC "Antigravity lines": 64-bit integers and strings give an id;
        # floats, booleans, null, containers and wider integers give none.
        cases = (
            (18446744073709551615, "agy-step:18446744073709551615"),
            (-9223372036854775808, "agy-step:-9223372036854775808"),
            ("7", "agy-step:7"),
            ("", "agy-step:"),
            (18446744073709551616, None),
            (-9223372036854775809, None),
            (99999999999999999999, None),
            (7.0, None),
            (7.5, None),
            (True, None),
            (None, None),
            ([7], None),
            ({"step": 7}, None),
        )
        for step_index, expected in cases:
            with self.subTest(step_index=step_index):
                entry = dict(self.ENTRY, step_index=step_index)
                self.assertEqual(
                    normalize_antigravity(entry)["message"]["id"], expected
                )


def settings_change(target: str) -> dict:
    return {
        "type": "USER_INPUT",
        "content": "<USER_SETTINGS_CHANGE>\nThe user changed setting "
        f"`Model Selection` from None to {target}",
    }


class AntigravityModelSelectionTests(unittest.TestCase):
    def test_display_names_become_model_ids(self) -> None:
        cases = (
            ("Gemini 4 Hydrogen (Medium). More.", "gemini-4-hydrogen-medium"),
            ("Gemini 3.5 Flash (High).", "gemini-3.5-flash-high"),
            ("Orchestrator (Neon)\nMore.", "orchestrator-neon"),
            ("Claude Opus 5.5", "claude-opus-5.5"),
            ("None.", ""),
            ("()", ""),
            ("", ""),
        )
        for target, expected in cases:
            with self.subTest(target=target):
                self.assertEqual(
                    antigravity_selected_model(settings_change(target)), expected
                )

    def test_other_lines_select_nothing(self) -> None:
        entry = settings_change("Gemini 4 Neon (High)")
        for other in (
            [],
            dict(entry, type="PLANNER_RESPONSE"),
            dict(entry, content=7),
            dict(entry, content=entry["content"].replace("<USER_", "<OTHER_")),
            dict(entry, content="<USER_SETTINGS_CHANGE> nothing changed"),
        ):
            with self.subTest(entry=other):
                self.assertEqual(antigravity_selected_model(other), "")

    def test_selection_fills_only_a_missing_model(self) -> None:
        for model, expected in ((None, "neon"), ("", "neon"), ("carbon", "carbon")):
            with self.subTest(model=model):
                turn = {"message": {"model": model}}
                self.assertEqual(
                    apply_selected_model(turn, "neon")["message"]["model"], expected
                )


class GenerateEventsCorpusPreflightTests(unittest.TestCase):
    def test_missing_zstandard_exits_cleanly_before_mutating_corpus(self) -> None:
        from shared import generate_events_corpus

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            events_corpus = root / "events"
            live_fixture = events_corpus / "01-existing" / "slug" / "sess.jsonl"
            live_fixture.parent.mkdir(parents=True)
            live_fixture.write_text('{"keep": true}\n', encoding="utf-8")
            expected_path = events_corpus / "expected_events.json"
            expected_path.write_text('{"sentinel": 1}\n', encoding="utf-8")
            archive_corpus = root / "events_archive"
            archive_fixture = (
                archive_corpus / "17-turn-ids" / "host1" / "sess.jsonl.zst"
            )
            archive_fixture.parent.mkdir(parents=True)
            archive_fixture.write_bytes(b"zst-sentinel")

            stderr = io.StringIO()
            with (
                patch.object(generate_events_corpus, "EVENTS_CORPUS", events_corpus),
                patch.object(generate_events_corpus, "EXPECTED_PATH", expected_path),
                patch.object(generate_events_corpus, "ARCHIVE_CORPUS", archive_corpus),
                patch.dict(sys.modules, {"zstandard": None}),
                patch.object(sys, "stderr", stderr),
                self.assertRaises(SystemExit) as exit_context,
            ):
                generate_events_corpus.main()

            self.assertEqual(exit_context.exception.code, 1)
            self.assertIn("zstandard", stderr.getvalue())
            self.assertEqual(
                live_fixture.read_text(encoding="utf-8"), '{"keep": true}\n'
            )
            self.assertEqual(
                expected_path.read_text(encoding="utf-8"), '{"sentinel": 1}\n'
            )
            self.assertEqual(archive_fixture.read_bytes(), b"zst-sentinel")


if __name__ == "__main__":
    unittest.main()
