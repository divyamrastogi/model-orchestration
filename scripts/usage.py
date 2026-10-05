#!/usr/bin/env python3
"""Token-savings accounting for the model-orchestration plugin.

Tracks "fresh" tokens per assistant message — usage.input_tokens +
usage.cache_creation_input_tokens + usage.output_tokens — for the Claude Code
manager session (including its subagents) and for the headless workers it
dispatches, then reports how much work the workers took off Claude:

  - a one-line notice after each worker dispatch (PostToolUse hook)
  - an all-time line at session start
  - a full report via `usage.py report`

Cache-read tokens are excluded: they re-send text the provider already had in
context at a steep discount, so counting them would drown the signal.

Data lives in $WORKERS_ROOT/.usage/ledger.json. Everything here is
best-effort: any error ends in a silent exit 0 so hooks never misbehave.
"""

import argparse
import datetime
import fcntl
import glob
import json
import os
import sys

OFF_VALUES = ("off", "0", "false", "no", "disabled")
PLUGIN_TAG = "model-orchestration"


# --- environment -------------------------------------------------------------

def savings_disabled():
    """True when MODEL_ORCHESTRATION_SAVINGS is off/0/false/no/disabled (any case)."""
    value = os.environ.get("MODEL_ORCHESTRATION_SAVINGS", "on").strip().lower()
    return value in OFF_VALUES


def workers_root():
    return os.environ.get("CLAUDE_WORKERS_ROOT") or os.path.expanduser("~/.claude-workers")


def usage_dir(root=None):
    """$WORKERS_ROOT/.usage, created with mode 700. Never raises."""
    path = os.path.join(root if root is not None else workers_root(), ".usage")
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _num(value):
    """Coerce a (possibly corrupt) ledger value to int; non-numeric -> 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value)


# --- transcript parsing ------------------------------------------------------

def fresh_from_usage(usage):
    """input + cache-creation + output tokens; cache reads excluded."""
    total = 0
    for key in ("input_tokens", "cache_creation_input_tokens", "output_tokens"):
        value = usage.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            total += int(value)
    return total


def parse_transcript(path):
    """Parse a JSONL transcript -> (fresh_total, {model: fresh}).

    Only assistant lines with message.usage count. Streaming emits several
    lines per message with the same message.id: dedupe by id, last one wins.
    Unparseable lines and <synthetic> messages are skipped silently.
    """
    by_id = {}
    without_id = []
    try:
        handle = open(path, "r", encoding="utf-8", errors="replace")
    except OSError:
        return 0, {}
    with handle:
        for raw in handle:
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict) or event.get("type") != "assistant":
                continue
            message = event.get("message")
            if not isinstance(message, dict):
                continue
            usage = message.get("usage")
            if not isinstance(usage, dict):
                continue
            model = message.get("model")
            if not isinstance(model, str) or not model:
                model = "unknown"
            if model == "<synthetic>":
                continue
            fresh = fresh_from_usage(usage)
            message_id = message.get("id")
            if isinstance(message_id, str) and message_id:
                by_id[message_id] = (model, fresh)
            else:
                without_id.append((model, fresh))
    by_model = {}
    for model, fresh in list(by_id.values()) + without_id:
        by_model[model] = by_model.get(model, 0) + fresh
    return sum(by_model.values()), by_model


def first_timestamp(path):
    """The first timestamp string in a transcript, or None. Never raises."""
    try:
        handle = open(path, "r", encoding="utf-8", errors="replace")
    except OSError:
        return None
    with handle:
        for raw in handle:
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if isinstance(event, dict) and isinstance(event.get("timestamp"), str):
                return event["timestamp"]
    return None


def iso_to_epoch(timestamp):
    """Parse an ISO-8601 timestamp to epoch seconds (naive = UTC), or None."""
    if not isinstance(timestamp, str):
        return None
    text = timestamp.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    try:
        return parsed.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


# --- transcript paths --------------------------------------------------------

def main_transcript_path(transcript_path):
    """Normalize a (possibly subagent) transcript path to the main session one.

    Subagent transcripts live in <session>/subagents/*.jsonl; if the given
    path's parent dir is named "subagents", the main transcript is
    <grandparent>.jsonl.
    """
    path = os.path.abspath(transcript_path)
    parent = os.path.dirname(path)
    if os.path.basename(parent) == "subagents":
        return os.path.dirname(parent) + ".jsonl"
    return path


def subagent_transcripts(main_path):
    """All <main-without-.jsonl>/subagents/*.jsonl, sorted."""
    base = main_path[:-len(".jsonl")] if main_path.endswith(".jsonl") else main_path
    return sorted(glob.glob(os.path.join(base, "subagents", "*.jsonl")))


def claude_session_usage(transcript_path):
    """(fresh_total, {model: fresh}, started_iso) for manager + subagents."""
    main = main_transcript_path(transcript_path)
    total, by_model = parse_transcript(main)
    for sub_path in subagent_transcripts(main):
        sub_total, sub_by_model = parse_transcript(sub_path)
        total += sub_total
        for model, fresh in sub_by_model.items():
            by_model[model] = by_model.get(model, 0) + fresh
    return total, by_model, first_timestamp(main)


def session_start_epoch(transcript_path):
    return iso_to_epoch(first_timestamp(main_transcript_path(transcript_path)))


def newest_transcript_for_cwd(cwd):
    """Newest *.jsonl in ~/.claude/projects/<slug>/ (slug: '/' and '.' -> '-')."""
    slug = cwd.replace("/", "-").replace(".", "-")
    project_dir = os.path.join(os.path.expanduser("~/.claude/projects"), slug)
    try:
        candidates = [
            os.path.join(project_dir, name)
            for name in os.listdir(project_dir)
            if name.endswith(".jsonl") and os.path.isfile(os.path.join(project_dir, name))
        ]
    except OSError:
        return None
    if not candidates:
        return None
    return max(candidates, key=os.path.getmtime)


# --- worker discovery and ledger ---------------------------------------------

def discover_worker_files(root=None):
    """{abs transcript path: worker name} for <root>/<worker>/projects/*/*.jsonl,
    where a worker is a subdir containing settings.json."""
    root = root if root is not None else workers_root()
    found = {}
    try:
        for name in sorted(os.listdir(root)):
            worker_dir = os.path.join(root, name)
            if not os.path.isdir(worker_dir):
                continue
            if not os.path.isfile(os.path.join(worker_dir, "settings.json")):
                continue
            for path in glob.glob(os.path.join(worker_dir, "projects", "*", "*.jsonl")):
                found[os.path.abspath(path)] = name
    except OSError:
        pass
    return found


def fresh_ledger():
    return {"version": 1, "files": {}, "sessions": {}}


def load_ledger(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return fresh_ledger()
    if not isinstance(data, dict):
        return fresh_ledger()
    files = data.get("files")
    sessions = data.get("sessions")
    if not isinstance(files, dict) or not isinstance(sessions, dict):
        return fresh_ledger()
    return {"version": 1, "files": files, "sessions": sessions}


def save_ledger(path, ledger):
    """Atomic write (tmp + rename). Never raises."""
    tmp = "%s.tmp.%d" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(ledger, handle)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def ingest(ledger, current_session=None, session_start=None):
    """Re-parse worker transcripts whose size/mtime changed.

    A file not yet in the ledger is attributed to current_session if its
    mtime >= session_start (the manager session's start); otherwise session
    null (all-time totals only). Existing entries keep their session.
    """
    for path, worker in discover_worker_files().items():
        try:
            stat = os.stat(path)
        except OSError:
            continue
        entry = ledger["files"].get(path)
        if (isinstance(entry, dict)
                and _num(entry.get("size")) == stat.st_size
                and entry.get("mtime") == stat.st_mtime):
            continue
        fresh, _ = parse_transcript(path)
        if isinstance(entry, dict):
            session = entry.get("session")
        elif current_session is not None and (session_start is None or stat.st_mtime >= session_start):
            session = current_session
        else:
            session = None
        ledger["files"][path] = {
            "worker": worker,
            "session": session if isinstance(session, str) else None,
            "fresh": fresh,
            "size": stat.st_size,
            "mtime": stat.st_mtime,
        }


def snapshot_session(ledger, session_id, transcript_path):
    """Record this session's Claude fresh tokens (manager + subagents)."""
    total, by_model, started = claude_session_usage(transcript_path)
    entry = ledger["sessions"].get(session_id)
    if not isinstance(entry, dict):
        entry = {}
    entry["claude_fresh"] = total
    entry["claude_by_model"] = by_model
    if started:
        entry["started"] = started
    ledger["sessions"][session_id] = entry


def update_ledger_for_session(ledger_path, lock_path, session_id, transcript_path):
    """Lock, load, ingest (attributing new files to session_id), snapshot, save."""
    with open(lock_path, "w") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        ledger = load_ledger(ledger_path)
        ingest(ledger, current_session=session_id,
               session_start=session_start_epoch(transcript_path))
        snapshot_session(ledger, session_id, transcript_path)
        save_ledger(ledger_path, ledger)
        return ledger


# --- stats and lines ---------------------------------------------------------

def session_worker_totals(ledger, session_id):
    """{worker: fresh} over files attributed to this session."""
    totals = {}
    for entry in ledger["files"].values():
        if isinstance(entry, dict) and entry.get("session") == session_id:
            worker = entry.get("worker") if isinstance(entry.get("worker"), str) else "unknown"
            totals[worker] = totals.get(worker, 0) + _num(entry.get("fresh"))
    return totals


def alltime_stats(ledger):
    """All-time aggregates. The percentage covers attributed usage only:
    worker fresh over files with a session, over that plus the claude_fresh
    of exactly those sessions (pre-tracking files have no Claude-side data)."""
    per_worker = {}
    attributed_worker = 0
    sessions_with_files = set()
    dispatch_count = 0
    for entry in ledger["files"].values():
        if not isinstance(entry, dict):
            continue
        dispatch_count += 1
        fresh = _num(entry.get("fresh"))
        worker = entry.get("worker") if isinstance(entry.get("worker"), str) else "unknown"
        per_worker[worker] = per_worker.get(worker, 0) + fresh
        session = entry.get("session")
        if isinstance(session, str) and session:
            attributed_worker += fresh
            sessions_with_files.add(session)
    claude_total = 0
    for session_id in sessions_with_files:
        entry = ledger["sessions"].get(session_id)
        if isinstance(entry, dict):
            claude_total += _num(entry.get("claude_fresh"))
    return {
        "per_worker": per_worker,
        "attributed_worker": attributed_worker,
        "claude": claude_total,
        "session_count": len(sessions_with_files),
        "dispatch_count": dispatch_count,
    }


def pct(worker, claude):
    total = worker + claude
    if total <= 0:
        return 0
    return int(worker * 100.0 / total + 0.5)


def fmt_tokens(n):
    """<1000 as-is; 3.4k under 10k; 35k up to 1M; 1.2M above."""
    n = int(n)
    if n < 0:
        n = 0
    if n < 1000:
        return str(n)
    if n < 10000:
        return "%.1fk" % (n / 1000.0)
    if n < 1000000:
        return "%dk" % (n // 1000)
    if n < 10000000:
        return "%.1fM" % (n / 1000000.0)
    return "%dM" % (n // 1000000)


def _sorted_totals(totals):
    return sorted(totals.items(), key=lambda item: (-item[1], item[0]))


def session_line(ledger, session_id):
    """'model-orchestration: workers handled 22% of this session's tokens
    (glm 35k vs Claude 123k)' — or None when there is no worker usage."""
    per_worker = session_worker_totals(ledger, session_id)
    worker_total = sum(per_worker.values())
    if worker_total <= 0:
        return None
    entry = ledger["sessions"].get(session_id)
    claude = _num(entry.get("claude_fresh")) if isinstance(entry, dict) else 0
    parts = " + ".join(
        "%s %s" % (worker, fmt_tokens(fresh))
        for worker, fresh in _sorted_totals(per_worker) if fresh > 0
    )
    return "%s: workers handled %d%% of this session's tokens (%s vs Claude %s)" % (
        PLUGIN_TAG, pct(worker_total, claude), parts, fmt_tokens(claude))


def alltime_line(ledger):
    """'model-orchestration: workers have handled 1.2M tokens (31% of the
    total across 8 sessions)' — or None when nothing is recorded."""
    stats = alltime_stats(ledger)
    if stats["attributed_worker"] <= 0:
        return None
    sessions = stats["session_count"]
    return "%s: workers have handled %s tokens (%d%% of the total across %d session%s)" % (
        PLUGIN_TAG, fmt_tokens(stats["attributed_worker"]),
        pct(stats["attributed_worker"], stats["claude"]),
        sessions, "" if sessions == 1 else "s")


# --- dispatch detection ------------------------------------------------------

def is_worker_dispatch(tool_name, tool_input):
    """Does this PostToolUse payload represent a worker dispatch?"""
    if not isinstance(tool_input, dict):
        return False
    if tool_name == "Agent":
        return tool_input.get("subagent_type") == "%s:worker-dispatch" % PLUGIN_TAG
    if tool_name == "Bash":
        command = tool_input.get("command")
        if not isinstance(command, str) or "/run" not in command:
            return False
        root = workers_root().rstrip("/") or "/"
        prefixes = (
            root + "/",
            os.path.expanduser("~/.claude-workers").rstrip("/") + "/",
            "~/.claude-workers/",
            "$HOME/.claude-workers/",
        )
        return any(prefix in command for prefix in prefixes)
    return False


# --- commands ----------------------------------------------------------------

def cmd_hook_post_dispatch(_args):
    """PostToolUse hook: print a savings notice after a worker dispatch."""
    if savings_disabled():
        return 0
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(payload, dict):
        return 0
    session_id = payload.get("session_id")
    transcript_path = payload.get("transcript_path")
    if not is_worker_dispatch(payload.get("tool_name"), payload.get("tool_input")):
        return 0
    if not isinstance(session_id, str) or not session_id:
        return 0
    if not isinstance(transcript_path, str) or not transcript_path:
        return 0
    directory = usage_dir()
    ledger_path = os.path.join(directory, "ledger.json")
    try:
        with open(os.path.join(directory, "ledger.lock"), "w") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            ledger = load_ledger(ledger_path)
            ingest(ledger, current_session=session_id,
                   session_start=session_start_epoch(transcript_path))
            snapshot_session(ledger, session_id, transcript_path)
            entry = ledger["sessions"].setdefault(session_id, {})
            worker_total = sum(session_worker_totals(ledger, session_id).values())
            if worker_total > 0 and worker_total != _num(entry.get("last_shown")):
                entry["last_shown"] = worker_total
                save_ledger(ledger_path, ledger)
                line = session_line(ledger, session_id)
                if line:
                    print(json.dumps({"systemMessage": line}))
            else:
                save_ledger(ledger_path, ledger)
    except Exception:
        return 0
    return 0


def cmd_session_start_line(_args):
    """Print the all-time savings line, or nothing when nothing is recorded."""
    if savings_disabled():
        return 0
    try:
        ledger = load_ledger(os.path.join(usage_dir(), "ledger.json"))
        line = alltime_line(ledger)
        if line:
            print(line)
    except Exception:
        pass
    return 0


def cmd_report(args):
    """Human-readable report: this session + all-time."""
    transcript = args.transcript
    if transcript:
        transcript = main_transcript_path(transcript)
    else:
        transcript = newest_transcript_for_cwd(os.getcwd())
    session_id = None
    if transcript and os.path.isfile(transcript):
        base = os.path.basename(transcript)
        session_id = base[:-len(".jsonl")] if base.endswith(".jsonl") else base
    directory = usage_dir()
    ledger_path = os.path.join(directory, "ledger.json")
    ledger = None
    if session_id:
        try:
            ledger = update_ledger_for_session(
                ledger_path, os.path.join(directory, "ledger.lock"),
                session_id, transcript)
        except Exception:
            ledger = None
    if ledger is None:
        ledger = load_ledger(ledger_path)

    lines = ["%s: token savings" % PLUGIN_TAG, ""]
    if session_id:
        per_worker = session_worker_totals(ledger, session_id)
        entry = ledger["sessions"].get(session_id)
        entry = entry if isinstance(entry, dict) else {}
        by_model = entry.get("claude_by_model")
        by_model = by_model if isinstance(by_model, dict) else {}
        claude = _num(entry.get("claude_fresh"))
        worker_total = sum(per_worker.values())
        lines.append("This session (%s):" % session_id)
        if per_worker:
            for worker, fresh in _sorted_totals(per_worker):
                lines.append("  %s: %s fresh tokens" % (worker, fmt_tokens(fresh)))
        else:
            lines.append("  no worker usage attributed to this session yet")
        if by_model:
            for model, fresh in _sorted_totals({k: _num(v) for k, v in by_model.items()}):
                lines.append("  Claude %s: %s fresh tokens" % (model, fmt_tokens(fresh)))
        else:
            lines.append("  Claude: %s fresh tokens" % fmt_tokens(claude))
        lines.append("  workers handled %d%% of this session's fresh tokens (%s of %s)" % (
            pct(worker_total, claude), fmt_tokens(worker_total),
            fmt_tokens(worker_total + claude)))
        lines.append("")

    stats = alltime_stats(ledger)
    lines.append("All time:")
    if stats["per_worker"]:
        for worker, fresh in _sorted_totals(stats["per_worker"]):
            lines.append("  %s: %s fresh tokens" % (worker, fmt_tokens(fresh)))
    else:
        lines.append("  no worker usage recorded yet — dispatch a worker, then re-run")
    if stats["dispatch_count"]:
        lines.append("  dispatches (worker transcript files): %d" % stats["dispatch_count"])
        lines.append("  sessions with worker usage: %d" % stats["session_count"])
        lines.append("  workers handled %d%% of tracked fresh tokens (%s of %s)" % (
            pct(stats["attributed_worker"], stats["claude"]),
            fmt_tokens(stats["attributed_worker"]),
            fmt_tokens(stats["attributed_worker"] + stats["claude"])))
    print("\n".join(lines))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="usage.py",
        description="Token-savings reporting for the model-orchestration plugin.")
    subparsers = parser.add_subparsers(dest="command")

    hook = subparsers.add_parser(
        "hook-post-dispatch",
        help="PostToolUse hook: savings notice after a worker dispatch")
    hook.set_defaults(func=cmd_hook_post_dispatch)

    start = subparsers.add_parser(
        "session-start-line",
        help="all-time savings line for the SessionStart hook")
    start.set_defaults(func=cmd_session_start_line)

    report = subparsers.add_parser("report", help="human-readable savings report")
    report.add_argument("--transcript", metavar="PATH", default=None,
                        help="manager session transcript (default: newest for cwd)")
    report.set_defaults(func=cmd_report)

    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        return 0
    try:
        return args.func(args) or 0
    except Exception:
        return 0


if __name__ == "__main__":
    sys.exit(main())
