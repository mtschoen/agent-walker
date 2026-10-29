import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shared.process_safe import run_captured  # noqa: E402


class InstallScriptTests(unittest.TestCase):
    def test_posix_installer_adds_search_cli_and_preserves_native_alias(self) -> None:
        script = (ROOT / "install.sh").read_text(encoding="utf-8")

        for expected in (
            "search/session_search.py",
            "search/opencode_search.py",
            "shared/process_safe.py",
            "agent-walker-search",
            "claude-walker",
            "--period 86400 --win-start 0",
            "find_python",
        ):
            self.assertIn(expected, script)
        for removed in ("claude mcp", "mcp~=", ".venv", "register_mcp", "--project"):
            self.assertNotIn(removed, script)

    def _discover_python(self, executable_names: list[str]) -> str:
        bash = shutil.which("bash")
        if bash is None:
            self.skipTest("bash is not available")
        script = (ROOT / "install.sh").read_text(encoding="utf-8")
        start = script.index("find_python() {")
        function_source = script[start : script.index("\n}\n", start) + 3]
        with tempfile.TemporaryDirectory() as directory:
            for name in executable_names:
                stub = Path(directory) / name
                stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8", newline="\n")
                stub.chmod(0o755)
            completed = run_captured(
                [bash, "-c", function_source + "\nfind_python"],
                env={**os.environ, "PATH": directory},
                timeout=10.0,
            )
            discovered = completed.stdout.strip()
            self.assertEqual(completed.returncode, 0, completed.stderr)
            return Path(discovered).name

    def test_posix_installer_discovers_python_exposed_as_python3(self) -> None:
        self.assertEqual(self._discover_python(["python3", "python"]), "python3")

    def test_posix_installer_discovers_python_exposed_only_as_python(self) -> None:
        self.assertEqual(self._discover_python(["python"]), "python")

    def test_posix_installer_discovers_python_exposed_only_as_versioned(self) -> None:
        self.assertEqual(self._discover_python(["python3.13"]), "python3.13")

    def test_windows_installer_adds_search_cli_and_preserves_native_alias(self) -> None:
        script = (ROOT / "install.bat").read_text(encoding="utf-8")

        for expected in (
            "search\\session_search.py",
            "search\\opencode_search.py",
            "shared\\process_safe.py",
            "agent-walker-search.py",
            "agent-walker-search.bat",
            'call "%INSTALL_DIR%\\agent-walker-search.bat" --help',
            "claude-walker",
            "--period 86400 --win-start 0",
        ):
            self.assertIn(expected, script)
        for removed in ("claude mcp", "mcp~=", ".venv", "register_mcp", "--project"):
            self.assertNotIn(removed, script)

    def test_session_search_skill_teaches_the_cli(self) -> None:
        skill_path = ROOT / "skills" / "session-search" / "SKILL.md"
        self.assertTrue(skill_path.is_file())
        skill = skill_path.read_text(encoding="utf-8")

        self.assertIn("name: session-search", skill)
        self.assertIn("description: Use when", skill)
        self.assertIn("earlier conversation", skill)
        self.assertIn("what was decided before", skill)
        self.assertIn("past agent session", skill)
        self.assertIn("agent-walker-search --query", skill)
        self.assertIn("--providers", skill)
        self.assertIn("--limit", skill)
        self.assertIn("--json", skill)


if __name__ == "__main__":
    unittest.main()
