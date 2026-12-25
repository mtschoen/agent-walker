"""The legacy bench CLI rejects nonpositive --runs before any corpus work."""

from __future__ import annotations

import io
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

SHARED = Path(__file__).resolve().parent.parent / "shared"
if str(SHARED) not in sys.path:
    sys.path.insert(0, str(SHARED))

import bench  # noqa: E402


class RunsArgumentTests(unittest.TestCase):
    def parse(self, runs: str) -> tuple[int | None, str]:
        """Run main() with --runs; return (exit code or None, stderr)."""
        stop = RuntimeError("reached corpus generation")
        stderr = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["bench.py", "--runs", runs, "go"]),
            mock.patch.object(bench, "ensure_corpus", side_effect=stop),
            redirect_stderr(stderr),
        ):
            try:
                bench.main()
            except SystemExit as exit_error:
                return exit_error.code, stderr.getvalue()
            except RuntimeError:
                return None, stderr.getvalue()
        return None, stderr.getvalue()

    def test_rejects_zero(self):
        code, message = self.parse("0")
        self.assertEqual(code, 2)
        self.assertIn("--runs", message)

    def test_rejects_negative(self):
        code, message = self.parse("-1")
        self.assertEqual(code, 2)
        self.assertIn("--runs", message)

    def test_accepts_one(self):
        code, _ = self.parse("1")
        self.assertIsNone(code)  # got past parsing to corpus generation


if __name__ == "__main__":
    unittest.main()
