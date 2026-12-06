import io
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ci.select_languages import format_outputs, main, select_languages
from shared.process_safe import run_captured

HANG_GUARD_SECONDS = 300.0


class SelectLanguagesTests(unittest.TestCase):
    def test_selects_only_cpp_for_cpp_change(self) -> None:
        self.assertEqual(select_languages(["cpp/main.cpp"]), ("cpp",))

    def test_selects_each_implementation_from_its_directory(self) -> None:
        self.assertEqual(select_languages(["rust/src/main.rs"]), ("rust",))
        self.assertEqual(select_languages(["go/main.go"]), ("go",))
        self.assertEqual(select_languages(["zig/src/main.zig"]), ("zig",))

    def test_selects_all_for_shared_conformance_change(self) -> None:
        self.assertEqual(
            select_languages(["shared/conformance.py"]),
            ("rust", "cpp", "go", "zig"),
        )
        self.assertEqual(
            select_languages(["SPEC.md"]),
            ("rust", "cpp", "go", "zig"),
        )

    def test_selects_all_for_ci_selection_change(self) -> None:
        self.assertEqual(
            select_languages([".gitea/workflows/ci.yml"]),
            ("rust", "cpp", "go", "zig"),
        )
        self.assertEqual(
            select_languages(["ci/select_languages.py"]),
            ("rust", "cpp", "go", "zig"),
        )

    def test_selects_all_when_forced(self) -> None:
        everything = ("rust", "cpp", "go", "zig")
        self.assertEqual(select_languages([], force_all=True), everything)
        self.assertEqual(select_languages(["cpp/main.cpp"], force_all=True), everything)
        self.assertEqual(
            select_languages(["shared/bench.py"], force_all=True), everything
        )

    def test_selects_all_when_diff_fails(self) -> None:
        everything = ("rust", "cpp", "go", "zig")
        self.assertEqual(select_languages([], diff_status=1), everything)
        self.assertEqual(select_languages(["cpp/main.cpp"], diff_status=2), everything)
        self.assertEqual(
            select_languages(["shared/bench.py"], diff_status=1), everything
        )

    def test_selects_all_for_unrecognized_root_change(self) -> None:
        for path in ("install.sh", "search/session_search.py", " docs/fixture.py"):
            with self.subTest(path=path):
                self.assertEqual(select_languages([path]), ("rust", "cpp", "go", "zig"))

    def test_selects_nothing_for_documentation_only_change(self) -> None:
        self.assertEqual(select_languages(["README.md"]), ())
        self.assertEqual(select_languages(["PERF-RESULTS.md", "docs/guide.md"]), ())
        self.assertEqual(select_languages(["cpp/NOTES.md"]), ())
        self.assertEqual(select_languages(["skills/session-search/SKILL.md"]), ())
        self.assertEqual(select_languages(["docs/diagram.png"]), ())

    def test_selects_all_for_contract_and_cross_language_markdown(self) -> None:
        everything = ("rust", "cpp", "go", "zig")
        self.assertEqual(select_languages(["SPEC.md"]), everything)
        self.assertEqual(select_languages(["shared/README.md"]), everything)
        self.assertEqual(select_languages(["ci/NOTES.md"]), everything)
        self.assertEqual(
            select_languages([".gitea/PULL_REQUEST_TEMPLATE.md"]), everything
        )

    def test_documentation_mixed_with_other_paths(self) -> None:
        self.assertEqual(
            select_languages(["README.md", "cpp/main.cpp"]),
            ("cpp",),
        )
        self.assertEqual(
            select_languages(["README.md", "install.sh"]),
            ("rust", "cpp", "go", "zig"),
        )

    def test_selects_all_for_empty_change_set(self) -> None:
        everything = ("rust", "cpp", "go", "zig")
        self.assertEqual(select_languages([]), everything)
        self.assertEqual(select_languages([""]), everything)

    def test_selects_nothing_for_aislop_pin_change(self) -> None:
        self.assertEqual(select_languages([".aislop/fork-commit"]), ())
        self.assertEqual(select_languages([".aislop/config.yml"]), ())

    def test_selects_implementation_for_mixed_aislop_and_code_change(self) -> None:
        self.assertEqual(
            select_languages([".aislop/fork-commit", "cpp/main.cpp"]),
            ("cpp",),
        )

    def test_selects_nothing_for_benchmark_only_changes(self) -> None:
        benchmark_paths = (
            "shared/bench.py",
            "shared/bench_board.py",
            "shared/generate_perf_corpus.py",
            "shared/perf_corpus_roots.py",
            "ci/test_bench_board.py",
            "ci/test_perf_corpus.py",
        )
        for path in benchmark_paths:
            with self.subTest(path=path):
                self.assertEqual(select_languages([path]), ())
        self.assertEqual(select_languages(benchmark_paths), ())
        self.assertEqual(select_languages(["./shared/bench.py"]), ())
        self.assertEqual(
            select_languages(
                ["shared/bench.py", "docs/guide.md", ".aislop/fork-commit"]
            ),
            (),
        )

    def test_selects_ports_for_benchmark_mixed_with_implementations(self) -> None:
        self.assertEqual(
            select_languages(["shared/bench.py", "go/main.go"]),
            ("go",),
        )
        self.assertEqual(
            select_languages(["shared/bench.py", "zig/src/main.zig", "go/main.go"]),
            ("go", "zig"),
        )

    def test_selects_all_for_benchmark_mixed_with_broad_or_adjacent_paths(self) -> None:
        everything = ("rust", "cpp", "go", "zig")
        for other_path in (
            ".gitignore",
            "install.sh",
            "shared/conformance.py",
            "ci/select_languages.py",
            ".gitea/workflows/ci.yml",
            "SPEC.md",
            "shared/bench.py.bak",
            "shared/README.md",
        ):
            with self.subTest(other_path=other_path):
                self.assertEqual(
                    select_languages(["shared/bench.py", other_path]), everything
                )
                self.assertEqual(select_languages([other_path]), everything)

    def test_formats_stable_github_outputs(self) -> None:
        self.assertEqual(
            format_outputs(("cpp", "go")),
            "rust=false\ncpp=true\ngo=true\nzig=false\nany=true\n",
        )
        self.assertEqual(
            format_outputs(()),
            "rust=false\ncpp=false\ngo=false\nzig=false\nany=false\n",
        )

    def _git(self, repo: Path, *arguments: str) -> str:
        result = run_captured(
            ["git", *arguments],
            cwd=str(repo),
            check=True,
            timeout=HANG_GUARD_SECONDS,
        )
        return result.stdout.strip()

    def _select_git_changes(self, repo: Path, base: str) -> str:
        merge_base = self._git(repo, "merge-base", base, "HEAD")
        diff = run_captured(
            ["git", "diff", "--name-only", "--no-renames", "-z", merge_base, "HEAD"],
            cwd=str(repo),
            check=True,
            text=False,
            timeout=HANG_GUARD_SECONDS,
        )
        output = io.StringIO()
        standard_input = io.TextIOWrapper(io.BytesIO(diff.stdout))
        with (
            patch.object(sys, "stdin", standard_input),
            patch.object(sys, "stdout", output),
        ):
            self.assertEqual(main([]), 0)
        return output.getvalue()

    def _init_git_repo(self, repo: Path) -> None:
        self._git(repo, "init", "--quiet")
        self._git(repo, "config", "user.email", "test@example.invalid")
        self._git(repo, "config", "user.name", "Test")

    def test_git_pipeline_selects_source_deleted_by_rename_to_docs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            repo = Path(temporary_directory)
            self._init_git_repo(repo)
            (repo / "cpp").mkdir()
            (repo / "cpp/main.cpp").write_text("int main() {}\n")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "--quiet", "-m", "base")
            base = self._git(repo, "rev-parse", "HEAD")
            (repo / "docs").mkdir()
            (repo / "cpp/main.cpp").rename(repo / "docs/cpp-example.md")
            self._git(repo, "add", "--all")
            self._git(repo, "commit", "--quiet", "-m", "rename")

            self.assertEqual(
                self._select_git_changes(repo, base),
                "rust=false\ncpp=true\ngo=false\nzig=false\nany=true\n",
            )

    def test_git_pipeline_ignores_base_only_changes_and_non_ascii_docs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            repo = Path(temporary_directory)
            self._init_git_repo(repo)
            self._git(repo, "commit", "--quiet", "--allow-empty", "-m", "root")
            (repo / "shared").mkdir()
            (repo / "shared/fixture.txt").write_text("base only\n")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "--quiet", "-m", "base")
            base = self._git(repo, "rev-parse", "HEAD")
            self._git(repo, "checkout", "--quiet", "--detach", "HEAD^")
            (repo / "résumé.md").write_text("documentation\n")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "--quiet", "-m", "docs")

            self.assertEqual(
                self._select_git_changes(repo, base),
                "rust=false\ncpp=false\ngo=false\nzig=false\nany=false\n",
            )

    def test_main_reads_nul_delimited_paths_from_standard_input(self) -> None:
        output = io.StringIO()
        standard_input = io.TextIOWrapper(io.BytesIO(b"cpp/main.cpp\0go/main.go\0"))
        with (
            patch.object(sys, "stdin", standard_input),
            patch.object(sys, "stdout", output),
        ):
            self.assertEqual(main([]), 0)

        self.assertEqual(
            output.getvalue(),
            "rust=false\ncpp=true\ngo=true\nzig=false\nany=true\n",
        )

    def test_main_selects_all_when_diff_status_is_nonzero(self) -> None:
        expected = "rust=true\ncpp=true\ngo=true\nzig=true\nany=true\n"
        for payload, status in ((b"", "1"), (b"cpp/main.cpp\0", "7")):
            with self.subTest(payload=payload, status=status):
                output = io.StringIO()
                standard_input = io.TextIOWrapper(io.BytesIO(payload))
                with (
                    patch.object(sys, "stdin", standard_input),
                    patch.object(sys, "stdout", output),
                ):
                    self.assertEqual(main(["--diff-status", status]), 0)
                self.assertEqual(output.getvalue(), expected)

    def test_script_entry_point_selects_all(self) -> None:
        output = io.StringIO()
        script_path = Path(__file__).with_name("select_languages.py")
        standard_input = io.TextIOWrapper(io.BytesIO())
        with (
            patch.object(sys, "argv", [str(script_path), "--all"]),
            patch.object(sys, "stdin", standard_input),
            patch.object(sys, "stdout", output),
            self.assertRaisesRegex(SystemExit, "^0$"),
        ):
            runpy.run_path(str(script_path), run_name="__main__")

        self.assertEqual(
            output.getvalue(),
            "rust=true\ncpp=true\ngo=true\nzig=true\nany=true\n",
        )


if __name__ == "__main__":
    unittest.main()
