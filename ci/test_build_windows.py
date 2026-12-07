import os
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shared.process_safe import run_captured  # noqa: E402
from ci.test_install_scripts import HANG_GUARD_SECONDS  # noqa: E402

SCRIPT = ROOT / "ci" / "build-windows.ps1"


@unittest.skipUnless(os.name == "nt", "exercises the Windows build launcher")
class BuildWindowsTests(unittest.TestCase):
    def test_failed_build_is_named_alongside_successful_build(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fixtures = Path(directory)
            (fixtures / "cargo.cmd").write_text(
                "@echo off\r\necho fixture cargo failed\r\nexit /b 7\r\n",
                encoding="utf-8",
            )
            (fixtures / "go.cmd").write_text(
                "@echo off\r\necho fixture go succeeded\r\nexit /b 0\r\n",
                encoding="utf-8",
            )
            environment = {
                **os.environ,
                "PATH": str(fixtures) + os.pathsep + os.environ["PATH"],
                "RUN_RUST": "true",
                "RUN_CPP": "false",
                "RUN_GO": "true",
                "RUN_ZIG": "false",
            }

            completed = run_captured(
                [
                    "pwsh",
                    "-NoProfile",
                    "-NonInteractive",
                    "-File",
                    str(SCRIPT),
                ],
                check=False,
                encoding="utf-8",
                env=environment,
                timeout=HANG_GUARD_SECONDS,
            )

            output = completed.stdout + completed.stderr
            self.assertEqual(completed.returncode, 1, output)
            self.assertIn("::error::Build failed: Rust", output)
            self.assertIn("Rust: exit 7", output)
            self.assertIn("Go: exit 0", output)
            self.assertIn("fixture cargo failed", output)
            self.assertIn("fixture go succeeded", output)
