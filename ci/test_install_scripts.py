import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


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
        ):
            self.assertIn(expected, script)
        for removed in ("claude mcp", "mcp~=", ".venv", "register_mcp", "--project"):
            self.assertNotIn(removed, script)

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
