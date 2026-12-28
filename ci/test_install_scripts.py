from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shared.process_safe import ProcessResult, run_captured  # noqa: E402

# Generous ceiling that only catches a hung shell, never a slow healthy one.
HANG_GUARD_SECONDS = 300.0


class InstallScriptTests(unittest.TestCase):
    def test_posix_installer_adds_search_cli_without_an_alias(self) -> None:
        script = (ROOT / "install.sh").read_text(encoding="utf-8")

        for expected in (
            "search/session_search.py",
            "search/opencode_search.py",
            "shared/process_safe.py",
            "agent-walker-search",
            "find_python",
        ):
            self.assertIn(expected, script)
        # The cost smoke walks an empty temporary root, never the real
        # transcripts, and that root exists before the first smoke runs.
        cost_smoke = (
            '--period 86400 --win-start 0 --projects-root "$smoke_root" --no-config'
        )
        self.assertIn(cost_smoke, script)
        self.assertLess(
            script.index('smoke_root="$(mktemp -d)"'), script.index(cost_smoke)
        )
        self.assertNotIn('cp "$walker_bin"', script)
        for removed in (
            "claude mcp",
            "mcp~=",
            ".venv",
            "register_mcp",
            "--project ",
            "--project=",
        ):
            self.assertNotIn(removed, script)

    def _run_installer_functions(
        self,
        command: str,
        path: str,
        working_directory: Path,
        variables: dict[str, str] | None = None,
    ) -> str:
        """Run install.sh's helper functions in bash and return stdout."""
        bash = shutil.which("bash")
        if bash is None:
            self.skipTest("bash is not available")
        script = (ROOT / "install.sh").read_text(encoding="utf-8")
        sources = []
        for name in (
            "skip_cpp",
            "build_cpp",
            "find_python",
            "install_walker_binary",
            "remove_legacy_alias",
            "absolute_path",
            "shell_quote",
            "write_search_launcher",
        ):
            start = script.index(f"{name}() {{")
            sources.append(script[start : script.index("\n}\n", start) + 3])
        completed = run_captured(
            [bash, "-c", "\n".join(sources) + "\n" + command],
            env={**os.environ, **(variables or {}), "PATH": path},
            cwd=str(working_directory),
            timeout=HANG_GUARD_SECONDS,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return completed.stdout

    @pytest.mark.os_specific
    @unittest.skipUnless(os.name == "posix", "exercises POSIX PATH and exec semantics")
    def test_posix_installer_builds_cpp_with_the_tools_present(self) -> None:
        makefiles = "CMAKE_GENERATOR:INTERNAL=Unix Makefiles\n"
        ninja = "CMAKE_GENERATOR:INTERNAL=Ninja\n"
        configure = "-S cpp -B {} {}-DCMAKE_BUILD_TYPE=Release"
        cases = (
            # tools on PATH, cached generator, build directory, generator flag
            (("make", "ninja"), None, "cpp/build", ""),
            (("ninja",), None, "cpp/build", "-G Ninja "),
            (("ninja",), ninja, "cpp/build", "-G Ninja "),
            (("ninja",), makefiles, "cpp/build-ninja", "-G Ninja "),
        )
        for tools, cache, build_directory, flag in cases:
            with self.subTest(tools=tools, cache=cache):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory).resolve()
                    for tool in tools:
                        self._write_stub(root / "tools" / tool, "exit 0")
                    self._write_stub(root / "tools" / "cmake", 'echo "$*" >> calls.log')
                    built = root / build_directory / "walker"
                    built.parent.mkdir(parents=True)
                    built.write_bytes(b"")
                    cache_file = root / "cpp" / "build" / "CMakeCache.txt"
                    if cache is not None:
                        cache_file.parent.mkdir(parents=True, exist_ok=True)
                        cache_file.write_text(cache, encoding="utf-8")
                    output = self._run_installer_functions(
                        "build_cpp",
                        str(root / "tools"),
                        root,
                        {"CMAKE_GENERATOR": ""},
                    )
                    self.assertEqual(output.strip(), f"{build_directory}/walker")
                    calls = (root / "calls.log").read_text(encoding="utf-8")
                    self.assertEqual(
                        calls.splitlines()[0],
                        configure.format(build_directory, flag),
                    )
                    if cache is not None:
                        self.assertEqual(cache_file.read_text("utf-8"), cache)

    @pytest.mark.os_specific
    @unittest.skipUnless(os.name == "posix", "exercises POSIX PATH and exec semantics")
    def test_posix_installer_says_why_cpp_was_skipped(self) -> None:
        cases = (
            ({}, "cmake not found"),
            ({"cmake": "exit 0"}, "neither make nor ninja found"),
            ({"cmake": "exit 1", "ninja": "exit 0"}, "no C compiler"),
            (
                {"cmake": "exit 1", "ninja": "exit 0", "cc": "exit 0"},
                "cmake configure failed (see the output above)",
            ),
        )
        for stubs, reason in cases:
            with self.subTest(reason=reason):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory).resolve()
                    (root / "tools").mkdir()
                    for name, body in stubs.items():
                        self._write_stub(root / "tools" / name, body)
                    output = self._run_installer_functions(
                        "build_cpp 2>&1 || true",
                        str(root / "tools"),
                        root,
                        {"CC": "", "CMAKE_GENERATOR": ""},
                    )
                    self.assertIn("C++ walker skipped: ", output)
                    self.assertIn(reason, output)

    @staticmethod
    def _write_stub(path: Path, body: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"#!/bin/sh\n{body}\n".encode("utf-8"))
        path.chmod(0o755)

    def _run_search_wrapper(
        self, root: Path, interpreters: dict[str, str]
    ) -> ProcessResult:
        """Run the Git Bash launcher with only the given stub interpreters."""
        bash = shutil.which("bash")
        located = shutil.which("dirname")
        if bash is None or located is None:
            self.skipTest("bash or dirname is not available")
        tools = root / "tools"
        tools.mkdir()
        (tools / "dirname").symlink_to(located)
        for name, body in interpreters.items():
            self._write_stub(tools / name, body)
        wrapper = root / "agent-walker-search"
        shutil.copy(ROOT / "search" / "agent-walker-search.sh", wrapper)
        script = root / "agent-walker-search.py"
        script.write_text("print('searched')", encoding="utf-8")
        return run_captured(
            [bash, str(wrapper)],
            env={**os.environ, "PATH": str(tools)},
            timeout=HANG_GUARD_SECONDS,
        )

    @pytest.mark.os_specific
    @unittest.skipUnless(os.name == "posix", "exercises POSIX PATH and exec semantics")
    def test_search_wrapper_accepts_the_python_running_this_suite(self) -> None:
        launcher = f'[ "$1" = -3 ] && shift\nexec "{sys.executable}" "$@"'
        with tempfile.TemporaryDirectory() as directory:
            completed = self._run_search_wrapper(Path(directory), {"py": launcher})
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "searched")

    @pytest.mark.os_specific
    @unittest.skipUnless(os.name == "posix", "exercises POSIX PATH and exec semantics")
    def test_search_wrapper_reports_when_no_python_is_supported(self) -> None:
        # Both stubs fail the version probe the way an old interpreter does.
        with tempfile.TemporaryDirectory() as directory:
            completed = self._run_search_wrapper(
                Path(directory), {"py": "exit 1", "python": "exit 1"}
            )
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(completed.stdout, "")
        self.assertEqual(
            completed.stderr.splitlines(),
            [
                "agent-walker-search: no Python 3.9 or newer found "
                "(tried py -3, python); install Python 3.9 or newer."
            ],
        )

    @pytest.mark.os_specific
    @unittest.skipUnless(os.name == "nt", "exercises cmd.exe batch transfer")
    def test_batch_launcher_falls_back_from_a_batch_py_shim(self) -> None:
        # A batch file run without `call` never returns, so a `py` shim that
        # fails the version probe would end the launcher before the fallback.
        command = Path(os.environ["SYSTEMROOT"]) / "System32" / "cmd.exe"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tools = root / "tools"
            tools.mkdir()
            (tools / "py.bat").write_text("@exit /b 1\n", encoding="utf-8")
            (tools / "python.bat").write_text(
                '@if "%~1"=="-c" exit /b 0\n@echo searched\n', encoding="utf-8"
            )
            wrapper = root / "agent-walker-search.bat"
            shutil.copy(ROOT / "search" / "agent-walker-search.bat", wrapper)
            completed = run_captured(
                [str(command), "/d", "/c", str(wrapper)],
                env={**os.environ, "PATH": str(tools)},
                cwd=str(root),
                timeout=HANG_GUARD_SECONDS,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "searched")

    @pytest.mark.os_specific
    @unittest.skipUnless(os.name == "nt", "exercises Git Bash argument conversion")
    def test_search_wrapper_passes_the_query_unconverted_from_git_bash(self) -> None:
        # Git Bash rewrites slash-bearing arguments to Windows paths when it
        # starts a native program, which would change the text searched for.
        git = shutil.which("git")
        if git is None:
            self.skipTest("git is not available")
        usr_bins = [parent / "usr" / "bin" for parent in Path(git).parents]
        usr_bin = next(
            (path for path in usr_bins if (path / "bash.exe").is_file()), None
        )
        if usr_bin is None:
            self.skipTest("Git Bash is not available")
        # "/c" is also how the script's own directory starts under Git Bash.
        arguments = ["--query", "/c", "--query=/wrap", "--query", "key=/tmp"]
        interpreter = Path(sys.executable).as_posix()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_stub(
                root / "tools" / "py",
                f'[ "$1" = -3 ] && shift\nexec "{interpreter}" "$@"',
            )
            wrapper = root / "agent-walker-search"
            shutil.copy(ROOT / "search" / "agent-walker-search.sh", wrapper)
            (root / "agent-walker-search.py").write_text(
                "import json, sys\nprint(json.dumps(sys.argv[1:]))", encoding="utf-8"
            )
            completed = run_captured(
                [str(usr_bin / "bash.exe"), wrapper.as_posix(), *arguments],
                env={**os.environ, "PATH": f"{root / 'tools'}{os.pathsep}{usr_bin}"},
                timeout=HANG_GUARD_SECONDS,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout), arguments)

    @pytest.mark.os_specific
    @unittest.skipUnless(os.name == "nt", "exercises cmd.exe batch transfer")
    def test_windows_installer_continues_past_batch_shim_build_tools(self) -> None:
        # A batch file run without `call` never returns, so a `cmake`, `go` or
        # `cargo` shim would abandon its build routine partway.
        script = (ROOT / "install.bat").read_text(encoding="utf-8")
        builders = script[script.index("\n:build_cpp\n") :]
        system32 = Path(os.environ["SYSTEMROOT"]) / "System32"
        cases = (
            ("cpp", "cmake", "cpp\\build\\walker.exe", ["cmake -S", "cmake --build"]),
            ("go", "go", "go\\walker.exe", ["go build"]),
            ("rust", "cargo", "rust\\target\\release\\walker.exe", ["cargo build"]),
        )
        for language, tool, binary, expected_calls in cases:
            with self.subTest(language=language):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    tools = root / "tools"
                    tools.mkdir()
                    (tools / f"{tool}.bat").write_text(
                        f'@>>"%STUB_LOG%" echo {tool} %1\n@exit /b 0\n',
                        encoding="utf-8",
                    )
                    built = root.joinpath(*binary.split("\\"))
                    built.parent.mkdir(parents=True)
                    built.write_bytes(b"")
                    harness = root / "harness.bat"
                    harness.write_text(
                        f"@echo off\ncall :build_{language}\n"
                        "echo %WALKER_BIN%\nexit /b 0\n" + builders,
                        encoding="utf-8",
                    )
                    log = root / "calls.log"
                    completed = run_captured(
                        [str(system32 / "cmd.exe"), "/d", "/c", str(harness)],
                        env={
                            **os.environ,
                            "PATH": f"{tools}{os.pathsep}{system32}",
                            "STUB_LOG": str(log),
                            "WALKER_BIN": "",
                        },
                        cwd=str(root),
                        timeout=HANG_GUARD_SECONDS,
                    )
                    self.assertEqual(completed.returncode, 0, completed.stderr)
                    self.assertEqual(completed.stdout.strip(), binary)
                    self.assertEqual(
                        log.read_text(encoding="utf-8").splitlines(), expected_calls
                    )

    def test_windows_installer_calls_each_build_tool(self) -> None:
        # The behaviour test above needs cmd.exe; this holds on every host.
        script = (ROOT / "install.bat").read_text(encoding="utf-8")

        for expected in (
            "\ncall cmake -S cpp ",
            "\ncall cmake --build ",
            "\ncall go build ",
            "\ncall cargo build ",
        ):
            self.assertIn(expected, script)

    @pytest.mark.os_specific
    @unittest.skipUnless(os.name == "posix", "exercises POSIX PATH and exec semantics")
    def test_posix_installer_discovers_an_absolute_supported_python(self) -> None:
        cases = (
            (["python3", "python"], "bin", "python3"),
            (["python"], "bin", "python"),
            (["python3.13"], "bin", "python3.13"),
            (["python"], "relative", "python"),
        )
        for executable_names, layout, expected_name in cases:
            with self.subTest(names=executable_names, layout=layout):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory).resolve()
                    interpreters = root / "interpreters"
                    for name in executable_names:
                        self._write_stub(interpreters / name, "exit 0")
                    # Only the stubs and the helpers' own tools are on PATH,
                    # so the host's real interpreter cannot win discovery.
                    tools = root / "tools"
                    tools.mkdir()
                    for tool in ("dirname", "basename"):
                        located = shutil.which(tool)
                        if located is None:
                            self.skipTest(f"{tool} is not available")
                        (tools / tool).symlink_to(located)
                    path_entry = (
                        "interpreters" if layout == "relative" else str(interpreters)
                    )
                    discovered = self._run_installer_functions(
                        "find_python", f"{path_entry}:{tools}", root
                    ).strip()
                    self.assertEqual(discovered, str(interpreters / expected_name))

    @pytest.mark.os_specific
    @unittest.skipUnless(os.name == "posix", "exercises POSIX PATH and exec semantics")
    def test_posix_installer_accepts_the_python_running_this_suite(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            self._write_stub(root / "bin" / "python3", f'exec "{sys.executable}" "$@"')
            for tool in ("dirname", "basename"):
                located = shutil.which(tool)
                if located is None:
                    self.skipTest(f"{tool} is not available")
                (root / "bin" / tool).symlink_to(located)
            discovered = self._run_installer_functions(
                "find_python", str(root / "bin"), root
            ).strip()
        self.assertEqual(discovered, str(root / "bin" / "python3"))

    @pytest.mark.os_specific
    @unittest.skipUnless(os.name == "posix", "exercises POSIX file semantics")
    def test_posix_installer_replaces_the_binary_without_writing_through_it(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            built = root / "built"
            built.write_text("new", encoding="utf-8")
            install_dir = root / "home" / ".local" / "bin"
            install_dir.mkdir(parents=True)
            target = install_dir / "agent-walker"
            target.write_text("old", encoding="utf-8")
            running = target.open(encoding="utf-8")  # stands in for a running image
            try:
                self._run_installer_functions(
                    'install_walker_binary "$BUILT" "$TARGET"',
                    os.environ.get("PATH", ""),
                    root,
                    {"BUILT": str(built), "TARGET": str(target)},
                )
                self.assertEqual(running.read(), "old")
            finally:
                running.close()
            self.assertEqual(target.read_text(encoding="utf-8"), "new")
            self.assertTrue(os.access(target, os.X_OK))
            self.assertEqual(
                sorted(path.name for path in install_dir.iterdir()), ["agent-walker"]
            )

    @pytest.mark.os_specific
    @unittest.skipUnless(os.name == "posix", "exercises POSIX file semantics")
    def test_posix_installer_removes_a_leftover_alias_and_tolerates_absence(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            install_dir = root / "home" / ".local" / "bin"
            install_dir.mkdir(parents=True)
            kept = install_dir / "agent-walker"
            kept.write_text("binary", encoding="utf-8")
            for name in ("claude-walker", "claude-walker.exe"):
                (install_dir / name).write_text("old alias", encoding="utf-8")
            for _ in range(2):  # the second pass finds nothing to remove
                self._run_installer_functions(
                    'remove_legacy_alias "$INSTALL_DIR"',
                    os.environ.get("PATH", ""),
                    root,
                    {"INSTALL_DIR": str(install_dir)},
                )
            self.assertEqual(
                [path.name for path in install_dir.iterdir()], ["agent-walker"]
            )

    @pytest.mark.os_specific
    @unittest.skipUnless(os.name == "posix", "exercises POSIX PATH and exec semantics")
    def test_posix_installer_launcher_passes_paths_literally(self) -> None:
        hostile = 'dir $(touch subst_marker) `touch tick_marker` it\'s "quoted" $USER'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            interpreter = root / hostile / "python3"
            self._write_stub(
                interpreter, 'for argument in "$@"; do echo "$argument"; done'
            )
            script = root / hostile / "agent-walker-search.py"
            script.write_text("", encoding="utf-8")
            launcher = root / "agent-walker-search"
            elsewhere = root / "elsewhere"
            elsewhere.mkdir()
            output = self._run_installer_functions(
                'write_search_launcher "$LAUNCHER" "$INTERPRETER" "$SCRIPT"',
                os.environ.get("PATH", ""),
                root,
                {
                    "LAUNCHER": str(launcher),
                    "INTERPRETER": str(interpreter),
                    "SCRIPT": str(script),
                },
            )
            self.assertEqual(output, "")
            completed = run_captured(
                [str(launcher), "--query", "x"],
                cwd=str(elsewhere),
                timeout=HANG_GUARD_SECONDS,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(
                completed.stdout.splitlines(), [str(script), "--query", "x"]
            )
            for marker in ("subst_marker", "tick_marker"):
                self.assertEqual(list(root.rglob(marker)), [])

    def test_windows_installer_adds_search_cli_without_an_alias(self) -> None:
        script = (ROOT / "install.bat").read_text(encoding="utf-8")

        for expected in (
            "search\\session_search.py",
            "search\\opencode_search.py",
            "shared\\process_safe.py",
            "agent-walker-search.py",
            "agent-walker-search.bat",
            'call "%INSTALL_DIR%\\agent-walker-search.bat" --help',
            'if not exist "%INSTALL_DIR%\\claude-walker.exe\\*" del /F /Q "%INSTALL_DIR%\\claude-walker.exe"',
        ):
            self.assertIn(expected, script)
        self.assertNotIn(
            'copy /Y "%WALKER_BIN%" "%INSTALL_DIR%\\claude-walker.exe"', script
        )
        cost_smoke = (
            '--period 86400 --win-start 0 --projects-root "%SMOKE_ROOT%" --no-config'
        )
        self.assertIn(cost_smoke, script)
        self.assertLess(script.index('mkdir "%SMOKE_ROOT%"'), script.index(cost_smoke))
        # A stray control byte (a BEL once replaced a backslash-a) breaks cmd
        # parsing silently; only TAB, LF and CR belong in the file.
        raw = (ROOT / "install.bat").read_bytes()
        self.assertEqual(
            [byte for byte in raw if byte < 0x20 and byte not in (9, 10, 13)], []
        )
        for removed in (
            "claude mcp",
            "mcp~=",
            ".venv",
            "register_mcp",
            "--project ",
            "--project=",
        ):
            self.assertNotIn(removed, script)

    @pytest.mark.os_specific
    @unittest.skipUnless(os.name == "nt", "exercises cmd file deletion semantics")
    def test_windows_installer_removes_only_a_leftover_alias_file(self) -> None:
        script = (ROOT / "install.bat").read_text(encoding="utf-8")
        start = script.index('if exist "%INSTALL_DIR%\\claude-walker.exe" (')
        end = script.index("\n)", start) + 2
        cleanup = script[start:end]
        with tempfile.TemporaryDirectory() as directory:
            install_dir = Path(directory)
            cleanup_script = install_dir / "cleanup.bat"
            cleanup_script.write_text("@echo off\n" + cleanup + "\n", encoding="utf-8")
            alias = install_dir / "claude-walker.exe"
            alias.write_text("old alias", encoding="utf-8")
            alias.chmod(stat.S_IREAD)
            completed = run_captured(
                ["cmd", "/d", "/c", str(cleanup_script)],
                env={**os.environ, "INSTALL_DIR": str(install_dir)},
                timeout=HANG_GUARD_SECONDS,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertFalse(alias.exists())

            alias.mkdir()
            sentinel = alias / "keep.txt"
            sentinel.write_text("not an installer-owned file", encoding="utf-8")
            completed = run_captured(
                ["cmd", "/d", "/c", str(cleanup_script)],
                env={**os.environ, "INSTALL_DIR": str(install_dir)},
                timeout=HANG_GUARD_SECONDS,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(
                sentinel.read_text(encoding="utf-8"), "not an installer-owned file"
            )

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
