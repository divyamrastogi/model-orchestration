#!/usr/bin/env bash
# SessionStart hook: makes manager/worker delegation the default behavior by
# injecting the orchestration rules + configured-worker inventory as context,
# and shows the user a one-line all-time token-savings summary when workers
# have taken work off Claude. Output is JSON: the model gets the rules via
# hookSpecificOutput.additionalContext, the user sees the savings line as
# systemMessage. Opt out with MODEL_ORCHESTRATION_DELEGATION=off (delegation
# defaults) or MODEL_ORCHESTRATION_SAVINGS=off (the savings line only).
set -uo pipefail

case "$(printf '%s' "${MODEL_ORCHESTRATION_DELEGATION:-on}" | tr '[:upper:]' '[:lower:]')" in
  off|0|false|no|disabled) exit 0 ;;
esac

WORKERS_ROOT="${CLAUDE_WORKERS_ROOT:-$HOME/.claude-workers}"

inventory=""
if [ -d "$WORKERS_ROOT" ]; then
  for d in "$WORKERS_ROOT"/*/; do
    [ -f "$d/settings.json" ] || continue
    grep -q "PASTE_YOUR_API_KEY_HERE" "$d/settings.json" && continue
    name="$(basename "$d")"
    line="$(python3 - "$d/settings.json" "$name" "${d}run" 2>/dev/null <<'PY'
import json, os, sys
env = json.load(open(sys.argv[1]))["env"]
tiers = []
for flag, var in (("sonnet","ANTHROPIC_DEFAULT_SONNET_MODEL"),
                  ("opus","ANTHROPIC_DEFAULT_OPUS_MODEL"),
                  ("haiku","ANTHROPIC_DEFAULT_HAIKU_MODEL")):
    if var in env:
        tiers.append(f"--model {flag} -> {env[var]}")
tier_s = "; ".join(tiers) if tiers else "provider defaults"
line = f"- {sys.argv[2]}: `{sys.argv[3]} -p \"<task>\"` ({tier_s})"
# refresh-models caches the probed usable ids in models.json; advertise them
# so any id can be dispatched with --model. A missing/malformed cache must
# never break the inventory line.
try:
    cache = json.load(open(os.path.join(os.path.dirname(sys.argv[1]), "models.json")))
    usable = cache.get("usable") if isinstance(cache, dict) else None
    if isinstance(usable, list) and usable:
        ids = ", ".join(str(i) for i in usable[:8])
        more = ", …" if len(usable) > 8 else ""
        line += f"; any model via --model <id>: {ids}{more}"
except (OSError, ValueError):
    pass
print(line)
PY
)"
    [ -n "$line" ] && inventory="${inventory}${line}
"
  done
fi

if [ -n "$inventory" ]; then
  workers_block="Configured workers (headless Claude Code on other providers, flat-rate;
prefer these for anything they can do):
${inventory}Dispatch via Bash; append --permission-mode acceptEdits for tasks that edit
files. Inside Workflows or the Agent tool, use the
model-orchestration:worker-dispatch agent to reach a worker."
else
  workers_block="No external model workers are configured, so route to Claude subagents
only. If the user wants flat-rate workers (GLM, Kimi, DeepSeek, ...), suggest
/model-orchestration:setup-worker."
fi

# Auto-refresh: keep each worker's tier mappings synced to the provider's
# newest usable models, at most once per 24h per worker, in the background so
# session start is never blocked. Local models are hand-picked, so workers
# whose base URL points at localhost are skipped. Opt out per worker with:
#   touch <worker-dir>/.no-auto-refresh
# Last run's output is kept in <worker-dir>/model-refresh.log.
SETUP_SH="$(cd "$(dirname "$0")/.." && pwd)/scripts/setup-worker.sh"
if [ -f "$SETUP_SH" ]; then
  for d in "$WORKERS_ROOT"/*/; do
    [ -f "$d/settings.json" ] || continue
    grep -q "PASTE_YOUR_API_KEY_HERE" "$d/settings.json" && continue
    [ -f "$d/.no-auto-refresh" ] && continue
    [ -n "$(find "$d" -maxdepth 1 -name .model-refresh-stamp -mtime -1 2>/dev/null)" ] && continue
    host="$(python3 - "$d/settings.json" 2>/dev/null <<'PY' || true
import json, sys
from urllib.parse import urlparse
print(urlparse(json.load(open(sys.argv[1]))["env"].get("ANTHROPIC_BASE_URL", "")).hostname or "")
PY
)"
    case "$host" in localhost|127.0.0.1|"::1") continue ;; esac
    touch "$d/.model-refresh-stamp"
    nohup bash "$SETUP_SH" refresh-models "$(basename "$d")" \
      </dev/null >"$d/model-refresh.log" 2>&1 &
  done
fi

# All-time token-savings line for the user (empty when nothing is recorded or
# MODEL_ORCHESTRATION_SAVINGS is off). Never fails the hook.
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
savings_line="$(python3 "$SCRIPT_DIR/../scripts/usage.py" session-start-line 2>/dev/null)" \
  || savings_line=""

# Heredoc lives in a function: bash 3.2 (macOS /bin/bash) misparses a heredoc
# containing apostrophes when it is nested directly inside $( ).
emit_context() {
  cat <<EOF
<model-orchestration-defaults>
Delegation is ON by default. You (the smartest model) are the MANAGER: you
plan, judge, and review. For EVERY task the user assigns, first break it into
subtasks and route each one to the cheapest capable executor before doing any
of it yourself:
- external worker (below): well-specced implementation, tests, refactors, and
  token-hungry work (reading large docs, log digging, research sweeps,
  bulk/mechanical edits)
- Agent tool with model "sonnet": well-specced work that needs in-session
  tools a headless worker can't reach (MCP servers, browser, session
  hooks), or when no worker fits
- Agent tool with model "haiku": mechanical edits, searches, formatting
- yourself: planning, architecture, judgment, taste, review, and anything
  ambiguous with no spec yet
Independent subtasks run in parallel.

${workers_block}

Every delegated subtask gets a self-contained spec (paths, acceptance
criteria) and must return a short summary with pointers, never a raw dump.
Revision gate: audit each result against its criteria before using it; on a
miss, send the SAME executor back with specific fixes; escalate (do it
yourself) only after a second miss. Judge the output, not the price tag.
Before your first dispatch this session, load the orchestrating-model-workers
skill for dispatch details and known traps.

Do it yourself instead when: the whole task is a one-liner or quick answer
where dispatch overhead beats the savings, or it is pure judgment/taste work.
Opt-out: if the user says "don't delegate", "do it yourself", or similar,
stop delegating for the rest of the session. To disable these defaults
permanently, set MODEL_ORCHESTRATION_DELEGATION=off (settings.json "env").
</model-orchestration-defaults>
EOF
}
context="$(emit_context)"

# Emit the hook output as JSON (encoded with json.dumps, never hand-built):
# systemMessage shows the savings line to the user when there is one;
# additionalContext keeps feeding the rules to the model.
if ! SAVINGS_LINE="$savings_line" CONTEXT="$context" python3 2>/dev/null <<'PY'
import json, os
out = {}
line = os.environ.get("SAVINGS_LINE", "")
if line:
    out["systemMessage"] = line
out["hookSpecificOutput"] = {
    "hookEventName": "SessionStart",
    "additionalContext": os.environ.get("CONTEXT", ""),
}
print(json.dumps(out))
PY
then
  # Plain SessionStart stdout is also added as context: keep the rules flowing.
  printf '%s\n' "$context"
fi
exit 0
