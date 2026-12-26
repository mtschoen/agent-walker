"""The suite must test the vendored process_safe, not an installed package."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

SHARED_DIRECTORY = Path(__file__).resolve().parent.parent / "shared"
if str(SHARED_DIRECTORY) not in sys.path:
    sys.path.insert(0, str(SHARED_DIRECTORY))

import process_safe


class ProcessSafeBindingTests(unittest.TestCase):
    def test_bare_name_is_bound_to_the_vendored_copy(self) -> None:
        self.assertEqual(
            Path(process_safe.__file__).resolve(),
            SHARED_DIRECTORY / "process_safe.py",
        )


if __name__ == "__main__":
    unittest.main()
