"""Tests for the seeded perf corpus generator and its extra roots."""

import hashlib
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SHARED = Path(__file__).resolve().parent.parent / "shared"
if str(SHARED) not in sys.path:
    sys.path.insert(0, str(SHARED))

import bench_board  # noqa: E402
import generate_perf_corpus  # noqa: E402
import perf_corpus_roots  # noqa: E402

# Hashes of a small base corpus (seed 1234, 256 KiB, 64 KiB dense beacon
# session) produced by the generator BEFORE the extra roots existed. Pinned
# totals elsewhere depend on the base corpus, so adding or resizing sibling
# roots must never move these.
BASE_TREE_SHA256 = "88a898e04a6b014fd588871816bc23fffc0563ba7c13e9cfb7c65d935e2fdcac"
BEACON_TREE_SHA256 = "1acafe85ed823c9a374b72d6ff1e8f04c3cc7278a77e6be6e3e50df2b8f1540d"
SMALL_ROOT_BYTES = 48 * 1024

try:
    import zstandard
except ImportError:  # pragma: no cover - depends on the host toolchain
    zstandard = None


def tree_sha256(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        relative = path.relative_to(root).as_posix()
        if relative == "manifest.json":
            continue
        digest.update(relative.encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def generate_small(parent: Path, *, archive_bytes: int, codex_bytes: int) -> dict:
    out = parent / "corpus-perf"
    out.mkdir()
    return generate_perf_corpus.generate(
        out,
        256 * 1024,
        1234,
        beacon_session_bytes=64 * 1024,
        archive_bytes=archive_bytes,
        codex_bytes=codex_bytes,
    )


class BaseCorpusStabilityTest(unittest.TestCase):
    def test_base_and_beacon_roots_match_pre_extra_hashes(self):
        for archive_bytes in (0, SMALL_ROOT_BYTES if zstandard else 0):
            with self.subTest(archive_bytes=archive_bytes):
                with tempfile.TemporaryDirectory() as directory:
                    parent = Path(directory)
                    generate_small(
                        parent, archive_bytes=archive_bytes, codex_bytes=archive_bytes
                    )
                    self.assertEqual(
                        tree_sha256(parent / "corpus-perf"), BASE_TREE_SHA256
                    )
                    self.assertEqual(
                        tree_sha256(parent / "corpus-perf-beacons"),
                        BEACON_TREE_SHA256,
                    )


@unittest.skipUnless(zstandard, "zstandard module not installed")
class ExtraRootsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.parent = Path(cls.directory.name)
        cls.manifest = generate_small(
            cls.parent, archive_bytes=SMALL_ROOT_BYTES, codex_bytes=SMALL_ROOT_BYTES
        )
        cls.extra = cls.parent / "corpus-perf-extra"

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def test_manifest_names_every_extra_root(self):
        self.assertEqual(self.manifest["archive_root"], str(self.extra / "archive"))
        self.assertEqual(self.manifest["codex_root"], str(self.extra / "codex"))
        self.assertEqual(self.manifest["empty_root"], str(self.extra / "empty"))
        self.assertEqual(self.manifest["codex_home"], str(self.extra / "home"))
        written = json.loads(
            (self.parent / "corpus-perf" / "manifest.json").read_text("utf-8")
        )
        self.assertEqual(written["codex_root"], self.manifest["codex_root"])

    def test_archive_root_is_host_dirs_of_zstd_claude_sessions(self):
        files = sorted((self.extra / "archive").rglob("*.zst"))
        self.assertEqual(len(files), self.manifest["archive_file_count"])
        self.assertGreater(len(files), 0)
        raw_total = 0
        decompressor = zstandard.ZstdDecompressor()
        for path in files:
            relative = path.relative_to(self.extra / "archive").parts
            self.assertIn(relative[0], perf_corpus_roots.ARCHIVE_HOSTS)
            self.assertTrue(path.name.endswith(".jsonl.zst"))
            if len(relative) == 5:
                self.assertEqual(relative[3], "subagents")
            else:
                self.assertEqual(len(relative), 3)
            raw = decompressor.decompress(path.read_bytes())
            raw_total += len(raw)
            first = json.loads(raw.splitlines()[0])
            self.assertIn("timestamp", first)
        self.assertEqual(raw_total, self.manifest["archive_raw_bytes"])
        self.assertGreaterEqual(raw_total, SMALL_ROOT_BYTES)

    def test_codex_root_uses_dated_rollouts_with_session_meta_first(self):
        files = sorted((self.extra / "codex").rglob("*.jsonl"))
        self.assertEqual(len(files), self.manifest["codex_file_count"])
        pattern = re.compile(
            r"^\d{4}/\d{2}/\d{2}/rollout-[0-9T-]+-[0-9a-f-]{36}\.jsonl$"
        )
        for path in files:
            relative = path.relative_to(self.extra / "codex").as_posix()
            self.assertRegex(relative, pattern)
            first = json.loads(path.read_text("utf-8").splitlines()[0])
            self.assertEqual(first["type"], "session_meta")
            self.assertIn(first["payload"]["session_id"], path.name)
        text = "".join(path.read_text("utf-8") for path in files)
        self.assertIn(generate_perf_corpus.SEARCH_PATTERN, text)

    def test_home_config_tags_the_codex_root(self):
        config = json.loads(
            (self.extra / "home" / ".claude" / "walker-roots.json").read_text("utf-8")
        )
        self.assertEqual(
            config,
            {"extra_roots": [{"path": self.manifest["codex_root"], "format": "codex"}]},
        )
        self.assertEqual(list((self.extra / "empty").iterdir()), [])

    def test_extra_roots_are_deterministic_for_a_seed(self):
        with tempfile.TemporaryDirectory() as directory:
            generate_small(
                Path(directory),
                archive_bytes=SMALL_ROOT_BYTES,
                codex_bytes=SMALL_ROOT_BYTES,
            )
            again = Path(directory) / "corpus-perf-extra"
            for name in ("archive", "codex"):
                with self.subTest(root=name):
                    self.assertEqual(
                        tree_sha256(again / name), tree_sha256(self.extra / name)
                    )

    def test_board_requires_local_roots_and_matching_codex_config(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            manifest = generate_small(parent, archive_bytes=1, codex_bytes=1)
            corpus = parent / "corpus-perf"
            bench_board.check_board_corpus(manifest, corpus)
            with self.assertRaisesRegex(bench_board.BoardError, "extra_root"):
                bench_board.check_board_corpus(manifest, parent / "moved")
            config = Path(manifest["codex_home"]) / ".claude" / "walker-roots.json"
            config.write_text(
                json.dumps(
                    {"extra_roots": [{"path": str(parent / "old"), "format": "codex"}]}
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(bench_board.BoardError, "Codex root"):
                bench_board.check_board_corpus(manifest, corpus)
            Path(manifest["empty_root"]).rmdir()
            with self.assertRaisesRegex(bench_board.BoardError, "empty_root"):
                bench_board.check_board_corpus(manifest, corpus)


class EmptyExtraRootsTest(unittest.TestCase):
    def test_zero_sizes_write_no_extra_roots_without_zstandard(self):
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.dict(sys.modules, {"zstandard": None}):
                manifest = generate_small(
                    Path(directory), archive_bytes=0, codex_bytes=0
                )
            self.assertEqual(manifest["archive_file_count"], 0)
            self.assertEqual(manifest["codex_file_count"], 0)
            self.assertNotIn("empty_root", manifest)

    def test_extra_workloads_default_to_zero(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "corpus-perf"
            out.mkdir()
            with mock.patch.dict(sys.modules, {"zstandard": None}):
                manifest = generate_perf_corpus.generate(
                    out,
                    256 * 1024,
                    1234,
                    beacon_session_bytes=64 * 1024,
                )
            self.assertEqual(manifest["archive_file_count"], 0)
            self.assertEqual(manifest["codex_file_count"], 0)

    def test_unknown_existing_sibling_is_preserved_before_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "corpus-perf"
            out.mkdir()
            base_notes = out / "notes.txt"
            base_notes.write_text("keep base", encoding="utf-8")
            extra = Path(directory) / "corpus-perf-extra"
            extra.mkdir()
            extra_notes = extra / "notes.txt"
            extra_notes.write_text("keep extra", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Refusing.*corpus-perf-extra"):
                generate_perf_corpus.generate(
                    out,
                    256 * 1024,
                    1234,
                    beacon_session_bytes=64 * 1024,
                    archive_bytes=0,
                    codex_bytes=1,
                )
            self.assertEqual(extra_notes.read_text(encoding="utf-8"), "keep extra")
            self.assertEqual(base_notes.read_text(encoding="utf-8"), "keep base")

    def test_unrelated_sibling_is_ignored_when_no_extra_workload_is_requested(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "corpus-perf"
            extra = Path(directory) / "corpus-perf-extra"
            extra.mkdir()
            extra_notes = extra / "notes.txt"
            extra_notes.write_text("keep extra", encoding="utf-8")
            manifest = generate_perf_corpus.generate(
                out, 256 * 1024, 1234, beacon_session_bytes=64 * 1024
            )
            self.assertEqual(manifest["archive_file_count"], 0)
            self.assertEqual(manifest["codex_file_count"], 0)
            self.assertEqual(
                sorted(path.name for path in extra.iterdir()), ["notes.txt"]
            )
            self.assertEqual(extra_notes.read_text(encoding="utf-8"), "keep extra")

    def test_force_regenerates_a_known_corpus_and_extra_root(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "corpus-perf"
            generate_small(Path(directory), archive_bytes=0, codex_bytes=0)
            argv = [
                "generate_perf_corpus.py",
                "--out",
                str(out),
                "--target-mb",
                "0.25",
                "--beacon-session-mb",
                "0.0625",
                "--force",
            ]
            with (
                mock.patch.object(sys, "argv", argv),
                mock.patch("builtins.print"),
            ):
                generate_perf_corpus.main()
            manifest = json.loads((out / "manifest.json").read_text("utf-8"))
            self.assertEqual(manifest["archive_file_count"], 0)
            self.assertNotIn("empty_root", manifest)

    def test_zero_extra_regeneration_leaves_an_existing_sibling_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "corpus-perf"
            extra = Path(directory) / "corpus-perf-extra"
            generate_small(Path(directory), archive_bytes=0, codex_bytes=1)
            before = tree_sha256(extra)
            manifest = generate_perf_corpus.generate(
                out,
                256 * 1024,
                1234,
                beacon_session_bytes=64 * 1024,
                replace_extra=True,
            )
            self.assertNotIn("extra_root", manifest)
            self.assertEqual(manifest["archive_file_count"], 0)
            self.assertEqual(manifest["codex_file_count"], 0)
            self.assertEqual(tree_sha256(extra), before)

    def test_extra_generation_refuses_any_existing_sibling_even_when_forced(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "corpus-perf"
            extra = Path(directory) / "corpus-perf-extra"
            generate_small(Path(directory), archive_bytes=0, codex_bytes=1)
            shutil.rmtree(extra)
            extra.mkdir()
            notes = extra / "notes.txt"
            notes.write_text("keep extra", encoding="utf-8")
            base_before = tree_sha256(out)
            with self.assertRaisesRegex(ValueError, "fresh --out.*move"):
                generate_perf_corpus.generate(
                    out,
                    256 * 1024,
                    1234,
                    beacon_session_bytes=64 * 1024,
                    archive_bytes=0,
                    codex_bytes=1,
                    replace_extra=True,
                )
            self.assertEqual(notes.read_text(encoding="utf-8"), "keep extra")
            self.assertEqual(tree_sha256(out), base_before)

    def run_main(self, out: Path, *extra_args: str) -> None:
        argv = [
            "gen",
            "--out",
            str(out),
            "--target-mb",
            "0.25",
            "--beacon-session-mb",
            "0.0625",
            *extra_args,
        ]
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch("builtins.print"),
        ):
            generate_perf_corpus.main()

    def test_unrelated_out_directory_is_refused_without_force(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "corpus-perf"
            out.mkdir()
            sentinel = out / "notes.txt"
            sentinel.write_text("keep me", encoding="utf-8")
            with self.assertRaises(SystemExit) as raised:
                self.run_main(out)
            self.assertIn("--force", str(raised.exception.code))
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep me")
            self.assertFalse((out / "manifest.json").exists())

    def test_unrelated_beacon_sibling_is_refused_without_force(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "corpus-perf"
            beacons = Path(directory) / "corpus-perf-beacons"
            beacons.mkdir()
            sentinel = beacons / "notes.txt"
            sentinel.write_text("keep me", encoding="utf-8")
            with self.assertRaises(SystemExit) as raised:
                self.run_main(out)
            self.assertIn("--force", str(raised.exception.code))
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep me")
            self.assertFalse(out.exists())
            with self.assertRaisesRegex(ValueError, "beacons.*--force"):
                generate_perf_corpus.generate(
                    out, 256 * 1024, 1234, beacon_session_bytes=64 * 1024
                )
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep me")

    def test_force_replaces_unrelated_out_and_beacon_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "corpus-perf"
            beacons = Path(directory) / "corpus-perf-beacons"
            for root in (out, beacons):
                root.mkdir()
                (root / "notes.txt").write_text("old", encoding="utf-8")
            self.run_main(out, "--force")
            self.assertFalse((out / "notes.txt").exists())
            self.assertFalse((beacons / "notes.txt").exists())
            self.assertTrue((out / "manifest.json").is_file())

    def test_empty_out_directory_is_accepted_without_force(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "corpus-perf"
            out.mkdir()
            self.run_main(out)
            self.assertTrue((out / "manifest.json").is_file())

    def test_existing_manifest_rerun_is_read_only(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "corpus-perf"
            generate_small(Path(directory), archive_bytes=0, codex_bytes=0)
            existing = (out / "manifest.json").read_text("utf-8")
            with (
                mock.patch.object(
                    sys, "argv", ["gen", "--out", str(out), "--archive-mb", "1"]
                ),
                mock.patch.dict(sys.modules, {"zstandard": None}),
                mock.patch("builtins.print") as printed,
                mock.patch.object(generate_perf_corpus, "generate") as generate,
            ):
                generate_perf_corpus.main()
            printed.assert_called_with(existing)
            generate.assert_not_called()

    def test_missing_archive_dependency_leaves_output_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "corpus-perf"
            argv = [
                "gen",
                "--out",
                str(out),
                "--archive-mb",
                "1",
                "--target-mb",
                "0",
                "--beacon-session-mb",
                "0.01",
            ]
            with (
                mock.patch.dict(sys.modules, {"zstandard": None}),
                mock.patch.object(sys, "argv", argv),
            ):
                with self.assertRaises(ImportError):
                    generate_perf_corpus.main()
                self.assertEqual(list(out.parent.iterdir()), [])
                out.mkdir()
                notes = out / "notes"
                notes.touch()
                for force in (False, True):
                    if force:
                        argv.append("--force")
                    with self.assertRaises(ImportError):
                        generate_perf_corpus.main()
                    self.assertTrue(notes.is_file())


if __name__ == "__main__":
    unittest.main()
