"""Go collector: integration coverage via go build -cover."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from coverage_common import (
    GO_DIR,
    JUNIT_DIRECTORY_ENV,
    Result,
    have,
    run,
    run_conformance,
)
from coverage_schedule import phase, say, warn
from native_junit import go_cases, go_output_text, write_report


def json_flags(env: dict[str, str]) -> list[str]:
    """``-json`` only when timings are wanted: it is where the times come from."""
    return ["-json"] if env.get(JUNIT_DIRECTORY_ENV) else []


def cov_go() -> Result | None:
    if not have("go") or not (GO_DIR / "go.mod").exists():
        return None
    say("[coverage] go: build -cover + run conformance + go test -cover …")
    binary = GO_DIR / "walker-cov"
    with phase("go build -cover"):
        run(["go", "build", "-cover", "-o", str(binary), "."], cwd=GO_DIR)
    covdir = GO_DIR / "covdata"
    if covdir.exists():
        shutil.rmtree(covdir)
    covdir.mkdir()
    env = dict(os.environ, GOCOVERDIR=str(covdir), WALKER_BIN_GO=str(binary))
    ok, passed, failed = run_conformance("go", env)
    # Also run native unit tests, writing their coverage into a sibling dir
    # in covdata (binary) format so we can merge with the integration data.
    unitdir = GO_DIR / "covdata-unit"
    if unitdir.exists():
        shutil.rmtree(unitdir)
    unitdir.mkdir()
    with phase("go test -cover"):
        test_proc = run(
            [
                "go",
                "test",
                "-count=1",
                "-cover",
                *json_flags(env),
                "./...",
                "-args",
                f"-test.gocoverdir={unitdir}",
            ],
            cwd=GO_DIR,
            env=env,
            check=False,
        )
    write_report(env, "go", go_cases(test_proc.stdout))
    if test_proc.returncode != 0:
        ok = False
        failed += 1
        warn("[coverage] go: go test FAILED:")
        warn(go_output_text(test_proc.stdout or "")[-2000:])
    else:
        passed += 1
    # Merge integration + unit coverage by passing both dirs to textfmt.
    txt = GO_DIR / "go-cov.txt"
    merged_input = f"{covdir},{unitdir}" if any(unitdir.iterdir()) else str(covdir)
    with phase("covdata textfmt"):
        run(
            ["go", "tool", "covdata", "textfmt", f"-i={merged_input}", f"-o={txt}"],
            cwd=GO_DIR,
        )
    covered, total, per_file = _go_counts(txt)
    files = sorted((Path(f).name, c, t) for f, (c, t) in per_file.items())
    return Result("go", "statements", covered, total, files, ok, passed, failed)


def _go_counts(txt_path: Path) -> tuple[int, int, dict[str, tuple[int, int]]]:
    total = covered = 0
    per_file: dict[str, list[int]] = {}
    for line in txt_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("mode:"):
            continue
        # "walker/main.go:120.13,134.2 4 1"  ->  loc  numstmt  count
        loc, numstmt, count = line.rsplit(" ", 2)
        fname = loc.split(":", 1)[0]
        statements, hits = int(numstmt), int(count)
        total += statements
        slot = per_file.setdefault(fname, [0, 0])
        slot[1] += statements
        if hits > 0:
            covered += statements
            slot[0] += statements
    return covered, total, {f: (c, t) for f, (c, t) in per_file.items()}
