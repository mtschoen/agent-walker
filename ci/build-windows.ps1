# Build the selected walker implementations concurrently on Windows.
#
# Selection comes from the RUN_RUST, RUN_CPP, RUN_GO and RUN_ZIG environment
# variables ("true" selects). Each build runs as its own child process with
# output redirected to files, so the log can print each build in its own
# group instead of interleaved. The script exits 1 if any build fails and
# names the failing languages.

$ErrorActionPreference = 'Stop'

$repositoryRoot = Split-Path -Parent $PSScriptRoot
$logDirectory = Join-Path ([System.IO.Path]::GetTempPath()) ("walker-build-" + [System.Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $logDirectory | Out-Null

function Resolve-Executable([string] $name) {
    return (Get-Command $name -CommandType Application | Select-Object -First 1).Source
}

$definitions = @()
if ($env:RUN_RUST -eq 'true') {
    $definitions += @{
        Name = 'Rust'; File = (Resolve-Executable 'cargo'); Arguments = @('build', '--release')
        Directory = (Join-Path $repositoryRoot 'rust')
    }
}
if ($env:RUN_CPP -eq 'true') {
    # Configure then build, as one unit.
    $cppCommand = 'cmake -S cpp -B cpp\build -DCMAKE_BUILD_TYPE=Release; ' +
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
    $definitions += @{
        Name = 'Zig'; File = (Resolve-Executable 'zig'); Arguments = @('build')
        Directory = (Join-Path $repositoryRoot 'zig')
    }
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
}

Write-Host ("Total wall clock: {0} s" -f [math]::Round($wallClock.Elapsed.TotalSeconds, 1))
Remove-Item -Recurse -Force $logDirectory -ErrorAction SilentlyContinue

if ($failed.Count -gt 0) {
    Write-Host "::error::Build failed: $($failed -join ', ')"
    exit 1
}
