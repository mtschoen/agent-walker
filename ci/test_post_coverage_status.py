from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

import importlib.util

# Load post-coverage-status.py as a module despite the hyphen in the filename.
script_path = Path(__file__).parent / "post-coverage-status.py"
spec = importlib.util.spec_from_file_location("post_coverage_status", script_path)
assert spec and spec.loader
post_coverage_status = importlib.util.module_from_spec(spec)
spec.loader.exec_module(post_coverage_status)


def _valid_summary(
    *,
    rust: tuple[int, int] = (4982, 5000),
    cpp: tuple[int, int] = (3200, 3200),
    go: tuple[int, int] = (4246, 4249),
    zig: tuple[int, int] = (3000, 3000),
) -> dict:
    rows = [
        ("rust", "lines", *rust),
        ("cpp", "lines", *cpp),
        ("go", "statements", *go),
        ("zig", "lines", *zig),
    ]
    cov = sum(c for _, _, c, _ in rows)
    tot = sum(t for _, _, _, t in rows)
    pct = round(100.0 * cov / tot, 2) if tot else 0.0
    return {
        "cumulative_percent": pct,
        "cumulative_covered": cov,
        "cumulative_total": tot,
        "measured_impls": len(rows),
        "per_impl": [
            {
                "lang": lang,
                "metric": metric,
                "percent": round(100.0 * c / t, 2) if t else 0.0,
                "covered": c,
                "total": t,
            }
            for lang, metric, c, t in rows
        ],
        "skipped": [],
    }


class PostCoverageStatusTests(unittest.TestCase):
    def test_description_format(self) -> None:
        summary = _valid_summary()
        description = post_coverage_status._description(summary)
        self.assertEqual(
            description, "99.86% cumulative (15428/15449 pooled across 4 impls)"
        )

    def test_skips_when_env_missing(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            stdout = io.StringIO()
            with patch("sys.stdout", stdout):
                code = post_coverage_status.main(["post-coverage-status.py"])
            self.assertEqual(code, 0)
            self.assertIn("skipping (not in CI)", stdout.getvalue())

    @patch("urllib.request.urlopen")
    def test_posts_error_when_summary_missing(self, mock_urlopen: MagicMock) -> None:
        env = {
            "GITHUB_SERVER_URL": "https://gitea.fleet.sticktoitive.net",
            "GITHUB_REPOSITORY": "schoen/agent-walker",
            "GITHUB_SHA": "abc1234567890",
            "GITHUB_RUN_ID": "42",
            "GITHUB_TOKEN": "secret-token",
        }
        with patch.dict(os.environ, env, clear=True):
            code = post_coverage_status.main(
                ["post-coverage-status.py", "--summary", "/nonexistent/summary.json"]
            )
            self.assertEqual(code, 0)
            self.assertEqual(mock_urlopen.call_count, 1)
            request = mock_urlopen.call_args[0][0]
            self.assertEqual(
                request.full_url,
                "https://gitea.fleet.sticktoitive.net/api/v1/repos/schoen/agent-walker/statuses/abc1234567890",
            )
            self.assertEqual(request.get_header("Authorization"), "token secret-token")
            data = json.loads(request.data.decode("utf-8"))
            self.assertEqual(data["context"], "pr-crew/coverage")
            self.assertEqual(data["state"], "error")
            self.assertEqual(data["description"], "coverage summary unreadable")

    @patch("urllib.request.urlopen")
    def test_posts_success_when_summary_valid(self, mock_urlopen: MagicMock) -> None:
        env = {
            "GITHUB_SERVER_URL": "https://gitea.fleet.sticktoitive.net",
            "GITHUB_REPOSITORY": "schoen/agent-walker",
            "GITHUB_SHA": "abc1234567890",
            "GITHUB_RUN_ID": "42",
            "GITHUB_TOKEN": "secret-token",
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            summary_path = Path(tmpdir) / "summary.json"
            summary_path.write_text(json.dumps(_valid_summary()))
            with patch.dict(os.environ, env, clear=True):
                code = post_coverage_status.main(
                    ["post-coverage-status.py", "--summary", str(summary_path)]
                )
                self.assertEqual(code, 0)
                self.assertEqual(mock_urlopen.call_count, 1)
                request = mock_urlopen.call_args[0][0]
                data = json.loads(request.data.decode("utf-8"))
                self.assertEqual(data["context"], "pr-crew/coverage")
                self.assertEqual(data["state"], "success")
                self.assertEqual(
                    data["description"],
                    "99.86% cumulative (15428/15449 pooled across 4 impls)",
                )

    @patch("urllib.request.urlopen")
    def test_rejects_partial_duplicate_zero_and_inconsistent_summaries(
        self, mock_urlopen: MagicMock
    ) -> None:
        env = {
            "GITHUB_SERVER_URL": "https://gitea.fleet.sticktoitive.net",
            "GITHUB_REPOSITORY": "schoen/agent-walker",
            "GITHUB_SHA": "abc1234567890",
            "GITHUB_RUN_ID": "42",
            "GITHUB_TOKEN": "secret-token",
        }
        partial = _valid_summary()
        partial["per_impl"] = partial["per_impl"][:3]
        partial["measured_impls"] = 3

        duplicate = _valid_summary()
        duplicate["per_impl"][3]["lang"] = "rust"

        zero_total = _valid_summary(zig=(0, 0))

        inconsistent_counts = _valid_summary()
        inconsistent_counts["cumulative_covered"] += 1

        inconsistent_pct = _valid_summary()
        inconsistent_pct["cumulative_percent"] = 100.0

        over_covered = _valid_summary(rust=(5001, 5000))

        for label, payload in (
            ("partial", partial),
            ("duplicate", duplicate),
            ("zero_total", zero_total),
            ("inconsistent_counts", inconsistent_counts),
            ("inconsistent_pct", inconsistent_pct),
            ("over_covered", over_covered),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmpdir:
                mock_urlopen.reset_mock()
                summary_path = Path(tmpdir) / "summary.json"
                summary_path.write_text(json.dumps(payload))
                with patch.dict(os.environ, env, clear=True):
                    code = post_coverage_status.main(
                        ["post-coverage-status.py", "--summary", str(summary_path)]
                    )
                self.assertEqual(code, 0)
                self.assertEqual(mock_urlopen.call_count, 1)
                request = mock_urlopen.call_args[0][0]
                data = json.loads(request.data.decode("utf-8"))
                self.assertEqual(data["context"], "pr-crew/coverage")
                self.assertEqual(data["state"], "error")
                self.assertEqual(data["description"], "coverage summary unreadable")
                self.assertNotIn("%", data["description"])

    @patch("urllib.request.urlopen")
    def test_posts_with_github_api_url(self, mock_urlopen: MagicMock) -> None:
        env = {
            "GITHUB_SERVER_URL": "https://gitea.fleet.sticktoitive.net",
            "GITHUB_API_URL": "https://gitea.fleet.sticktoitive.net/api/v1",
            "GITHUB_REPOSITORY": "schoen/agent-walker",
            "GITHUB_SHA": "abc1234567890",
            "GITHUB_RUN_ID": "42",
            "GITHUB_TOKEN": "secret-token",
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            summary_path = Path(tmpdir) / "summary.json"
            summary_path.write_text(
                json.dumps(
                    _valid_summary(
                        rust=(100, 100),
                        cpp=(100, 100),
                        go=(150, 150),
                        zig=(150, 150),
                    )
                )
            )
            with patch.dict(os.environ, env, clear=True):
                code = post_coverage_status.main(
                    ["post-coverage-status.py", "--summary", str(summary_path)]
                )
                self.assertEqual(code, 0)
                self.assertEqual(mock_urlopen.call_count, 1)
                request = mock_urlopen.call_args[0][0]
                self.assertEqual(
                    request.full_url,
                    "https://gitea.fleet.sticktoitive.net/api/v1/repos/schoen/agent-walker/statuses/abc1234567890",
                )

    def _run_with_post_failure(self, status: int, event: str) -> tuple[int, str]:
        env = {
            "GITHUB_SERVER_URL": "https://gitea.fleet.sticktoitive.net",
            "GITHUB_REPOSITORY": "schoen/agent-walker",
            "GITHUB_SHA": "abc1234567890",
            "GITHUB_RUN_ID": "42",
            "GITHUB_TOKEN": "secret-token",
            "GITHUB_EVENT_NAME": event,
        }
        failure = urllib.error.HTTPError(
            "https://example.invalid", status, "x", {}, None
        )
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tmpdir:
            summary_path = Path(tmpdir) / "summary.json"
            summary_path.write_text(json.dumps(_valid_summary()))
            with (
                patch.dict(os.environ, env, clear=True),
                patch("urllib.request.urlopen", side_effect=failure),
                patch("sys.stdout", stdout),
            ):
                code = post_coverage_status.main(
                    ["post-coverage-status.py", "--summary", str(summary_path)]
                )
        return code, stdout.getvalue()

    def test_forbidden_on_pull_request_is_skipped_with_notice(self) -> None:
        code, output = self._run_with_post_failure(403, "pull_request")
        self.assertEqual(code, 0)
        self.assertIn("read-only", output)
        self.assertIn("not posted", output)

    def test_forbidden_on_push_raises(self) -> None:
        for status, event in ((403, "push"), (500, "pull_request")):
            with self.subTest(status=status, event=event):
                with self.assertRaises(urllib.error.HTTPError):
                    self._run_with_post_failure(status, event)


if __name__ == "__main__":
    unittest.main()
