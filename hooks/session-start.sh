#!/usr/bin/env bash
# SessionStart hook: makes manager/worker delegation the default behavior by
# injecting the orchestration rules + configured-worker inventory as context.
# Silent (single nudge line) when no workers are configured, to avoid noise.
set -uo pipefail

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

if [ -z "$inventory" ]; then
  echo "model-orchestration plugin: no model workers configured yet. If the user wants cheap-model delegation, suggest /model-orchestration:setup-worker."
  exit 0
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

cat <<EOF
<model-orchestration-defaults>
Delegation is ON by default in this environment. You (the smartest model) act
as MANAGER: do the planning, judgment, and review yourself, and DELEGATE these
to a worker below via Bash instead of doing them in your own context:
- implementation tasks that have a clear, complete spec
- token-hungry work: reading large documents, log digging, research sweeps,
  bulk/mechanical edits

Configured workers (headless Claude Code instances on other providers):
${inventory}
Dispatch: append --permission-mode acceptEdits for tasks that edit files.
Give a self-contained spec (paths, acceptance criteria) and require a short
summary with pointers, never raw dumps. Revision gate: audit every result
against the criteria before using it; on a miss, re-dispatch the SAME worker
with specific fixes; escalate (do it yourself) only after a second miss.
Judge the output, not the price tag.
Skip delegation when: the task needs your judgment/taste, it is small enough
that dispatch overhead exceeds the savings, or the user asks you to do it
directly. The orchestrating-model-workers skill has details and traps.
</model-orchestration-defaults>
EOF
