import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import textwrap
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shared.process_safe import run_captured  # noqa: E402
from ci.test_install_scripts import HANG_GUARD_SECONDS  # noqa: E402

SCRIPT = ROOT / "ci" / "build-windows.ps1"
LIBRARY = ROOT / "ci" / "provisioned-toolchains.ps1"
PROVISIONED_VARIABLES = ("SCHOEN_LAB_TOOL_STORE_ROOT", "SCHOEN_LAB_BUILD_CACHE_ROOT")
FIXED_NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)


def _read_cmake_pins(cmake: Path) -> dict[str, str]:
    text = cmake.read_text(encoding="utf-8")
    found = {}
    for name, body in re.findall(
        r"FetchContent_Declare\(\s*(\w+)\s(.*?)\n\)", text, re.S
    ):
        tag = re.search(r"GIT_TAG\s+v?(\S+)", body)
        if tag:
            found[name.lower()] = tag.group(1)
    return found


def _create_cpp_source_trees(base: Path, pins: dict[str, str]) -> tuple[Path, Path]:
    zstd_root = base / "zstd"
    zstd_root.mkdir()
    (zstd_root / "CHANGELOG").write_text(
        f"V{pins['zstd']} (fixture)\nnotes\n", encoding="utf-8"
    )
    simdjson_root = base / "simdjson"
    (simdjson_root / "include" / "simdjson").mkdir(parents=True)
    (simdjson_root / "include" / "simdjson" / "simdjson_version.h").write_text(
        f'#define SIMDJSON_VERSION "{pins["simdjson"]}"\n', encoding="utf-8"
    )
    return zstd_root, simdjson_root


@pytest.mark.os_specific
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
                **{
                    k: v
                    for k, v in os.environ.items()
                    if k not in PROVISIONED_VARIABLES
                },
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
            self.assertIn(
                "Rust target cache: not used, SCHOEN_LAB_BUILD_CACHE_ROOT is not set",
                output,
            )

    def test_cache_root_sets_cargo_target_and_copies_binary_back(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fixtures = Path(directory) / "fixtures"
            cache_root = Path(directory) / "cache"
            fixtures.mkdir()
            cache_root.mkdir()
            (fixtures / "rustc.cmd").write_text(
                "@echo off\r\necho rustc 1.0.0 (fixture)\r\n", encoding="utf-8"
            )
            (fixtures / "cargo.cmd").write_text(
                "@echo off\r\necho target is %CARGO_TARGET_DIR%\r\n"
                "echo cargo arguments: %*\r\n"
                'mkdir "%CARGO_TARGET_DIR%\\release"\r\n'
                'echo built> "%CARGO_TARGET_DIR%\\release\\walker.exe"\r\n',
                encoding="utf-8",
            )
            environment = {
                **{
                    k: v
                    for k, v in os.environ.items()
                    if k not in PROVISIONED_VARIABLES
                },
                "PATH": str(fixtures) + os.pathsep + os.environ["PATH"],
                "SCHOEN_LAB_BUILD_CACHE_ROOT": str(cache_root),
                "RUN_RUST": "true",
                "RUN_CPP": "false",
                "RUN_GO": "false",
                "RUN_ZIG": "false",
            }
            copied = ROOT / "rust" / "target" / "release" / "walker.exe"
            existed = copied.exists()
            previous = copied.read_bytes() if existed else None
            try:
                completed = run_captured(
                    ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(SCRIPT)],
                    check=False,
                    encoding="utf-8",
                    env=environment,
                    timeout=HANG_GUARD_SECONDS,
                )
                output = completed.stdout + completed.stderr
                self.assertEqual(completed.returncode, 0, output)
                target_parent = cache_root / "agent-walker" / "cargo-target"
                keys = [entry for entry in target_parent.iterdir() if entry.is_dir()]
                self.assertEqual(len(keys), 1, output)
                self.assertIn(f"Rust target cache: using {keys[0]}", output)
                self.assertIn(f"target is {keys[0]}", output)
                self.assertIn("cargo arguments: build --release -v", output)
                self.assertIn(f"Rust work folder: {ROOT / 'rust'}", output)
                self.assertTrue((keys[0] / "release" / "walker.exe").exists())
                self.assertIn("Rust: copied walker.exe to", output)
                self.assertTrue(copied.exists(), output)
            finally:
                if existed:
                    copied.write_bytes(previous)
                elif copied.exists():
                    copied.unlink()

    def test_cache_root_sets_zig_local_cache_and_survives_zig_env_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            fixtures = base / "bin"
            fixtures.mkdir()
            cache_root = base / "cache"
            cache_root.mkdir()
            (fixtures / "zig.cmd").write_text(
                "@echo off\r\n"
                'if "%1"=="version" (echo 0.17.0& exit /b 0)\r\n'
                'if "%1"=="env" (echo fixture zig env failed& exit /b 3)\r\n'
                "echo cache is %ZIG_LOCAL_CACHE_DIR%\r\n"
                "exit /b 0\r\n",
                encoding="utf-8",
            )
            environment = {
                **{
                    k: v
                    for k, v in os.environ.items()
                    if k not in PROVISIONED_VARIABLES
                },
                "PATH": str(fixtures) + os.pathsep + os.environ["PATH"],
                "SCHOEN_LAB_BUILD_CACHE_ROOT": str(cache_root),
                "RUN_RUST": "false",
                "RUN_CPP": "false",
                "RUN_GO": "false",
                "RUN_ZIG": "true",
            }
            completed = run_captured(
                ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(SCRIPT)],
                check=False,
                encoding="utf-8",
                env=environment,
                timeout=HANG_GUARD_SECONDS,
            )
            output = completed.stdout + completed.stderr
            self.assertEqual(completed.returncode, 0, output)
            keys = [
                entry
                for entry in (cache_root / "agent-walker" / "zig-cache").iterdir()
                if entry.is_dir()
            ]
            self.assertEqual(len(keys), 1, output)
            self.assertIn(f"Zig cache: using {keys[0]}", output)
            self.assertIn(f"cache is {keys[0]}", output)
            self.assertIn("fixture zig env failed", output)
            self.assertIn("Zig: exit 0", output)

    def test_cpp_configure_receives_both_provisioned_source_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            fixtures = base / "fixtures"
            fixtures.mkdir()
            pins = _read_cmake_pins(ROOT / "cpp" / "CMakeLists.txt")
            zstd_root, simdjson_root = _create_cpp_source_trees(base, pins)

            store = base / "store"
            (store / "resolver").mkdir(parents=True)
            (store / "resolver" / "use-tool.ps1").write_text(
                "param([string] $Tool)\n"
                f"if ($Tool -eq 'zstd_source') {{ Write-Output '{zstd_root}'; exit 0 }}\n"
                f"if ($Tool -eq 'simdjson_source') {{ Write-Output '{simdjson_root}'; exit 0 }}\n"
                "exit 1\n",
                encoding="utf-8",
            )
            cmake_log = base / "cmake-args.log"
            (fixtures / "cmake.cmd").write_text(
                '@echo off\r\necho %*>> "%CMAKE_ARGS_LOG%"\r\nexit /b 0\r\n',
                encoding="utf-8",
            )
            environment = {
                **{
                    k: v
                    for k, v in os.environ.items()
                    if k not in PROVISIONED_VARIABLES
                },
                "PATH": str(fixtures) + os.pathsep + os.environ["PATH"],
                "SCHOEN_LAB_TOOL_STORE_ROOT": str(store),
                "CMAKE_ARGS_LOG": str(cmake_log),
                "RUN_RUST": "false",
                "RUN_CPP": "true",
                "RUN_GO": "false",
                "RUN_ZIG": "false",
            }
            completed = run_captured(
                ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(SCRIPT)],
                check=False,
                encoding="utf-8",
                env=environment,
                timeout=HANG_GUARD_SECONDS,
            )
            output = completed.stdout + completed.stderr
            self.assertEqual(completed.returncode, 0, output)
            self.assertIn("C++ dependencies: provisioned sources used", output)
            invocations = cmake_log.read_text(encoding="utf-8").splitlines()
            self.assertGreaterEqual(len(invocations), 2, invocations)
            configure_line = invocations[0]
            self.assertIn("-DWALKER_BUILD_TESTS=ON", configure_line)
            self.assertIn(f"-DFETCHCONTENT_SOURCE_DIR_ZSTD={zstd_root}", configure_line)
            self.assertIn(
                f"-DFETCHCONTENT_SOURCE_DIR_SIMDJSON={simdjson_root}", configure_line
            )

    def test_build_env_file_exports_provisioned_rust_and_zig_cache_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            fixtures = base / "fixtures"
            fixtures.mkdir()
            cache_root = base / "cache"
            cache_root.mkdir()
            env_file = base / "out" / "build.env"
            (fixtures / "rustc.cmd").write_text(
                "@echo off\r\necho rustc 1.0.0 (fixture)\r\n", encoding="utf-8"
            )
            (fixtures / "cargo.cmd").write_text(
                "@echo off\r\n"
                'mkdir "%CARGO_TARGET_DIR%\\release"\r\n'
                'echo built> "%CARGO_TARGET_DIR%\\release\\walker.exe"\r\n',
                encoding="utf-8",
            )
            (fixtures / "zig.cmd").write_text(
                "@echo off\r\n"
                'if "%1"=="version" (echo 0.17.0& exit /b 0)\r\n'
                "exit /b 0\r\n",
                encoding="utf-8",
            )
            environment = {
                **{
                    k: v
                    for k, v in os.environ.items()
                    if k not in PROVISIONED_VARIABLES
                },
                "PATH": str(fixtures) + os.pathsep + os.environ["PATH"],
                "SCHOEN_LAB_BUILD_CACHE_ROOT": str(cache_root),
                "WALKER_BUILD_ENV_FILE": str(env_file),
                "RUN_RUST": "true",
                "RUN_CPP": "false",
                "RUN_GO": "false",
                "RUN_ZIG": "true",
            }
            copied = ROOT / "rust" / "target" / "release" / "walker.exe"
            existed = copied.exists()
            previous = copied.read_bytes() if existed else None
            try:
                completed = run_captured(
                    ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(SCRIPT)],
                    check=False,
                    encoding="utf-8",
                    env=environment,
                    timeout=HANG_GUARD_SECONDS,
                )
                output = completed.stdout + completed.stderr
                self.assertEqual(completed.returncode, 0, output)
                exported = dict(
                    line.split("=", 1)
                    for line in env_file.read_text(encoding="utf-8-sig").splitlines()
                    if "=" in line
                )
                self.assertIn("CARGO_TARGET_DIR", exported)
                self.assertIn("ZIG_LOCAL_CACHE_DIR", exported)
                self.assertTrue(Path(exported["CARGO_TARGET_DIR"]).is_dir())
                self.assertTrue(Path(exported["ZIG_LOCAL_CACHE_DIR"]).is_dir())
            finally:
                if existed:
                    copied.write_bytes(previous)
                elif copied.exists():
                    copied.unlink()


SCENARIO_DRIVER = r"""
param([string] $Scenarios)
$ErrorActionPreference = 'Stop'
. $env:LIBRARY_PATH
$config = Get-Content -LiteralPath $Scenarios -Raw | ConvertFrom-Json
$results = [ordered]@{}
$cmake = $config.cmake

# A fake resolver answers from a table: tool name to @{ Lines; ExitCode }.
function New-Invoker($table) {
    return { param($root, $name) if ($table.ContainsKey($name)) { $table[$name] } else { @{ Lines = @(); ExitCode = 1 } } }.GetNewClosure()
}
$store = $config.store
$answers = @{
    zstd_source = @{ Lines = @($config.zstdRoot); ExitCode = 0 }
    simdjson_source = @{ Lines = @($config.simdjsonRoot); ExitCode = 0 }
}
$results.pins = Get-CMakePins $cmake
$results.cppMatching = Get-CppSourceArguments $store $cmake (New-Invoker $answers)
$results.cppZstdMismatch = Get-CppSourceArguments $store $cmake (New-Invoker @{
    zstd_source = @{ Lines = @($config.staleZstdRoot); ExitCode = 0 }; simdjson_source = $answers.simdjson_source })
$results.cppSimdjsonMismatch = Get-CppSourceArguments $store $cmake (New-Invoker @{
    zstd_source = $answers.zstd_source; simdjson_source = @{ Lines = @($config.staleSimdjsonRoot); ExitCode = 0 } })
$results.cppAbsent = Get-CppSourceArguments $store $cmake (New-Invoker @{ zstd_source = $answers.zstd_source })
$results.cppMissingRoot = Get-CppSourceArguments $store $cmake (New-Invoker @{
    zstd_source = @{ Lines = @($config.missingRoot); ExitCode = 0 }; simdjson_source = $answers.simdjson_source })
$results.cppStoreUnset = Get-CppSourceArguments '' $cmake (New-Invoker $answers)
$results.cppNoResolver = Get-CppSourceArguments $config.emptyStore $cmake (New-Invoker $answers)

$results.cacheUnset = Get-CargoTargetDirectory '' 'rustc 1.0.0' $config.lockA
$results.cacheMissing = Get-CargoTargetDirectory $config.missingRoot 'rustc 1.0.0' $config.lockA
$results.cacheBlocked = Get-CargoTargetDirectory $config.blockedCacheRoot 'rustc 1.0.0' $config.lockA
$results.cacheA = Get-CargoTargetDirectory $config.cacheRoot 'rustc 1.0.0' $config.lockA
$results.cacheAgain = Get-CargoTargetDirectory $config.cacheRoot 'rustc 1.0.0' $config.lockA
$results.cacheOtherLock = Get-CargoTargetDirectory $config.cacheRoot 'rustc 1.0.0' $config.lockB
$results.cacheOtherRustc = Get-CargoTargetDirectory $config.cacheRoot 'rustc 1.0.1' $config.lockA

$results.zigUnset = Get-ZigCacheDirectory '' '0.17.0'
$results.zigMissing = Get-ZigCacheDirectory $config.missingRoot '0.17.0'
$results.zigNoVersion = Get-ZigCacheDirectory $config.cacheRoot ''
$results.zigBlocked = Get-ZigCacheDirectory $config.blockedCacheRoot '0.17.0'
$unwritable = Get-Item -LiteralPath $config.zigUnwritable
$acl = Get-Acl -LiteralPath $unwritable.FullName
$denyWrite = [System.Security.AccessControl.FileSystemAccessRule]::new(
    [System.Security.Principal.WindowsIdentity]::GetCurrent().Name,
    [System.Security.AccessControl.FileSystemRights]::Write,
    'ContainerInherit,ObjectInherit', 'None', 'Deny')
$acl.AddAccessRule($denyWrite)
Set-Acl -LiteralPath $unwritable.FullName -AclObject $acl
try { $results.zigUnwritable = Get-ZigCacheDirectory $config.unwritableCacheRoot '0.17.0' }
finally {
    $null = $acl.RemoveAccessRule($denyWrite)
    Set-Acl -LiteralPath $unwritable.FullName -AclObject $acl
}
$results.zigA = Get-ZigCacheDirectory $config.cacheRoot '0.17.0'
$results.zigAgain = Get-ZigCacheDirectory $config.cacheRoot '0.17.0'
$results.zigOtherVersion = Get-ZigCacheDirectory $config.cacheRoot '0.18.0'

$now = [datetime]::Parse($config.now).ToUniversalTime()
$results.removed = @(Remove-StaleCargoTargets $config.cleanupParent $config.cleanupCurrent $now 14)
$results.zigRemoved = @(Remove-StaleCacheDirectories 'Zig cache' $config.zigCleanupParent $config.zigCleanupCurrent $now 14)
$results.removedMissingParent = @(Remove-StaleCargoTargets $config.missingRoot '' $now 14)

function New-GoRunner($versionLine, $listExit) {
    return {
        param($goExecutable, $arguments, $workingDirectory)
        if ($arguments[0] -eq 'version') { return @{ Lines = @($versionLine); ExitCode = 0 } }
        return @{ Lines = @(); ExitCode = $listExit }
    }.GetNewClosure()
}
$goAnswer = New-Invoker @{ go = @{ Lines = @($config.goRoot); ExitCode = 0 } }
$results.goOk = Select-ProvisionedGo $store $config.goMod $config.goDirectory $goAnswer (New-GoRunner 'go version go1.27.2 windows/amd64' 0)
$results.goNewer = Select-ProvisionedGo $store $config.goMod $config.goDirectory $goAnswer (New-GoRunner 'go version go1.28.0 windows/amd64' 0)
$results.goOlder = Select-ProvisionedGo $store $config.goMod $config.goDirectory $goAnswer (New-GoRunner 'go version go1.26.1 windows/amd64' 0)
$results.goModulesMissing = Select-ProvisionedGo $store $config.goMod $config.goDirectory $goAnswer (New-GoRunner 'go version go1.27.2 windows/amd64' 1)
$results.goAbsent = Select-ProvisionedGo $store $config.goMod $config.goDirectory (New-Invoker @{}) (New-GoRunner 'go version go1.27.2 windows/amd64' 0)
$results.goNoBinary = Select-ProvisionedGo $store $config.goMod $config.goDirectory (New-Invoker @{ go = @{ Lines = @($config.zstdRoot); ExitCode = 0 } }) (New-GoRunner 'go version go1.27.2 windows/amd64' 0)
$results.goStoreUnset = Select-ProvisionedGo '' $config.goMod $config.goDirectory $goAnswer (New-GoRunner 'go version go1.27.2 windows/amd64' 0)
$results | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $config.output -Encoding utf8
"""


def _set_time(path: Path, moment: datetime) -> None:
    stamp = moment.timestamp()
    os.utime(path, (stamp, stamp))


@pytest.mark.os_specific
@unittest.skipUnless(os.name == "nt", "exercises PowerShell helper functions")
class ProvisionedToolchainTests(unittest.TestCase):
    """One pwsh launch runs every scenario; each test reads its own result."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._directory = tempfile.TemporaryDirectory()
        base = Path(cls._directory.name)
        cmake = ROOT / "cpp" / "CMakeLists.txt"
        pins = _read_cmake_pins(cmake)
        cls.pins = pins

        store = base / "store"
        (store / "resolver").mkdir(parents=True)
        (store / "resolver" / "use-tool.ps1").write_text("", encoding="utf-8")
        empty_store = base / "empty-store"
        empty_store.mkdir()

        def zstd_tree(name: str, version: str) -> Path:
            root = base / name
            root.mkdir()
            (root / "CHANGELOG").write_text(
                f"V{version} (fixture)\nnotes\n", encoding="utf-8"
            )
            return root

        def simdjson_tree(name: str, version: str) -> Path:
            root = base / name
            (root / "include" / "simdjson").mkdir(parents=True)
            (root / "include" / "simdjson" / "simdjson_version.h").write_text(
                f'#define SIMDJSON_VERSION "{version}"\n', encoding="utf-8"
            )
            return root

        zstd_root = zstd_tree("zstd", pins["zstd"])
        stale_zstd = zstd_tree("zstd-stale", "0.0.1")
        simdjson_root = simdjson_tree("simdjson", pins["simdjson"])
        stale_simdjson = simdjson_tree("simdjson-stale", "0.0.1")

        cache_root = base / "cache"
        cache_root.mkdir()
        blocked_cache_root = base / "blocked-cache"
        blocked_cache_root.mkdir()
        (blocked_cache_root / "agent-walker").touch()
        unwritable_cache_root = base / "unwritable-cache"
        zig_key = hashlib.sha256(b"0.17.0").hexdigest()[:8]
        zig_unwritable = unwritable_cache_root / "agent-walker" / "zig-cache" / zig_key
        zig_unwritable.mkdir(parents=True)
        lock_a = base / "a.lock"
        lock_a.write_text("lock a", encoding="utf-8")
        lock_b = base / "b.lock"
        lock_b.write_text("lock b", encoding="utf-8")

        parent = base / "cleanup" / "agent-walker" / "cargo-target"
        parent.mkdir(parents=True)
        old_moment = FIXED_NOW - timedelta(days=20)
        recent_moment = FIXED_NOW - timedelta(days=1)
        for name, moment, nested_moment in (
            ("old", old_moment, old_moment),
            ("recent", recent_moment, recent_moment),
            ("current", old_moment, old_moment),
            ("old-with-recent-file", old_moment, recent_moment),
        ):
            folder = parent / name
            (folder / "release").mkdir(parents=True)
            leaf = folder / "release" / "walker.exe"
            leaf.write_text("x", encoding="utf-8")
            _set_time(leaf, nested_moment)
            _set_time(folder / "release", moment)
            _set_time(folder, moment)

        zig_parent = base / "zig-cleanup" / "agent-walker" / "zig-cache"
        for name, moment in (
            ("old", old_moment),
            ("recent", recent_moment),
            ("current", old_moment),
        ):
            folder = zig_parent / name / "o"
            folder.mkdir(parents=True)
            _set_time(folder, moment)
            _set_time(zig_parent / name, moment)

        go_root = base / "go-root"
        (go_root / "bin").mkdir(parents=True)
        (go_root / "bin" / "go.exe").write_text("", encoding="utf-8")
        go_mod = base / "go.mod"
        go_mod.write_text("module walker\n\ngo 1.27.2\n", encoding="utf-8")

        output = base / "results.json"
        config = {
            "cmake": str(cmake),
            "store": str(store),
            "emptyStore": str(empty_store),
            "zstdRoot": str(zstd_root),
            "staleZstdRoot": str(stale_zstd),
            "simdjsonRoot": str(simdjson_root),
            "staleSimdjsonRoot": str(stale_simdjson),
            "missingRoot": str(base / "does-not-exist"),
            "cacheRoot": str(cache_root),
            "lockA": str(lock_a),
            "lockB": str(lock_b),
            "blockedCacheRoot": str(blocked_cache_root),
            "unwritableCacheRoot": str(unwritable_cache_root),
            "zigUnwritable": str(zig_unwritable),
            "now": FIXED_NOW.isoformat(),
            "cleanupParent": str(parent),
            "cleanupCurrent": str(parent / "current"),
            "zigCleanupParent": str(zig_parent),
            "zigCleanupCurrent": str(zig_parent / "current"),
            "goRoot": str(go_root),
            "goMod": str(go_mod),
            "goDirectory": str(base),
            "output": str(output),
        }
        (base / "config.json").write_text(json.dumps(config), encoding="utf-8")
        driver = base / "driver.ps1"
        driver.write_text(SCENARIO_DRIVER, encoding="utf-8")
        completed = run_captured(
            [
                "pwsh",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(driver),
                str(base / "config.json"),
            ],
            check=False,
            encoding="utf-8",
            env={**os.environ, "LIBRARY_PATH": str(LIBRARY)},
            timeout=HANG_GUARD_SECONDS,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        cls.results = json.loads(output.read_text(encoding="utf-8-sig"))
        cls.config = config
        cls.parent = parent
        cls.zig_parent = zig_parent

    @classmethod
    def tearDownClass(cls) -> None:
        cls._directory.cleanup()

    def test_cmake_pins_are_parsed_from_the_real_file(self) -> None:
        self.assertEqual(self.results["pins"]["zstd"], self.pins["zstd"])
        self.assertEqual(self.results["pins"]["simdjson"], self.pins["simdjson"])

    def test_cpp_sources_used_when_both_markers_match(self) -> None:
        result = self.results["cppMatching"]
        self.assertEqual(
            result["Arguments"],
            [
                f"-DFETCHCONTENT_SOURCE_DIR_ZSTD={self.config['zstdRoot']}",
                f"-DFETCHCONTENT_SOURCE_DIR_SIMDJSON={self.config['simdjsonRoot']}",
            ],
        )
        self.assertIn("provisioned sources used", result["Message"])

    def test_cpp_marker_mismatch_falls_back_with_reason(self) -> None:
        for key, name in (
            ("cppZstdMismatch", "zstd"),
            ("cppSimdjsonMismatch", "simdjson"),
        ):
            with self.subTest(name):
                result = self.results[key]
                self.assertEqual(result["Arguments"], [])
                self.assertIn(
                    f"provisioned {name} does not match pin", result["Message"]
                )

    def test_cpp_absent_inputs_fall_back_with_reason(self) -> None:
        cases = {
            "cppAbsent": "the resolver has no simdjson_source",
            "cppMissingRoot": "root does not exist",
            "cppStoreUnset": "SCHOEN_LAB_TOOL_STORE_ROOT is not set",
            "cppNoResolver": "the tool store has no resolver",
        }
        for key, reason in cases.items():
            with self.subTest(key):
                result = self.results[key]
                self.assertEqual(result["Arguments"], [])
                self.assertIn("fetching", result["Message"])
                self.assertIn(reason, result["Message"])

    def test_unavailable_cache_means_no_target_directory(self) -> None:
        for case, reason in (
            ("cacheUnset", "is not set"),
            ("cacheMissing", "does not exist"),
            ("cacheBlocked", "could not create"),
        ):
            with self.subTest(case):
                result = self.results[case]
                self.assertIsNone(result["Directory"], result)
                self.assertIn("Rust target cache: not used", result["Message"])
                self.assertIn(reason, result["Message"])

    def test_cache_key_follows_rustc_and_lock_file(self) -> None:
        first = self.results["cacheA"]["Directory"]
        self.assertEqual(first, self.results["cacheAgain"]["Directory"])
        self.assertNotEqual(first, self.results["cacheOtherLock"]["Directory"])
        self.assertNotEqual(first, self.results["cacheOtherRustc"]["Directory"])
        self.assertTrue(Path(first).is_dir())
        self.assertEqual(Path(first).parent, Path(self.results["cacheA"]["Parent"]))
        self.assertEqual(
            Path(first).parent.parts[-2:], ("agent-walker", "cargo-target")
        )

    def test_stale_target_cleanup_uses_injected_time(self) -> None:
        self.assertEqual(sorted(self.results["removed"]), ["old"])
        remaining = sorted(entry.name for entry in self.parent.iterdir())
        self.assertEqual(remaining, ["current", "old-with-recent-file", "recent"])
        self.assertEqual(self.results["removedMissingParent"], [])

    def test_unavailable_zig_cache_means_no_directory(self) -> None:
        for case, reason in (
            ("zigUnset", "is not set"),
            ("zigMissing", "does not exist"),
            ("zigNoVersion", "version is unavailable"),
            ("zigBlocked", "could not create"),
            ("zigUnwritable", "could not create"),
        ):
            with self.subTest(case):
                result = self.results[case]
                self.assertIsNone(result["Directory"], result)
                self.assertIn("Zig cache: not used", result["Message"])
                self.assertIn(reason, result["Message"])

    def test_zig_cache_key_follows_compiler_version(self) -> None:
        first = self.results["zigA"]["Directory"]
        self.assertEqual(first, self.results["zigAgain"]["Directory"])
        self.assertNotEqual(first, self.results["zigOtherVersion"]["Directory"])
        self.assertTrue(Path(first).is_dir())
        self.assertEqual(Path(first).parent, Path(self.results["zigA"]["Parent"]))
        self.assertEqual(Path(first).parent.parts[-2:], ("agent-walker", "zig-cache"))
        self.assertIn(f"Zig cache: using {first}", self.results["zigA"]["Message"])

    def test_stale_zig_cache_cleanup_keeps_current_and_recent(self) -> None:
        self.assertEqual(sorted(self.results["zigRemoved"]), ["old"])
        remaining = sorted(entry.name for entry in self.zig_parent.iterdir())
        self.assertEqual(remaining, ["current", "recent"])

    def test_go_selected_only_when_suitable_and_modules_cached(self) -> None:
        bin_directory = str(Path(self.config["goRoot"]) / "bin")
        for key in ("goOk", "goNewer"):
            with self.subTest(key):
                self.assertEqual(self.results[key]["Directory"], bin_directory)
                self.assertIn("provisioned go", self.results[key]["Message"])
        cases = {
            "goOlder": "older than go.mod",
            "goModulesMissing": "not in the runner module cache",
            "goAbsent": "the resolver has no go",
            "goNoBinary": "no bin/go.exe",
            "goStoreUnset": "SCHOEN_LAB_TOOL_STORE_ROOT is not set",
        }
        for key, reason in cases.items():
            with self.subTest(key):
                self.assertIsNone(self.results[key]["Directory"])
                self.assertIn("Go: not usable", self.results[key]["Message"])
                self.assertIn(reason, self.results[key]["Message"])


class BuildWindowsWorkflowTests(unittest.TestCase):
    def test_successful_builds_exit_zero_after_a_resolver_failure(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertTrue(script.rstrip().endswith("exit 0"), script[-200:])

    def test_cpp_configure_enables_unit_tests_and_exports_build_env_file(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("-DWALKER_BUILD_TESTS=ON", script)
        self.assertIn("WALKER_BUILD_ENV_FILE", script)


class ProvisionedGoWorkflowTests(unittest.TestCase):
    @staticmethod
    def _extract_probe_step() -> str:
        workflow = (ROOT / ".gitea" / "workflows" / "ci.yml").read_text(
            encoding="utf-8"
        )
        after_probe = workflow.split("- name: Probe provisioned Go", 1)[1]
        return after_probe.split("\n      - ", 1)[0]

    @staticmethod
    def _extract_probe_script(probe_step: str) -> str:
        run_block = probe_step.split("run: |\n", 1)[1]
        return textwrap.dedent(run_block)

    def test_workflow_has_no_setup_go_fallback_and_probe_is_go_gated(self) -> None:
        workflow = (ROOT / ".gitea" / "workflows" / "ci.yml").read_text(
            encoding="utf-8"
        )
        windows_job = workflow.split("test-windows:", 1)[1]
        self.assertNotIn("actions/setup-go", windows_job.split("\n  test-", 1)[0])
        probe_step = self._extract_probe_step()
        self.assertIn("id: provisioned-go", probe_step)
        self.assertIn("if: needs.detect-changes.outputs.go == 'true'", probe_step)
        self.assertNotIn("exit 0", probe_step)

    @pytest.mark.os_specific
    @unittest.skipUnless(
        os.name == "nt", "exercises the Windows Go probe workflow step"
    )
    def test_probe_accepts_provisioned_go_and_fails_the_job_otherwise(self) -> None:
        go_exe = shutil.which("go")
        if not go_exe:
            self.skipTest("go executable not found on PATH")
        go_root = Path(go_exe).resolve().parent.parent
        go_bin = go_root / "bin"
        probe_step = self._extract_probe_step()
        probe_script = self._extract_probe_script(probe_step)

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / "ci").mkdir()
            shutil.copy2(LIBRARY, base / "ci" / "provisioned-toolchains.ps1")
            (base / "go").mkdir()
            (base / "go" / "go.mod").write_text(
                "module example.com/probe\n\ngo 1.20\n", encoding="utf-8"
            )
            (base / "go" / "main.go").write_text(
                "package main\nfunc main() {}\n", encoding="utf-8"
            )
            script_file = base / "probe.ps1"
            script_file.write_text(probe_script, encoding="utf-8")

            accepted_store = base / "store-accepted"
            (accepted_store / "resolver").mkdir(parents=True)
            (accepted_store / "resolver" / "use-tool.ps1").write_text(
                "param([string] $Tool)\n"
                f"if ($Tool -eq 'go') {{ Write-Output '{go_root}'; exit 0 }}\n"
                "exit 1\n",
                encoding="utf-8",
            )
            rejected_store = base / "store-rejected"
            (rejected_store / "resolver").mkdir(parents=True)
            (rejected_store / "resolver" / "use-tool.ps1").write_text(
                "exit 1\n", encoding="utf-8"
            )

            def run_probe(
                store: Path, label: str
            ) -> tuple[int, str, list[str], list[str], list[str]]:
                path_file = base / f"{label}-path.txt"
                env_file = base / f"{label}-env.txt"
                output_file = base / f"{label}-output.txt"
                for handle in (path_file, env_file, output_file):
                    handle.write_text("", encoding="utf-8")
                environment = {
                    **{
                        k: v
                        for k, v in os.environ.items()
                        if k not in PROVISIONED_VARIABLES
                    },
                    "SCHOEN_LAB_TOOL_STORE_ROOT": str(store),
                    "GITHUB_PATH": str(path_file),
                    "GITHUB_ENV": str(env_file),
                    "GITHUB_OUTPUT": str(output_file),
                }
                completed = run_captured(
                    [
                        "pwsh",
                        "-NoProfile",
                        "-NonInteractive",
                        "-File",
                        str(script_file),
                    ],
                    check=False,
                    cwd=str(base),
                    encoding="utf-8",
                    env=environment,
                    timeout=HANG_GUARD_SECONDS,
                )
                return (
                    completed.returncode,
                    completed.stdout + completed.stderr,
                    path_file.read_text(encoding="utf-8").splitlines(),
                    env_file.read_text(encoding="utf-8").splitlines(),
                    output_file.read_text(encoding="utf-8").splitlines(),
                )

            code, out, paths, envs, outputs = run_probe(accepted_store, "accepted")
            self.assertEqual(code, 0, out)
            self.assertEqual(paths, [str(go_bin)], out)
            self.assertEqual(envs, ["GOTOOLCHAIN=local", "GOFLAGS=-mod=readonly"], out)
            self.assertEqual(outputs, [], out)

            code, out, paths, envs, outputs = run_probe(rejected_store, "rejected")
            self.assertNotEqual(code, 0, out)
            self.assertIn("the resolver has no go", out)
            self.assertIn("needs Go provisioning", out)
            self.assertIn("schoen-lab-onboard install runner-tools", out)
            self.assertEqual(paths, [], out)
            self.assertEqual(envs, [], out)
