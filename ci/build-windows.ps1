# Build the selected walker implementations concurrently on Windows.
#
# Selection comes from the RUN_RUST, RUN_CPP, RUN_GO and RUN_ZIG environment
# variables ("true" selects). Each build runs as its own child process with
# output redirected to files, so the log can print each build in its own
# group instead of interleaved. The script exits 1 if any build fails and
# names the failing languages.
#
# Runner-provisioned inputs (C++ dependency sources, a persistent Rust target
# directory, a Zig cache) are used when present and logged either way; see
# ci/provisioned-toolchains.ps1. A missing input never fails the build.

$ErrorActionPreference = 'Stop'

$repositoryRoot = Split-Path -Parent $PSScriptRoot
. (Join-Path $PSScriptRoot 'provisioned-toolchains.ps1')
$logDirectory = Join-Path ([System.IO.Path]::GetTempPath()) ("walker-build-" + [System.Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $logDirectory | Out-Null

function Resolve-Executable([string] $name) {
    return (Get-Command $name -CommandType Application | Select-Object -First 1).Source
}

$definitions = @()
$buildEnvLines = @()
$cargoTarget = $null
if ($env:RUN_RUST -eq 'true') {
    $rustcVersion = $null
    if ($env:SCHOEN_LAB_BUILD_CACHE_ROOT) {
        try { $rustcVersion = (& (Resolve-Executable 'rustc') -V | Select-Object -First 1) } catch { $rustcVersion = $null }
    }
    $cargoTarget = Get-CargoTargetDirectory $env:SCHOEN_LAB_BUILD_CACHE_ROOT $rustcVersion (Join-Path $repositoryRoot 'rust/Cargo.lock')
    Write-Host $cargoTarget.Message
    if ($cargoTarget.Directory) {
        # Child builds inherit the environment, so cargo picks this up.
        $env:CARGO_TARGET_DIR = $cargoTarget.Directory
        $buildEnvLines += "CARGO_TARGET_DIR=$($cargoTarget.Directory)"
        $removed = Remove-StaleCargoTargets $cargoTarget.Parent $cargoTarget.Directory ([datetime]::UtcNow)
        if ($removed.Count -gt 0) { Write-Host "Rust target cache: removed stale $($removed -join ', ')" }
    }
    $definitions += @{
        Name = 'Rust'; File = (Resolve-Executable 'cargo'); Arguments = @('build', '--release', '-v')
        Directory = (Join-Path $repositoryRoot 'rust')
    }
    # -v prints Fresh or Compiling/Dirty with the reason per crate; the work
    # folder path is a suspect for per-job fingerprint changes (issue 160).
    Write-Host "Rust work folder: $(Join-Path $repositoryRoot 'rust')"
}
if ($env:RUN_CPP -eq 'true') {
    # Configure then build, as one unit.
    $cppSources = Get-CppSourceArguments $env:SCHOEN_LAB_TOOL_STORE_ROOT (Join-Path $repositoryRoot 'cpp/CMakeLists.txt')
    Write-Host $cppSources.Message
    $cppSourceText = ($cppSources.Arguments | ForEach-Object { " '" + ($_ -replace "'", "''") + "'" }) -join ''
    $cppCommand = "cmake -S cpp -B cpp\build -DCMAKE_BUILD_TYPE=Release -DWALKER_BUILD_TESTS=ON$cppSourceText; " +
        'if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; ' +
        'cmake --build cpp\build --config Release -j; exit $LASTEXITCODE'
    $definitions += @{
        Name = 'C++'; File = (Resolve-Executable 'pwsh'); Arguments = @('-NoProfile', '-Command', $cppCommand)
        Directory = $repositoryRoot
    }
}
if ($env:RUN_GO -eq 'true') {
    $definitions += @{
        Name = 'Go'; File = (Resolve-Executable 'go'); Arguments = @('build', '-o', 'walker.exe', '.')
        Directory = (Join-Path $repositoryRoot 'go')
    }
}
if ($env:RUN_ZIG -eq 'true') {
    $zigExecutable = Resolve-Executable 'zig'
    $zigVersion = $null
    if ($env:SCHOEN_LAB_BUILD_CACHE_ROOT) {
        try { $zigVersion = (& $zigExecutable version | Select-Object -First 1) } catch { $zigVersion = $null }
    }
    $zigCache = Get-ZigCacheDirectory $env:SCHOEN_LAB_BUILD_CACHE_ROOT $zigVersion
    Write-Host $zigCache.Message
    if ($zigCache.Directory) {
        # zig build reads ZIG_LOCAL_CACHE_DIR as its default --cache-dir.
        $env:ZIG_LOCAL_CACHE_DIR = $zigCache.Directory
        $buildEnvLines += "ZIG_LOCAL_CACHE_DIR=$($zigCache.Directory)"
        $removed = Remove-StaleCacheDirectories 'Zig cache' $zigCache.Parent $zigCache.Directory ([datetime]::UtcNow)
        if ($removed.Count -gt 0) { Write-Host "Zig cache: removed stale $($removed -join ', ')" }
    }
    # Confirms the compiler version and cache paths of the runner account.
    try { & $zigExecutable env | Write-Host } catch { Write-Host "zig env failed: $($_.Exception.Message)" }
    $definitions += @{
        Name = 'Zig'; File = $zigExecutable; Arguments = @('build')
        Directory = (Join-Path $repositoryRoot 'zig')
    }
}

if ($env:WALKER_BUILD_ENV_FILE) {
    $envParent = Split-Path -Parent $env:WALKER_BUILD_ENV_FILE
    if ($envParent -and -not (Test-Path -LiteralPath $envParent)) {
        New-Item -ItemType Directory -Force -Path $envParent | Out-Null
    }
    Set-Content -LiteralPath $env:WALKER_BUILD_ENV_FILE -Value $buildEnvLines -Encoding utf8
}

if ($definitions.Count -eq 0) {
    Write-Host 'No implementations selected; nothing to build.'
    exit 0
}

$builds = @()
$wallClock = [System.Diagnostics.Stopwatch]::StartNew()
foreach ($definition in $definitions) {
    $safeName = $definition.Name -replace '[^A-Za-z0-9]', '_'
    $standardOutput = Join-Path $logDirectory "$safeName.out.log"
    $standardError = Join-Path $logDirectory "$safeName.err.log"
    $process = Start-Process -FilePath $definition.File -ArgumentList $definition.Arguments `
        -WorkingDirectory $definition.Directory -RedirectStandardOutput $standardOutput `
        -RedirectStandardError $standardError -NoNewWindow -PassThru
    # Reading the handle keeps it open so ExitCode and ExitTime stay readable.
    $null = $process.Handle
    $builds += @{
        Name = $definition.Name; Process = $process
        StandardOutput = $standardOutput; StandardError = $standardError
    }
    Write-Host "Started $($definition.Name) build (pid $($process.Id))"
}

foreach ($build in $builds) {
    $build.Process.WaitForExit()
}
$wallClock.Stop()

$failed = @()
foreach ($build in $builds) {
    $process = $build.Process
    $exitCode = $process.ExitCode
    $elapsedSeconds = [math]::Round(($process.ExitTime - $process.StartTime).TotalSeconds, 1)
    Write-Host "::group::$($build.Name) build (exit $exitCode, $elapsedSeconds s)"
    foreach ($logPath in @($build.StandardOutput, $build.StandardError)) {
        if (Test-Path $logPath) { Get-Content -Path $logPath | Write-Host }
    }
    Write-Host '::endgroup::'
    Write-Host "$($build.Name): exit $exitCode in $elapsedSeconds s"
    if ($exitCode -ne 0) { $failed += $build.Name }
    elseif ($build.Name -eq 'Rust' -and $cargoTarget -and $cargoTarget.Directory) {
        # Conformance and the verify step look in rust\target\release.
        $builtBinary = Join-Path $cargoTarget.Directory 'release/walker.exe'
        $defaultDirectory = Join-Path $repositoryRoot 'rust/target/release'
        if (Test-Path $builtBinary) {
            New-Item -ItemType Directory -Force -Path $defaultDirectory | Out-Null
            Copy-Item -LiteralPath $builtBinary -Destination $defaultDirectory -Force
            Write-Host "Rust: copied walker.exe to $defaultDirectory"
        } else {
            Write-Host "::error::Rust build succeeded but $builtBinary is missing"
            $failed += $build.Name
        }
    }
}

Write-Host ("Total wall clock: {0} s" -f [math]::Round($wallClock.Elapsed.TotalSeconds, 1))
Remove-Item -Recurse -Force $logDirectory -ErrorAction SilentlyContinue

if ($failed.Count -gt 0) {
    Write-Host "::error::Build failed: $($failed -join ', ')"
    exit 1
}
exit 0
