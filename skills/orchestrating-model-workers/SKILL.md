---
name: orchestrating-model-workers
description: Use when the user wants to delegate work to cheaper or alternate models inside Claude Code — e.g. z.ai GLM, Kimi, DeepSeek, MiniMax, OpenRouter/LiteLLM proxies, or any Anthropic-compatible API — or asks about multi-model orchestration, manager/worker setups, headless worker instances, routing token-hungry work to a flat-rate coding plan, running a second provider alongside their Anthropic subscription, or when a spawned claude -p worker fails with "401 Invalid bearer token" or "Not logged in - Please run /login", or before dispatching any subtask while model-orchestration delegation defaults are active.
---

# Orchestrating Model Workers

Run the smartest model as a **manager** (plans, judges, reviews) and dispatch
implementation and token-hungry work to **workers** — isolated headless Claude
Code instances backed by any Anthropic-compatible API. One `claude` binary,
many identities: each worker owns a config dir under `~/.claude-workers/<name>/`
with its own settings, auth, and history, so the user's main Anthropic setup is
never touched.

## When NOT to use

- Provider has no Anthropic-compatible endpoint (GUI apps like ZCode have no
  CLI; OpenAI-format-only APIs need a translating proxy such as LiteLLM first).
- Single quick task — dispatch overhead beats the savings; just do it.

## Delegation defaults and opt-out

The session-start hook makes delegation the default: every task's subtasks
route down a ladder — external worker first, then a Sonnet subagent for tasks
needing in-session tools a headless worker can't reach, then a Haiku subagent
for mechanical edits — while the manager keeps planning, judgment, and review.
Opt out by setting MODEL_ORCHESTRATION_DELEGATION=off (settings.json "env"),
or by saying "don't delegate" in chat (current session only).

## Setting up a worker

Optional pre-flight — sanity-check the endpoint before creating anything
(expect an HTTP 4xx auth error, NOT 404 or a DNS failure):

```bash
curl -s -o /dev/null -w '%{http_code}\n' <base-url>/v1/messages -X POST
```

Run the bundled script (every command prints its next steps; `create` refuses
to overwrite an existing worker — on "already exists", use `list` to inspect
and `remove` to rebuild, don't retry blindly). Prefer a preset — run
`setup-worker.sh presets` for known providers, and when the user hasn't named
one, offer them the preset list as a choice instead of asking for URLs:

```bash
"${CLAUDE_PLUGIN_ROOT}/scripts/setup-worker.sh" create glm --provider zai
# or fully manual, for any Anthropic-compatible endpoint:
"${CLAUDE_PLUGIN_ROOT}/scripts/setup-worker.sh" create glm \
  --base-url https://api.z.ai/api/anthropic \
  --sonnet glm-5.4 --opus glm-5.4 --haiku glm-5.3-flash
```

Providers ship new models but expose no "latest" alias, so mappings go stale.
`refresh-models` re-syncs a worker to the provider's newest **usable** models:
newest full-size model → sonnet/opus, newest fast-tier model → haiku. A model
being listed does not mean the plan can use it (z.ai lists plan-gated models
like glm-5.3-flashx), so every candidate is probed with a 1-token request and
skipped on rejection — the pick falls back to the next-newest model that
actually answers. Specialty builds (a listed id plus a suffix such as
`-legal`, `-code` or `-highspeed`) never take over a tier; dispatch them with
`--model` when you want one.

```bash
"${CLAUDE_PLUGIN_ROOT}/scripts/setup-worker.sh" refresh-models glm --dry-run  # preview
"${CLAUDE_PLUGIN_ROOT}/scripts/setup-worker.sh" refresh-models glm           # apply
```

This also runs **automatically**: the plugin's SessionStart hook refreshes
each configured worker in the background at most once per 24h, so new models
are adopted shortly after the provider releases them — except local workers
(localhost base URLs), whose models are hand-picked and never auto-refreshed.
Opt any worker out with `touch <worker-dir>/.no-auto-refresh`; the last run's
output is in `<worker-dir>/model-refresh.log`.

Discovery and safety rules: some providers serve the model list only on their
OpenAI-style root (Moonshot 404s `<base>/v1/models`), so the working URL is
retried at the provider root and remembered in settings.json. Refresh never
downgrades — a tier only moves to a strictly newer model, or when its current
model is no longer listed (a failed probe alone never triggers a swap, since
rate limits also return 429); a provider that lists no release dates
(DeepSeek) leaves mappings untouched. Every run also probes the newest models
and caches usable ids in `<worker-dir>/models.json` (surfaced in the session
inventory) — any cached id can be dispatched ad hoc with
`run -p "<task>" --model <id>`.

Then **the user adds their API key** — never accept a key as a command-line
argument, and if the user pastes one in chat, warn them to rotate it later:

1. Edit `~/.claude-workers/glm/settings.json`, replace `PASTE_YOUR_API_KEY_HERE`
   — or pipe from a secret store: `op read ... | setup-worker.sh set-key glm`
2. `setup-worker.sh finalize glm` — seeds first-run state and smoke-tests a
   real round-trip. Do not skip: an unfinalized worker fails headless.

Model mapping flags translate Claude Code's internal tiers: `--sonnet` is what
the worker uses when invoked with `--model sonnet`, etc. Check the provider's
docs for its Anthropic endpoint URL and model names. Only invoke tiers you
mapped: an unmapped tier (e.g. `--model opus` with no `--opus` flag) passes
Anthropic's model name straight to the provider, which usually errors.

## Dispatching work

```bash
~/.claude-workers/glm/run -p "Implement X per spec in docs/plans/foo.md. \
Return a one-paragraph summary with file paths, not full diffs." \
  --permission-mode acceptEdits
```

- Give workers a **complete spec** (files, acceptance criteria, constraints);
  they run unsupervised.
- Demand **summaries with pointers**, never raw dumps into the manager context.
- **Audit every result** against the task criteria before using it (run the
  tests, read the diff). Misses go back to the *same* worker with specific
  revision notes; escalate to a smarter model only after a second miss.
  Judge the output, not the price tag.
- To install these rules permanently, append `templates/delegation-rules.md`
  (in this skill's directory) to the user's `~/.claude/CLAUDE.md`.

## Local model workers (Ollama, llama.cpp, LM Studio)

Ollama ≥ v0.14.0 ships a native Anthropic-compatible `/v1/messages` endpoint,
so a local worker is just:

```bash
setup-worker.sh create local --provider ollama --sonnet qwen3-coder:30b
printf 'ollama' | setup-worker.sh set-key local   # literal 'ollama' — required but ignored
setup-worker.sh finalize local
```

Pick the model from `ollama list` — it must be instruct-tuned with tool
calling to be useful as a coding worker. Verified caveats (live-tested 2026-07):

- **MLX-variant models hang** on `/v1/messages` even though they work on the
  OpenAI route — use GGUF variants behind the Anthropic endpoint.
- **Older Ollama builds wedge under Claude Code**: it calls
  `/v1/messages/count_tokens`, and versions that 404 it can become unresponsive
  afterward (ollama/ollama#13949) — every later request hangs with 0 bytes.
  Unwedge with `ollama stop <model>`; the real fix is upgrading Ollama.
- If your Ollama can't be upgraded, front it with a LiteLLM proxy
  (`litellm --model ollama/<model>`) and point the worker's `--base-url` at
  the proxy — it translates the Anthropic API onto Ollama's OpenAI route.
- Expectations: local 7–30B models trail flat-rate cloud workers badly on
  agentic coding, and Claude Code's large system prompt makes laptop prefill
  slow. Position local workers for privacy/offline needs and simple bulk
  tasks, not as the primary implementer.

Any other local runtime exposing an Anthropic-compatible endpoint (llama.cpp
`llama-server`, LM Studio, an Olla/LiteLLM proxy) works the same way: point
`--base-url` at it and map the tiers.

## Workers inside Workflows and subagents

Workflow `agent()` calls and the Agent tool only accept Claude model tiers —
they cannot route to another provider directly. Bridge with the plugin's
`worker-dispatch` agent (a thin coordinator that shells out to a worker and
relays its summary), keeping Claude for the audit stage:

```js
const results = await pipeline(tasks,
  t => agent(`Worker: glm. Task spec: ${t.spec}`,
             {agentType: 'model-orchestration:worker-dispatch', effort: 'low',
              phase: 'Implement'}),
  (r, t) => agent(`Audit this result against the criteria: ${t.criteria}\n${r}`,
                  {phase: 'Audit'})   // revision gate stays on Claude
)
```

Keep fan-out modest (~4–8 concurrent dispatches): each one is a real `claude`
process on your machine, and the provider's rate limits stack under the
workflow's own concurrency cap.

## Critical traps (verbatim failures without this setup)

| Symptom | Cause | Fix |
|---|---|---|
| `401 Invalid bearer token` from a spawned worker | Worker inherited `ANTHROPIC_BASE_URL`/`ANTHROPIC_API_KEY` env vars from the parent Claude session — **env vars override settings.json** — so the provider key went to the wrong API | Always invoke via the worker's `run` wrapper, never bare `CLAUDE_CONFIG_DIR=... claude`. The wrapper uses two mechanisms: it re-exports every settings.json env var (overriding inherited `ANTHROPIC_BASE_URL`), and it `unset`s `ANTHROPIC_API_KEY` (workers auth via `ANTHROPIC_AUTH_TOKEN`, so that var must not exist at all) |
| `Not logged in · Please run /login` in `-p` mode | Fresh config dir; headless runs can't answer the interactive "use this API key?" prompt | Run `setup-worker.sh finalize <name>` — it seeds `hasCompletedOnboarding` and the key approval |
| `token expired or incorrect` from provider | Truncated key (many providers use `id.secret` format — both halves needed), or key not enabled for the coding-plan endpoint | `curl` the provider endpoint directly to isolate key vs. wiring |
| Worker ignores mapped model | Wrong flag tier | Mapping vars only apply to the tier requested: `--model sonnet` reads `ANTHROPIC_DEFAULT_SONNET_MODEL` |

## Quick reference

`setup-worker.sh` below means `"${CLAUDE_PLUGIN_ROOT}/scripts/setup-worker.sh"`
— it is not on PATH.

| Action | Command |
|---|---|
| List provider presets | `setup-worker.sh presets` |
| Create worker (preset) | `setup-worker.sh create <name> --provider <id>` |
| Create worker (manual) | `setup-worker.sh create <name> --base-url <url> [--sonnet/--opus/--haiku <model>]` |
| Add key (stdin) | `printf '%s' "$KEY" \| setup-worker.sh set-key <name>` |
| Verify + activate | `setup-worker.sh finalize <name>` |
| List / remove | `setup-worker.sh list` / `setup-worker.sh remove <name>` |
| Dispatch task | `~/.claude-workers/<name>/run -p "<task>" --permission-mode acceptEdits` |
| Interactive session | `~/.claude-workers/<name>/run` |
