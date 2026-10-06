# Security Policy

## Reporting a vulnerability

Open a private security advisory via
[GitHub Security Advisories](https://github.com/divyamrastogi/model-orchestration/security/advisories/new),
or email the maintainer directly (see the GitHub profile). Please do **not**
open a public issue for anything you believe is exploitable.

You can expect an initial response within 7 days.

## Scope

This plugin configures and dispatches headless Claude Code "worker"
identifiers (`~/.claude-workers/<name>/`) backed by third-party
Anthropic-compatible APIs.

In scope:
- The worker setup script (`scripts/setup-worker.sh`) and command/skill/hook
  content shipped in this repository.
- Anything that could cause API keys to leak (logs, argv, world-readable
  files, environment inheritance).

Out of scope:
- Vulnerabilities in Claude Code itself, third-party model providers, or
  their APIs — report those upstream.
- Issues requiring a malicious local attacker who already has your user
  account.

## Security posture

- API keys are written only to `<worker-dir>/settings.json` with `0600`
  permissions and are never passed on a command line or typed into chat.
- Workers run as isolated Claude Code identities: your main login, settings,
  and history are never shared with worker processes.
- The session-start hook reads only local worker directories and never sends
  data anywhere.

## Supported versions

Only the latest tagged release receives security fixes.
