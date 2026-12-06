from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SHARED_DIRECTORY = Path(__file__).resolve().parent.parent / "shared"
if str(SHARED_DIRECTORY) not in sys.path:
    sys.path.insert(0, str(SHARED_DIRECTORY))

import conformance


class ConformanceEventsTests(unittest.TestCase):
    def test_missing_oracle_fails_supported_implementation_issue_120(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            missing_expected = directory / "expected_events.json"
            dummy_binary = directory / "walker"
            captured_output = io.StringIO()
            with (
                patch.object(conformance, "EVENTS_EXPECTED", missing_expected),
                patch.object(
                    conformance,
                    "run_captured",
                    side_effect=AssertionError("walker must not launch without oracle"),
                ),
                contextlib.redirect_stdout(captured_output),
            ):
                passed = conformance.check_events("rust", dummy_binary)

        diagnostic = captured_output.getvalue()
        self.assertFalse(passed)
        self.assertIn("FAIL", diagnostic)
        self.assertIn("expected_events.json", diagnostic)

    def test_missing_oracle_skips_unsupported_implementation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            missing_expected = directory / "expected_events.json"
            dummy_binary = directory / "walker"
            captured_output = io.StringIO()
            with (
                patch.object(conformance, "EVENTS_EXPECTED", missing_expected),
                patch.object(
                    conformance,
                    "run_captured",
                    side_effect=AssertionError("walker must not launch when skipped"),
                ),
                contextlib.redirect_stdout(captured_output),
            ):
                passed = conformance.check_events("unsupported", dummy_binary)

        diagnostic = captured_output.getvalue()
        self.assertTrue(passed)
        self.assertIn(
            "events subcommand -- skipping (not in IMPLS_WITH_EVENTS)", diagnostic
        )
        self.assertNotIn("FAIL", diagnostic)


if __name__ == "__main__":
    unittest.main()
