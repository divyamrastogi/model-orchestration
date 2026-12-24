#!/usr/bin/env bash
# setup-worker.sh — create and manage headless Claude Code "workers" backed by
# any Anthropic-compatible API (z.ai GLM, Kimi, DeepSeek, MiniMax, LiteLLM
# proxies, ...). Each worker is a fully isolated Claude Code identity under
# ~/.claude-workers/<name>/ with its own settings, auth, and history.
#
# Usage:
#   setup-worker.sh presets               # list known provider presets
#   setup-worker.sh create <name> --provider <preset> [overrides...]
#   setup-worker.sh create <name> --base-url <url> [--sonnet <model>] [--opus <model>] [--haiku <model>]
#   setup-worker.sh set-key <name>        # reads API key from stdin (never a CLI arg)
#   setup-worker.sh finalize <name>       # seed onboarding + run smoke test
#   setup-worker.sh refresh-models <name> [--dry-run]
#                                         # query the provider's model list and
#                                         # remap tiers to its newest models
#   setup-worker.sh list
#   setup-worker.sh remove <name>
#
# Security: API keys are never accepted as command-line arguments (they would
# leak into shell history and process lists). Add the key by editing the
# worker's settings.json, or pipe it to `set-key` (e.g. from a password manager:
#   op read op://vault/zai/apikey | setup-worker.sh set-key glm ).
set -euo pipefail

WORKERS_ROOT="${CLAUDE_WORKERS_ROOT:-$HOME/.claude-workers}"
PLACEHOLDER="PASTE_YOUR_API_KEY_HERE"
PROVIDERS_JSON="$(cd "$(dirname "$0")/.." && pwd)/providers.json"

die() { echo "error: $*" >&2; exit 1; }

worker_dir() { echo "$WORKERS_ROOT/$1"; }

require_worker() {
  [ -n "${1:-}" ] || die "worker name required"
  [ -d "$(worker_dir "$1")" ] || die "worker '$1' not found (run: setup-worker.sh create $1 --base-url ...)"
}

json_get() { # json_get <file> <dot.path>
  python3 - "$1" "$2" <<'PY'
import json, sys
obj = json.load(open(sys.argv[1]))
for k in sys.argv[2].split('.'):
    obj = obj[k]
print(obj)
PY
}

preset_field() { # preset_field <provider-id> <field>
  python3 - "$PROVIDERS_JSON" "$1" "$2" <<'PY'
import json, sys
providers = json.load(open(sys.argv[1]))["providers"]
if sys.argv[2] not in providers:
    print(f"unknown provider '{sys.argv[2]}'; available: {', '.join(providers)}", file=sys.stderr)
    sys.exit(1)
print(providers[sys.argv[2]].get(sys.argv[3], ""))
PY
}

cmd_presets() {
  python3 - "$PROVIDERS_JSON" <<'PY'
import json, sys
data = json.load(open(sys.argv[1]))
print(f"{'id':<10} {'label':<26} {'endpoint':<42} get key at")
for pid, p in data["providers"].items():
    print(f"{pid:<10} {p['label']:<26} {p['base_url']:<42} {p['key_url']}")
    if p.get("notes"):
        print(f"{'':<10} note: {p['notes']}")
PY
}

cmd_create() {
  local name="" base_url="" sonnet="" opus="" haiku="" provider=""
  name="${1:-}"; shift || true
  [ -n "$name" ] || die "usage: setup-worker.sh create <name> --provider <preset> | --base-url <url> [--sonnet m] [--opus m] [--haiku m]"
  echo "$name" | grep -Eq '^[a-z0-9][a-z0-9-]*$' || die "worker name must be lowercase letters, digits, hyphens"
  while [ $# -gt 0 ]; do
    case "$1" in
      --provider) provider="$2"; shift 2 ;;
      --base-url) base_url="$2"; shift 2 ;;
      --sonnet)   sonnet="$2";   shift 2 ;;
      --opus)     opus="$2";     shift 2 ;;
      --haiku)    haiku="$2";    shift 2 ;;
      *) die "unknown option: $1" ;;
    esac
  done
  if [ -n "$provider" ]; then
    # preset supplies defaults; explicit flags win
    [ -n "$base_url" ] || base_url="$(preset_field "$provider" base_url)" || exit 1
    [ -n "$sonnet" ]   || sonnet="$(preset_field "$provider" sonnet)"
    [ -n "$opus" ]     || opus="$(preset_field "$provider" opus)"
    [ -n "$haiku" ]    || haiku="$(preset_field "$provider" haiku)"
  fi
  [ -n "$base_url" ] || die "--base-url or --provider is required (see: setup-worker.sh presets)"

  local dir; dir="$(worker_dir "$name")"
  [ -e "$dir" ] && die "worker '$name' already exists at $dir"
  mkdir -p "$dir"

  # settings.json — model-mapping vars are only written if provided, so a
  # worker can also be a plain passthrough to the provider's defaults.
  python3 - "$dir/settings.json" "$base_url" "$sonnet" "$opus" "$haiku" <<'PY'
import json, sys
path, base_url, sonnet, opus, haiku = sys.argv[1:6]
env = {
    "ANTHROPIC_AUTH_TOKEN": "PASTE_YOUR_API_KEY_HERE",
    "ANTHROPIC_BASE_URL": base_url,
    "API_TIMEOUT_MS": "3000000",
}
if sonnet: env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = sonnet
if opus:   env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = opus
if haiku:  env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = haiku
with open(path, "w") as f:
    json.dump({"env": env}, f, indent=2)
    f.write("\n")
PY
  chmod 600 "$dir/settings.json"

  # Wrapper: exports everything from settings.json env as real environment
  # variables. This is NOT redundant — a worker spawned from inside another
  # Claude Code session inherits that session's ANTHROPIC_BASE_URL etc., and
  # environment variables take precedence over settings.json. Without these
  # explicit exports the worker sends this provider's key to the wrong API
  # and fails with 401.
  cat > "$dir/run" <<WRAPPER
#!/usr/bin/env bash
set -euo pipefail
export CLAUDE_CONFIG_DIR="$dir"
eval "\$(python3 - <<'PY'
import json, shlex
env = json.load(open("$dir/settings.json"))["env"]
for k, v in env.items():
    print(f"export {k}={shlex.quote(str(v))}")
PY
)"
unset ANTHROPIC_API_KEY CLAUDECODE CLAUDE_CODE_SESSION_ID CLAUDE_CODE_CHILD_SESSION 2>/dev/null || true
exec claude "\$@"
WRAPPER
  chmod 755 "$dir/run"

  cat <<EOF
Worker '$name' created at $dir

NEXT STEPS (an API key is required before the worker can run):
  1. Add your API key — either:
       - edit $dir/settings.json and replace $PLACEHOLDER, or
       - pipe it in:  printf '%s' 'your-key' | setup-worker.sh set-key $name
  2. Finalize and smoke-test:  setup-worker.sh finalize $name

The key stays in $dir/settings.json (chmod 600), read only by this worker.
EOF
}

cmd_set_key() {
  require_worker "${1:-}"
  local dir key; dir="$(worker_dir "$1")"
  if [ -t 0 ]; then
    printf 'Paste API key for worker %s (input hidden): ' "$1" >&2
    read -rs key; echo >&2
  else
    key="$(cat)"
  fi
  key="$(printf '%s' "$key" | tr -d '[:space:]')"
  [ -n "$key" ] || die "empty key"
  python3 - "$dir/settings.json" "$key" <<'PY'
import json, sys
path, key = sys.argv[1], sys.argv[2]
cfg = json.load(open(path))
cfg["env"]["ANTHROPIC_AUTH_TOKEN"] = key
with open(path, "w") as f:
    json.dump(cfg, f, indent=2)
    f.write("\n")
PY
  chmod 600 "$dir/settings.json"
  echo "Key stored for '$1'. Now run: setup-worker.sh finalize $1"
}

cmd_finalize() {
  require_worker "${1:-}"
  local name="$1" dir key; dir="$(worker_dir "$1")"
  key="$(json_get "$dir/settings.json" env.ANTHROPIC_AUTH_TOKEN)"
  [ "$key" != "$PLACEHOLDER" ] || die "API key not set yet — see 'create' output for how to add it"

  # Seed first-run state. Headless (-p) runs cannot answer the interactive
  # "use this API key?" onboarding prompt; without this seed they fail with
  # "Not logged in - Please run /login".
  python3 - "$dir/.claude.json" "$key" <<'PY'
import json, sys, os
path, key = sys.argv[1], sys.argv[2]
state = json.load(open(path)) if os.path.exists(path) else {}
state["hasCompletedOnboarding"] = True
approved = state.setdefault("customApiKeyResponses", {}).setdefault("approved", [])
suffix = key[-20:]
if suffix not in approved:
    approved.append(suffix)
with open(path, "w") as f:
    json.dump(state, f, indent=2)
PY

  # Re-sync tier mappings to the provider's newest usable models before the
  # smoke test so it exercises current models. Best-effort: a provider with
  # no model list must not block finalization — warn and keep presets.
  if ! (cmd_refresh_models "$name") 2>&1; then
    echo "warning: model refresh failed; keeping preset tier mappings in $dir/settings.json" >&2
  fi

  echo "Running smoke test (headless round-trip through the provider)..."
  local out
  out="$("$dir/run" -p "Reply with exactly this string and nothing else: WORKER_ONLINE" --model sonnet 2>&1)" || true
  if printf '%s' "$out" | grep -q "WORKER_ONLINE"; then
    cat <<EOF
✅ Worker '$name' is online.

Invoke it:
  headless task:      $dir/run -p "<task>" [--permission-mode acceptEdits]
  interactive shell:  $dir/run
  handy alias:        alias $name='$dir/run'   (add to your shell rc)
EOF
  else
    echo "❌ Smoke test failed. Provider response:" >&2
    printf '%s\n' "$out" | tail -5 >&2
    echo "Check the API key, base URL, and model names in $dir/settings.json" >&2
    exit 1
  fi
}

cmd_refresh_models() {
  # Providers have no "latest" alias, so tier mappings go stale as new models
  # ship. This queries the provider's /v1/models endpoint and remaps:
  #   sonnet + opus -> newest full-size model
  #   haiku         -> newest fast-tier model (flash/air/turbo/mini/lite),
  #                    falling back to the full-size model if none exists
  # A listed model is not necessarily usable — z.ai lists plan-gated models
  # (e.g. glm-5.3-flashx returns 1311 on the coding plan) — so each candidate
  # is probed with a 1-token request and skipped if the provider rejects it.
  # Tiers are never downgraded: a mapping only moves to a strictly newer model
  # (by the list's timestamps) or when its current model is no longer listed,
  # and a list with no timestamps at all leaves every mapping untouched. The
  # probed usable ids are cached in <worker-dir>/models.json.
  require_worker "${1:-}"
  local name="$1" dir dry="0"
  [ "${2:-}" = "--dry-run" ] && dry="1"
  dir="$(worker_dir "$name")"
  local base auth_key
  base="$(json_get "$dir/settings.json" env.ANTHROPIC_BASE_URL)"
  auth_key="$(json_get "$dir/settings.json" env.ANTHROPIC_AUTH_TOKEN)"
  [ "$auth_key" != "$PLACEHOLDER" ] || die "API key not set yet — see 'create' output for how to add it"
  base="${base%/}"

  # Some providers serve the model list only on their OpenAI-style root
  # (Moonshot: <base>/v1/models is 404, but https://api.moonshot.ai/v1/models
  # answers), so try in order: a modelsUrl saved by an earlier refresh, then
  # <base>/v1/models, then — for /anthropic base URLs — the provider root's
  # /v1/models and /models. First candidate answering HTTP 200 with a JSON
  # object containing a "data" list wins.
  local saved_url="" root="$base"
  saved_url="$(json_get "$dir/settings.json" modelsUrl 2>/dev/null || true)"
  case "$base" in
    */api/anthropic) root="${base%/api/anthropic}" ;;
    */anthropic)     root="${base%/anthropic}" ;;
  esac
  local candidates=("$base/v1/models") u body="" url="" out code
  [ -n "$saved_url" ] && candidates=("$saved_url" "${candidates[@]}")
  [ "$root" != "$base" ] && candidates+=("$root/v1/models" "$root/models")
  for u in "${candidates[@]}"; do
    # headers go through a curl config on stdin so the key never hits argv
    out="$(curl -sS -m 30 -K - "$u" -w $'\n%{http_code}' <<EOF
header = "x-api-key: $auth_key"
header = "Authorization: Bearer $auth_key"
header = "anthropic-version: 2023-06-01"
EOF
    )" || continue
    code="${out##*$'\n'}"
    body="${out%$'\n'*}"
    [ "$code" = "200" ] || continue
    printf '%s' "$body" | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if isinstance(d,dict) and isinstance(d.get("data"),list) else 1)' 2>/dev/null || continue
    url="$u"
    break
  done
  [ -n "$url" ] || die "could not list models from $base/v1/models — the provider may not expose a model list; set models manually in $dir/settings.json"

  # Remember the working endpoint at the top level of settings.json — NOT
  # under "env", whose every key the run wrapper exports as a real env var.
  if [ "$dry" != "1" ] && [ "$url" != "$saved_url" ]; then
    python3 - "$dir/settings.json" "$url" <<'PY'
import json, sys
path, url = sys.argv[1:3]
cfg = json.load(open(path))
cfg["modelsUrl"] = url
with open(path, "w") as f:
    json.dump(cfg, f, indent=2)
    f.write("\n")
PY
  fi

  MODELS_JSON="$body" WORKER_AUTH_KEY="$auth_key" python3 - "$dir/settings.json" "$dry" "$base" "$url" <<'PY'
import json, os, subprocess, sys
from datetime import datetime, timezone

path, dry, base, models_url = sys.argv[1], sys.argv[2] == "1", sys.argv[3], sys.argv[4]
auth_key = os.environ["WORKER_AUTH_KEY"]
cfg = json.load(open(path))
env = cfg["env"]
try:
    models = json.loads(os.environ["MODELS_JSON"]).get("data", [])
except json.JSONDecodeError:
    sys.exit("error: model list endpoint returned invalid JSON")
if not models:
    sys.exit("error: provider returned no models")

def ts(m):
    # Anthropic-style ISO created_at, or OpenAI-style epoch 'created'
    v = m.get("created_at") or m.get("created") or 0
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return 0
    return float(v)

# whole-token match: a prefix match would read "minimax" as "mini"
FAST_MARKERS = {"flash", "flashx", "air", "turbo", "mini", "lite", "haiku", "light"}
def is_fast(m):
    parts = m["id"].lower().replace(".", "-").split("-")
    return bool(FAST_MARKERS & set(parts))

listed = {m["id"].lower() for m in models}
def is_variant(m):
    # "<listed id>-<suffix>" is a specialty build (-legal, -code, -highspeed)
    # unless the suffix only names a size/speed tier or a date stamp. It stays
    # usable through --model but never takes over a tier by itself.
    parts = m["id"].lower().split("-")
    return any(
        "-".join(parts[:i]) in listed
        and not all(t in FAST_MARKERS | {"pro", "max", "plus"} or t.isdigit()
                    for t in parts[i:])
        for i in range(1, len(parts)))

_probe_cache = {}
def usable(model_id):
    if model_id in _probe_cache:
        return _probe_cache[model_id]
    # 1-token probe; curl headers via stdin config so the key never hits argv
    probe = json.dumps({"model": model_id, "max_tokens": 1,
                        "messages": [{"role": "user", "content": "hi"}]})
    hdrs = (f'header = "x-api-key: {auth_key}"\n'
            f'header = "Authorization: Bearer {auth_key}"\n'
            'header = "anthropic-version: 2023-06-01"\n'
            'header = "content-type: application/json"\n')
    r = subprocess.run(
        ["curl", "-s", "-m", "60", "-o", "/dev/null", "-w", "%{http_code}",
         "-K", "-", "-X", "POST", "-d", probe, f"{base}/v1/messages"],
        input=hdrs, capture_output=True, text=True)
    code = r.stdout.strip()
    if code != "200":
        print(f"  skipping {model_id}: provider rejected test request (HTTP {code or '?'})")
    _probe_cache[model_id] = code == "200"
    return _probe_cache[model_id]

def pick(candidates):
    return next((m["id"] for m in candidates if usable(m["id"])), None)

# newest first; tie-break equal timestamps by id so e.g. glm-5.3 beats glm-5.2.
# Models without a timestamp cannot be ranked — they keep the provider's list
# order after the dated ones.
dated = sorted((m for m in models if ts(m) > 0),
               key=lambda m: (ts(m), m["id"]), reverse=True)
undated = [m for m in models if ts(m) == 0]
ordered = dated + undated

# Probe the newest 12 and cache the results in <worker-dir>/models.json so
# the session inventory can advertise ids usable via --model <any-id>.
usable_ids, rejected_ids = [], []
for m in ordered[:12]:
    (usable_ids if usable(m["id"]) else rejected_ids).append(m["id"])
if not dry:
    cache_path = os.path.join(os.path.dirname(path), "models.json")
    with open(cache_path, "w") as f:
        json.dump({"checked_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                   "models_url": models_url,
                   "usable": usable_ids,
                   "rejected": rejected_ids}, f, indent=2)
        f.write("\n")
    os.chmod(cache_path, 0o600)

by_id = {m["id"]: m for m in models}
def should_replace(old_id, new_id):
    # never downgrade: a tier only moves to a strictly newer model, or when
    # its current model is no longer listed (retired). A listed model that
    # fails the probe is kept — rate limits also return 429, and this runs
    # unattended, so a transient failure must not swap in an older model.
    if old_id not in by_id:
        return True
    return ts(by_id[new_id]) > ts(by_id[old_id])

if not dated:
    print("provider gives no release dates; tier mappings left unchanged")
else:
    tierable = [m for m in ordered if not is_variant(m)]
    full = [m for m in tierable if not is_fast(m)]
    fast = [m for m in tierable if is_fast(m)]
    primary = pick(full) or pick(fast)
    if not primary:
        sys.exit("error: no listed model accepted a test request — check the API key and plan")
    light = (pick(fast) if fast else None) or primary

    changes = []
    for var, model in (("ANTHROPIC_DEFAULT_SONNET_MODEL", primary),
                       ("ANTHROPIC_DEFAULT_OPUS_MODEL", primary),
                       ("ANTHROPIC_DEFAULT_HAIKU_MODEL", light)):
        old = env.get(var)
        tier = var.split("_")[2].lower()
        if old == model:
            print(f"  {tier:<7} {old:>20} -> {model}")
        elif old is not None and not should_replace(old, model):
            print(f"  {tier:<7} {old:>20} -> {old}  (kept; {model} is not newer)")
        else:
            print(f"  {tier:<7} {old or '(provider default)':>20} -> {model}  <- changed")
            env[var] = model
            changes.append(var)

    if not changes:
        print("Already on the newest models; nothing to do.")
    elif dry:
        print("Dry run — settings.json not modified.")
    else:
        with open(path, "w") as f:
            json.dump(cfg, f, indent=2)
            f.write("\n")
        print("Updated. Verify with a smoke test, e.g.:")
        print('  <worker>/run -p "Reply OK" --model sonnet')
PY
  chmod 600 "$dir/settings.json"
}

cmd_list() {
  [ -d "$WORKERS_ROOT" ] || { echo "no workers"; return; }
  local d name url
  for d in "$WORKERS_ROOT"/*/; do
    [ -f "$d/settings.json" ] || continue
    name="$(basename "$d")"
    url="$(json_get "$d/settings.json" env.ANTHROPIC_BASE_URL 2>/dev/null || echo '?')"
    key="$(json_get "$d/settings.json" env.ANTHROPIC_AUTH_TOKEN 2>/dev/null || echo '')"
    if [ "$key" = "$PLACEHOLDER" ]; then status="needs key"; else status="configured"; fi
    printf '%-16s %-12s %s\n' "$name" "$status" "$url"
  done
}

cmd_remove() {
  require_worker "${1:-}"
  rm -rf "$(worker_dir "$1")"
  echo "Worker '$1' removed."
}

case "${1:-}" in
  presets)  shift; cmd_presets "$@" ;;
  create)   shift; cmd_create "$@" ;;
  set-key)  shift; cmd_set_key "$@" ;;
  finalize) shift; cmd_finalize "$@" ;;
  refresh-models) shift; cmd_refresh_models "$@" ;;
  list)     shift; cmd_list "$@" ;;
  remove)   shift; cmd_remove "$@" ;;
  *) sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
