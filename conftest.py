"""Bind the name `process_safe` to the vendored `shared/process_safe.py`.

A host environment can carry an installed `process_safe` package that registers
pytest plugins, so pytest imports it before any test module loads and a
`sys.path` insert no longer has an effect (issue 264).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

VENDORED_PROCESS_SAFE = Path(__file__).resolve().parent / "shared" / "process_safe.py"


def pytest_sessionstart(session: pytest.Session) -> None:
    # Not at conftest import time: the installed package's plugins still import
    # from it in their own pytest_configure. Collection has not started here.
    specification = importlib.util.spec_from_file_location(
        "process_safe", VENDORED_PROCESS_SAFE
    )
    module = importlib.util.module_from_spec(specification)
    sys.modules["process_safe"] = module
    specification.loader.exec_module(module)
