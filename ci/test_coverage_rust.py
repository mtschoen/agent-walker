from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

SHARED_DIRECTORY = Path(__file__).resolve().parent.parent / "shared"
if str(SHARED_DIRECTORY) not in sys.path:
    sys.path.insert(0, str(SHARED_DIRECTORY))

import coverage_llvm
import coverage_rust


def export_of(*files: Path) -> str:
    """An llvm-cov export with one uncovered line in each file."""
    functions = [
        {"filenames": [str(file)], "regions": [[1, 1, 1, 2, 0, 0, 0, 0]]}
        for file in files
    ]
    return json.dumps({"data": [{"functions": functions}]})


class IntegrationTestExclusionTests(unittest.TestCase):
    def test_integration_test_lines_are_not_counted(self) -> None:
        integration_test = coverage_rust.RUST_DIR / "tests" / "closed_stdout.rs"
        product = coverage_rust.RUST_DIR / "src" / "usage.rs"
        covered, total, files = coverage_llvm.llvm_lines_excluding_tests(
            export_of(integration_test, product),
            coverage_rust._rust_test_module_starts(),
        )
        self.assertEqual((covered, total), (0, 1))
        self.assertEqual([name for name, _, _ in files], ["usage.rs"])


if __name__ == "__main__":
    unittest.main()
