# Helpers that let the Windows CI job use inputs the runner provisions, and
# fall back to today's behavior when it does not (Go has no fallback: the
# caller fails the job). Dot-source this file; it
# defines functions only and runs nothing. Every function returns $null or an
# empty result instead of throwing when a provisioned input is missing.
#
# The two environment variables a runner may set:
#   SCHOEN_LAB_TOOL_STORE_ROOT   tool store holding resolver/use-tool.ps1
#   SCHOEN_LAB_BUILD_CACHE_ROOT  persistent, job-writable cache folder

# Pins that the provisioned source trees must match are read from cpp/CMakeLists.txt
# (FetchContent_Declare name and GIT_TAG), so the CMake file stays the one place
# that states a dependency version.
$script:CppDependencies = @(
    @{ Name = 'zstd'; Tool = 'zstd_source'; Variable = 'FETCHCONTENT_SOURCE_DIR_ZSTD' }
    @{ Name = 'simdjson'; Tool = 'simdjson_source'; Variable = 'FETCHCONTENT_SOURCE_DIR_SIMDJSON' }
)

function Invoke-ToolResolver([string] $storeRoot, [string] $tool) {
    # Returns @{ Lines = <output lines>; ExitCode = <int> }.
    $resolver = Join-Path $storeRoot 'resolver/use-tool.ps1'
    $lines = @(& pwsh -NoProfile -File $resolver $tool)
    return @{ Lines = $lines; ExitCode = $LASTEXITCODE }
}

function Resolve-ToolRoot([string] $tool, [string] $storeRoot, [scriptblock] $invoker = { param($root, $name) Invoke-ToolResolver $root $name }) {
    # Returns @{ Root = <path or $null>; Reason = <why not> }.
    if (-not $storeRoot) { return @{ Root = $null; Reason = 'SCHOEN_LAB_TOOL_STORE_ROOT is not set' } }
    $resolver = Join-Path $storeRoot 'resolver/use-tool.ps1'
    if (-not (Test-Path -LiteralPath $resolver)) { return @{ Root = $null; Reason = 'the tool store has no resolver' } }
    try { $answer = & $invoker $storeRoot $tool } catch { return @{ Root = $null; Reason = "the resolver failed for $tool" } }
    if ($answer.ExitCode -ne 0 -or @($answer.Lines).Count -eq 0) {
        return @{ Root = $null; Reason = "the resolver has no $tool" }
    }
    $root = ([string] @($answer.Lines)[0]).Trim()
    if (-not $root -or -not (Test-Path -LiteralPath $root -PathType Container)) {
        return @{ Root = $null; Reason = "the resolved $tool root does not exist" }
    }
    return @{ Root = $root; Reason = $null }
}

function Get-CMakePins([string] $cmakePath) {
    # Maps lowercase FetchContent name to the GIT_TAG without a leading v.
    $pins = @{}
    $text = Get-Content -LiteralPath $cmakePath -Raw
    foreach ($match in [regex]::Matches($text, '(?s)FetchContent_Declare\(\s*(\w+)\s(.*?)\n\)')) {
        $tag = [regex]::Match($match.Groups[2].Value, 'GIT_TAG\s+v?(\S+)')
        if ($tag.Success) { $pins[$match.Groups[1].Value.ToLowerInvariant()] = $tag.Groups[1].Value }
    }
    return $pins
}

function Test-SourceMarker([string] $name, [string] $root, [string] $version) {
    # Returns $null when the tree at $root is $name at $version, else the reason.
    if ($name -eq 'zstd') {
        $changelog = Join-Path $root 'CHANGELOG'
        if (-not (Test-Path -LiteralPath $changelog)) { return 'CHANGELOG is missing' }
        $first = (Get-Content -LiteralPath $changelog -TotalCount 1)
        if ($first -notlike "V$version *") { return "CHANGELOG starts with '$first', expected V$version" }
        return $null
    }
    if ($name -eq 'simdjson') {
        $header = Join-Path $root 'include/simdjson/simdjson_version.h'
        if (-not (Test-Path -LiteralPath $header)) { return 'simdjson_version.h is missing' }
        if (-not (Select-String -LiteralPath $header -SimpleMatch -Quiet -Pattern "#define SIMDJSON_VERSION `"$version`"")) {
            return "simdjson_version.h is not $version"
        }
        return $null
    }
    return "no marker is known for $name"
}

function Get-CppSourceArguments([string] $storeRoot, [string] $cmakePath, [scriptblock] $invoker = { param($root, $name) Invoke-ToolResolver $root $name }) {
    # Returns @{ Arguments = <cmake -D arguments>; Message = <one log line> }.
    # The pair is all-or-nothing: either both trees are used or neither is.
    $pins = Get-CMakePins $cmakePath
    $arguments = @()
    foreach ($dependency in $script:CppDependencies) {
        $version = $pins[$dependency.Name]
        if (-not $version) {
            return @{ Arguments = @(); Message = "C++ dependencies: fetching, cpp/CMakeLists.txt has no pin for $($dependency.Name)" }
        }
        $resolved = Resolve-ToolRoot $dependency.Tool $storeRoot $invoker
        if (-not $resolved.Root) {
            return @{ Arguments = @(); Message = "C++ dependencies: fetching, $($resolved.Reason)" }
        }
        $problem = Test-SourceMarker $dependency.Name $resolved.Root $version
        if ($problem) {
            return @{ Arguments = @(); Message = "C++ dependencies: fetching, provisioned $($dependency.Name) does not match pin ${version} ($problem)" }
        }
        $arguments += "-D$($dependency.Variable)=$($resolved.Root)"
    }
    return @{ Arguments = $arguments; Message = "C++ dependencies: provisioned sources used ($(($arguments | ForEach-Object { $_.Substring(2) }) -join '; '))" }
}

function Get-ShortHash([string] $text) {
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($text)
    $hash = [System.Security.Cryptography.SHA256]::HashData($bytes)
    return ([System.BitConverter]::ToString($hash) -replace '-', '').Substring(0, 8).ToLowerInvariant()
}

function Get-CargoTargetDirectory([string] $cacheRoot, [string] $rustcVersion, [string] $lockPath) {
    # Creates the keyed target directory before returning it as usable.
    if (-not $cacheRoot) {
        return @{ Directory = $null; Parent = $null; Message = 'Rust target cache: not used, SCHOEN_LAB_BUILD_CACHE_ROOT is not set' }
    }
    if (-not (Test-Path -LiteralPath $cacheRoot -PathType Container)) {
        return @{ Directory = $null; Parent = $null; Message = 'Rust target cache: not used, the cache root does not exist' }
    }
    if (-not $rustcVersion -or -not (Test-Path -LiteralPath $lockPath)) {
        return @{ Directory = $null; Parent = $null; Message = 'Rust target cache: not used, rustc version or Cargo.lock is unavailable' }
    }
    $lockText = Get-Content -LiteralPath $lockPath -Raw
    $key = "$(Get-ShortHash $rustcVersion.Trim())-$(Get-ShortHash $lockText)"
    try {
        $parent = Join-Path (Convert-Path -LiteralPath $cacheRoot -ErrorAction Stop) 'agent-walker/cargo-target'
        $directory = Join-Path $parent $key
        $null = [System.IO.Directory]::CreateDirectory($directory)
    } catch {
        return @{ Directory = $null; Parent = $null; Message = "Rust target cache: not used, could not create a target under '${cacheRoot}': $($_.Exception.Message)" }
    }
    return @{ Directory = $directory; Parent = $parent; Message = "Rust target cache: using $directory" }
}

function Get-NewestWrite([string] $directory, [datetime] $cutoff) {
    # Newest write under $directory, stopping early once something newer than
    # $cutoff proves the folder is in use.
    $newest = (Get-Item -LiteralPath $directory).LastWriteTimeUtc
    if ($newest -gt $cutoff) { return $newest }
    foreach ($item in Get-ChildItem -LiteralPath $directory -Recurse -Force -ErrorAction SilentlyContinue) {
        if ($item.LastWriteTimeUtc -gt $newest) { $newest = $item.LastWriteTimeUtc }
        if ($newest -gt $cutoff) { break }
    }
    return $newest
}

function Remove-StaleCacheDirectories([string] $label, [string] $parent, [string] $currentDirectory, [datetime] $now, [int] $maximumAgeDays = 14) {
    # Best effort: never throws. Removes sibling key folders under $parent that
    # have had no write in $maximumAgeDays, never the current one. Returns the
    # names of the folders it removed.
    $removed = @()
    try {
        if (-not $parent -or -not (Test-Path -LiteralPath $parent -PathType Container)) { return $removed }
        $cutoff = $now.ToUniversalTime().AddDays(-$maximumAgeDays)
        $currentFullName = if ($currentDirectory) { (Get-Item -LiteralPath $currentDirectory).FullName } else { $null }
        foreach ($sibling in Get-ChildItem -LiteralPath $parent -Directory -Force -ErrorAction SilentlyContinue) {
            if ($sibling.FullName -eq $currentFullName) { continue }
            try {
                if ((Get-NewestWrite $sibling.FullName $cutoff) -lt $cutoff) {
                    Remove-Item -LiteralPath $sibling.FullName -Recurse -Force -ErrorAction Stop
                    $removed += $sibling.Name
                }
            } catch { Write-Host "${label}: could not remove $($sibling.Name): $($_.Exception.Message)" }
        }
    } catch { Write-Host "${label}: cleanup skipped: $($_.Exception.Message)" }
    return $removed
}

function Remove-StaleCargoTargets([string] $parent, [string] $currentDirectory, [datetime] $now, [int] $maximumAgeDays = 14) {
    return Remove-StaleCacheDirectories 'Rust target cache' $parent $currentDirectory $now $maximumAgeDays
}

function Get-ZigCacheDirectory([string] $cacheRoot, [string] $zigVersion) {
    # Creates and write-probes the keyed local cache before returning it as usable.
    # Zig's cache is content addressed; the key only keeps a compiler upgrade
    # from sharing (and slowly outgrowing) one folder.
    if (-not $cacheRoot) {
        return @{ Directory = $null; Parent = $null; Message = 'Zig cache: not used, SCHOEN_LAB_BUILD_CACHE_ROOT is not set' }
    }
    if (-not (Test-Path -LiteralPath $cacheRoot -PathType Container)) {
        return @{ Directory = $null; Parent = $null; Message = 'Zig cache: not used, the cache root does not exist' }
    }
    if (-not $zigVersion -or -not $zigVersion.Trim()) {
        return @{ Directory = $null; Parent = $null; Message = 'Zig cache: not used, the zig version is unavailable' }
    }
    $key = Get-ShortHash $zigVersion.Trim()
    try {
        $parent = Join-Path (Convert-Path -LiteralPath $cacheRoot -ErrorAction Stop) 'agent-walker/zig-cache'
        $directory = Join-Path $parent $key
        $null = [System.IO.Directory]::CreateDirectory($directory)
        $probe = Join-Path $directory ([System.IO.Path]::GetRandomFileName())
        try { [System.IO.File]::WriteAllText($probe, '') }
        finally { [System.IO.File]::Delete($probe) }
    } catch {
        return @{ Directory = $null; Parent = $null; Message = "Zig cache: not used, could not create a cache under '${cacheRoot}': $($_.Exception.Message)" }
    }
    return @{ Directory = $directory; Parent = $parent; Message = "Zig cache: using $directory" }
}

function Get-GoDirectiveVersion([string] $goModPath) {
    $match = Select-String -LiteralPath $goModPath -Pattern '^go\s+(\d+(?:\.\d+){1,2})\s*$' | Select-Object -First 1
    if (-not $match) { return $null }
    return $match.Matches[0].Groups[1].Value
}

function Select-ProvisionedGo(
    [string] $storeRoot, [string] $goModPath, [string] $goDirectory,
    [scriptblock] $invoker = { param($root, $name) Invoke-ToolResolver $root $name },
    [scriptblock] $goRunner = {
        param($goExecutable, $arguments, $workingDirectory)
        Push-Location $workingDirectory
        try {
            $env:GOTOOLCHAIN = 'local'; $env:GOFLAGS = '-mod=readonly'; $env:GOPROXY = 'off'
            $lines = @(& $goExecutable @arguments 2>&1)
            return @{ Lines = $lines; ExitCode = $LASTEXITCODE }
        } finally { Pop-Location }
    }
) {
    # Returns @{ Directory = <bin folder or $null>; Message = <one log line> }.
    # GOPROXY=off makes a module the runner has not cached a failure here, so
    # provisioned Go is accepted only when the build needs no download; the
    # caller fails the job on a null Directory (the Message says why).
    $resolved = Resolve-ToolRoot 'go' $storeRoot $invoker
    if (-not $resolved.Root) { return @{ Directory = $null; Message = "Go: not usable, $($resolved.Reason)" } }
    $binDirectory = Join-Path $resolved.Root 'bin'
    $goExecutable = Join-Path $binDirectory 'go.exe'
    if (-not (Test-Path -LiteralPath $goExecutable)) { return @{ Directory = $null; Message = 'Go: not usable, the provisioned root has no bin/go.exe' } }
    $required = Get-GoDirectiveVersion $goModPath
    if (-not $required) { return @{ Directory = $null; Message = 'Go: not usable, go.mod has no go directive' } }
    $reported = & $goRunner $goExecutable @('version') $goDirectory
    $installed = [regex]::Match(([string] ($reported.Lines -join ' ')), 'go version go(\d+(?:\.\d+){1,2})(?:\s|$)')
    if ($reported.ExitCode -ne 0 -or -not $installed.Success) {
        return @{ Directory = $null; Message = 'Go: not usable, provisioned go version is unreadable' }
    }
    if ([version] $installed.Groups[1].Value -lt [version] $required) {
        return @{ Directory = $null; Message = "Go: not usable, provisioned go $($installed.Groups[1].Value) is older than go.mod $required" }
    }
    $modules = & $goRunner $goExecutable @('list', '-deps', '.') $goDirectory
    if ($modules.ExitCode -ne 0) {
        return @{ Directory = $null; Message = 'Go: not usable, module dependencies are not in the runner module cache' }
    }
    return @{ Directory = $binDirectory; Message = "Go: provisioned go $($installed.Groups[1].Value) used from $binDirectory" }
}
