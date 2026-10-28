# agent-walker - Test Report

`2026-10-28T14:39:52-07:00` (Windows)

| Field | Value |
| --- | --- |
| Status | PARTIAL: deliverable checks pass; one base-commit Windows fixture fails and full multi-language coverage is unmeasured |
| Mode | best-effort |
| Tests | 101 total (100 passed, 1 failed, 0 skipped); the failure reproduces at base `fc3b786` in `test_detects_baked_python.successful_venv` |
| Git | `fc3b786` (`feat/cli-not-mcp`) |
| C++ conformance | 292 passed, 0 failed, 0 skipped |
| Session-search tests | 74 passed, 0 failed, 0 skipped |
| Installer and selection tests | 15 passed, 0 failed, 0 skipped |
| Coverage | NOT RUN: Python search CLI and full multi-language coverage gate unmeasured |
| Exclusions | No exclusions or thresholds changed |
| Lint | `ruff check .`: 0 findings; `aislop ci .`: 0 errors, 144 warnings, 7 fixable, score 57 above floor 20 |

## Commands

```bash
python -m pytest mcp -q
python -m unittest discover -s ci
python -m unittest ci.test_install_scripts ci.test_select_languages -q
python shared/conformance.py cpp
ruff check .
ruff format --check mcp/session_search.py mcp/test_session_search.py mcp/opencode_search.py ci/test_install_scripts.py ci/test_select_languages.py
python -S mcp/session_search.py --help
aislop scan .
aislop ci .
```
