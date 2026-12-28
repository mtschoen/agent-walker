#!/usr/bin/env bash
# Install the native walker and the stdlib-only
# session-search CLI at ~/.local/bin. Smoke test before reporting success.
#
# Usage: install.sh
set -euo pipefail

if [[ $# -gt 0 ]]; then
    echo "install.sh: unknown argument: $1" >&2
    echo "Usage: install.sh" >&2
    exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Build whichever impl this host has a toolchain for. C++ is the production
# binary and is tried first; Go and Rust are conformance-equal fallbacks for
# hosts without a C++ toolchain (e.g. SteamOS's immutable root, where there is
# no cmake/cc at all but a user-local `go` works). Each builder writes its tool
# output to stderr and prints ONLY the resulting binary path to stdout, so the
# caller can capture the path via command substitution; a non-zero return means
# "toolchain absent or build failed, try the next one".
# One stderr line naming why C++, the production binary, was passed over, so a
# host never lands on a fallback without anyone noticing.
skip_cpp() {
    echo "install.sh: C++ walker skipped: $1" >&2
}

build_cpp() {
    command -v cmake >/dev/null 2>&1 || { skip_cpp "cmake not found"; return 1; }
    local build_dir="cpp/build"
    local generator=()
    # cmake defaults to Unix Makefiles here and cannot configure without make.
    # Git Bash is left alone: its default generator is not Makefiles.
    if [[ "$OSTYPE" != msys* && "$OSTYPE" != cygwin* && -z "${CMAKE_GENERATOR:-}" ]] \
            && ! command -v make >/dev/null 2>&1 \
            && ! command -v gmake >/dev/null 2>&1; then
        command -v ninja >/dev/null 2>&1 \
            || { skip_cpp "neither make nor ninja found"; return 1; }
        generator=(-G Ninja)
        # cmake refuses to change the generator of a configured tree. Leave
        # that tree as it is and configure a sibling instead.
        if [[ -f "$build_dir/CMakeCache.txt" ]] \
                && [[ "$(<"$build_dir/CMakeCache.txt")" != *CMAKE_GENERATOR:INTERNAL=Ninja* ]]; then
            build_dir="cpp/build-ninja"
            echo "install.sh: cpp/build uses another generator; building in $build_dir" >&2
        fi
    fi
    # The ${array[@]+...} form keeps an empty array legal under set -u in bash 3.2.
    if ! cmake -S cpp -B "$build_dir" ${generator[@]+"${generator[@]}"} \
            -DCMAKE_BUILD_TYPE=Release >&2; then
        if [[ -z "${CC:-}" ]] && ! command -v cc >/dev/null 2>&1 \
                && ! command -v gcc >/dev/null 2>&1 \
                && ! command -v clang >/dev/null 2>&1; then
            skip_cpp "cmake configure failed; no C compiler (cc, gcc, clang) on PATH and CC is unset"
        else
            skip_cpp "cmake configure failed (see the output above)"
        fi
        return 1
    fi
    cmake --build "$build_dir" --config Release -j >&2 \
        || { skip_cpp "cmake build failed (see the output above)"; return 1; }
    # Check .exe variants first because git-bash on Windows resolves
    # `[[ -f "walker" ]]` true for an existing `walker.exe`, which would land us
    # on the wrong candidate string and skip the case-based suffix below.
    local candidate
    for candidate in "$build_dir/Release/walker.exe" "$build_dir/walker.exe" \
            "$build_dir/Release/walker" "$build_dir/walker"; do
        if [[ -f "$candidate" ]]; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    skip_cpp "cmake succeeded but left no walker binary under $build_dir"
    return 1
}

build_go() {
    command -v go >/dev/null 2>&1 || return 1
    # CGO off so the pure-Go linker is used -- no system `cc` required.
    ( cd go && CGO_ENABLED=0 go build -o walker . ) >&2 || return 1
    [[ -f go/walker ]] && { printf '%s\n' "go/walker"; return 0; }
    return 1
}

build_rust() {
    command -v cargo >/dev/null 2>&1 || return 1
    # rustc shells out to a system linker; skip if there is no C compiler.
    command -v cc >/dev/null 2>&1 || command -v gcc >/dev/null 2>&1 \
        || command -v clang >/dev/null 2>&1 || return 1
    ( cd rust && cargo build --release ) >&2 || return 1
    [[ -f rust/target/release/walker ]] && {
        printf '%s\n' "rust/target/release/walker"
        return 0
    }
    return 1
}

# Copy to a temporary file beside the destination, then rename it into place:
# a plain cp onto a running binary fails with "Text file busy".
install_walker_binary() {
    local source_path="$1" destination="$2" staging
    staging="$(mktemp "$destination.XXXXXX")"
    cp "$source_path" "$staging"
    chmod 755 "$staging"
    mv -f "$staging" "$destination"
}

# Remove the second binary copy that earlier installs left in the install directory.
remove_legacy_alias() {
    rm -f "$1/claude-walker" "$1/claude-walker.exe" 2>/dev/null || true
}

walker_bin=""
for builder in build_cpp build_go build_rust; do
    if walker_bin="$("$builder")"; then
        echo "built walker via ${builder#build_}: $walker_bin" >&2
        break
    fi
done
if [[ -z "$walker_bin" ]]; then
    echo "install.sh: no usable toolchain to build the walker." >&2
    echo "            install one of: cmake + a C++ compiler, or go, or cargo + cc." >&2
    exit 1
fi

mkdir -p "$HOME/.local/bin"
target="$HOME/.local/bin/agent-walker"
case "$walker_bin" in
    *.exe) target="$target.exe" ;;
esac
install_walker_binary "$walker_bin" "$target"
remove_legacy_alias "$HOME/.local/bin"
echo "installed $walker_bin -> $target"

# Both smoke tests run against an empty temporary root with --no-config, so
# they never walk the real transcripts (a whole fleet can take a minute).
smoke_root="$(mktemp -d)"
trap 'rmdir "$smoke_root" 2>/dev/null || true' EXIT

# Smoke test: bare-flag invocation routes to cost mode.
if "$target" --period 86400 --win-start 0 --projects-root "$smoke_root" --no-config >/dev/null; then
    echo "smoke test ok"
else
    echo "smoke test FAILED" >&2
    exit 1
fi

# Smoke test: pace-hourly exits 0 over an empty window.
if "$target" pace-hourly --win-start 0 --now 10 --projects-root "$smoke_root" --no-config >/dev/null; then
    echo "pace-hourly smoke test ok"
else
    echo "pace-hourly smoke test FAILED" >&2
    exit 1
fi

# The session-search CLI needs Python 3.9+. Hosts expose it as python3,
# python, or only a versioned python3.N, so probe each candidate and bake the
# first usable one into the installed launcher.
find_python() {
    local candidate
    for candidate in python3 python \
            python3.20 python3.19 python3.18 python3.17 python3.16 python3.15 \
            python3.14 python3.13 python3.12 python3.11 python3.10 python3.9; do
        if command -v "$candidate" >/dev/null 2>&1 \
                && "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' \
                    >/dev/null 2>&1; then
            absolute_path "$(command -v "$candidate")"
            return 0
        fi
    done
    return 1
}

# command -v can answer with a PATH-relative name; the launcher runs from any
# directory, so persist an absolute path.
absolute_path() {
    local directory
    directory="$(cd "$(dirname "$1")" && pwd -P)" || return 1
    printf '%s/%s\n' "$directory" "$(basename "$1")"
}

# Quote a value as one literal POSIX-shell word for the generated launcher, so
# metacharacters in HOME or an interpreter directory are never executed.
shell_quote() {
    printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

# write_search_launcher <launcher> <python> <script>
write_search_launcher() {
    printf '#!/bin/sh\nexec %s %s "$@"\n' "$(shell_quote "$2")" "$(shell_quote "$3")" > "$1"
    chmod +x "$1"
}

if ! python_bin="$(find_python)"; then
    echo "install.sh: no Python 3.9 or newer found (tried python3, python, python3.N); install Python 3.9 or newer." >&2
    exit 1
fi

search_target="$HOME/.local/bin/agent-walker-search"
search_script="$HOME/.local/bin/agent-walker-search.py"
cp "$SCRIPT_DIR/search/session_search.py" "$search_script"
cp "$SCRIPT_DIR/search/opencode_search.py" "$HOME/.local/bin/opencode_search.py"
cp "$SCRIPT_DIR/shared/process_safe.py" "$HOME/.local/bin/process_safe.py"
write_search_launcher "$search_target" "$python_bin" "$search_script"
echo "installed session-search CLI -> $search_target (python: $python_bin)"

if "$search_target" --help >/dev/null; then
    echo "session-search smoke test ok"
else
    echo "session-search smoke test FAILED" >&2
    exit 1
fi

if ! command -v agent-walker >/dev/null 2>&1 \
        || ! command -v agent-walker-search >/dev/null 2>&1; then
    echo
    echo "Note: $HOME/.local/bin is not on PATH. Add it before the recency-nudge"
    echo "hook, status line, or session-search skill can find their commands by name."
fi
