#!/usr/bin/env bash
# Git Bash launcher for agent-walker-search on Windows. Git Bash does not run a
# `.bat` under its extensionless name, so install.bat copies this beside the
# `.bat` as `agent-walker-search`. Interpreter choice mirrors the `.bat`:
# `py -3` when it is Python 3.9 or newer, otherwise `python` under the same check.
script="$(dirname "$0")/agent-walker-search.py"
# Git Bash rewrites slash-bearing arguments into Windows paths when it starts a
# native program, so `--query /wrap` would search for a path. Exclude the query
# from that rewrite. An exclusion is a prefix match that could also catch the
# script path, so convert the script path here.
if command -v cygpath >/dev/null 2>&1; then
    script="$(cygpath -m "$script")"
fi
previous=
for argument in "$@"; do
    excluded=
    if [ "$previous" = --query ]; then
        case "$argument" in */*) excluded=$argument ;; esac
    else
        case "$argument" in --query=*/*) excluded=--query= ;; esac
    fi
    if [ -n "$excluded" ]; then
        export MSYS2_ARG_CONV_EXCL="$excluded${MSYS2_ARG_CONV_EXCL:+;$MSYS2_ARG_CONV_EXCL}"
    fi
    previous=$argument
done
supported='import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)'
if command -v py >/dev/null 2>&1 && py -3 -c "$supported" >/dev/null 2>&1; then
    exec py -3 "$script" "$@"
fi
if python -c "$supported" >/dev/null 2>&1; then
    exec python "$script" "$@"
fi
echo "agent-walker-search: no Python 3.9 or newer found (tried py -3, python); install Python 3.9 or newer." >&2
exit 1
