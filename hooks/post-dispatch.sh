#!/usr/bin/env bash
# PostToolUse hook (matcher "Bash|Agent"): after a worker dispatch, show the
# user a one-line token-savings notice. usage.py decides whether the tool use
# was actually a dispatch and prints nothing otherwise. Any error is
# swallowed — hooks must never fail loudly.
set -uo pipefail

python3 "$(dirname "$0")/../scripts/usage.py" hook-post-dispatch 2>/dev/null || true
exit 0
