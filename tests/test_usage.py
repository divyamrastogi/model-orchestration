"""Tests for the model-orchestration token-savings accounting (scripts/usage.py).

Every test runs usage.py as a subprocess with CLAUDE_WORKERS_ROOT and HOME
pointing at throwaway temp dirs, so the real ~/.claude-workers is never
touched.
"""

import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
USAGE = os.path.join(REPO, "scripts", "usage.py")

SESSION_START_ISO = "2026-10-05T10:00:00Z"
SESSION_START_EPOCH = datetime.datetime(
    2026, 10, 5, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp()


def assistant_line(message_id, model, input_tokens=0, output_tokens=0,
                   cache_read=0, cache_create=0, timestamp=SESSION_START_ISO):
    return {
        "type": "assistant",
        "timestamp": timestamp,
        "message": {
            "id": message_id,
            "model": model,
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_create,
            },
        },
    }


def timestamp_line(iso=SESSION_START_ISO):
    return {"type": "user", "timestamp": iso, "message": {"role": "user"}}


class UsageTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mo-usage-test-")
        self.home = os.path.join(self.tmp, "home")
        self.root = os.path.join(self.tmp, "workers")
        os.makedirs(self.home)
        self.projects = os.path.join(self.home, ".claude", "projects", "-proj")
        os.makedirs(self.projects)
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": self.home,
            "CLAUDE_WORKERS_ROOT": self.root,
            "TMPDIR": tempfile.gettempdir(),
        }

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers --------------------------------------------------------------

    def run_usage(self, *args, stdin=None, extra_env=None):
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, USAGE] + list(args),
            input=stdin, capture_output=True, text=True, env=env)

    def hook_payload(self, tool_name="Bash", tool_input=None, session="t1"):
        return {
            "session_id": session,
            "transcript_path": self.manager_transcript(session),
            "cwd": self.tmp,
            "tool_name": tool_name,
            "tool_input": tool_input if tool_input is not None else {},
        }

    def dispatch_payload(self, session="t1", command=None):
        command = command or (self.root + "/glm/run -p 'do the task'")
        return self.hook_payload(
            tool_name="Bash", tool_input={"command": command}, session=session)

    def manager_transcript(self, session="t1"):
        return os.path.join(self.projects, session + ".jsonl")

    def write_manager(self, lines, session="t1"):
        path = self.manager_transcript(session)
        with open(path, "w") as handle:
            for line in lines:
                handle.write(json.dumps(line) + "\n")
        return path

    def make_worker(self, name):
        worker_dir = os.path.join(self.root, name)
        os.makedirs(worker_dir)
        with open(os.path.join(worker_dir, "settings.json"), "w") as handle:
            json.dump({"env": {}}, handle)

    def write_worker_file(self, worker, filename, lines, mtime=None):
        directory = os.path.join(self.root, worker, "projects", "-proj")
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, filename)
        with open(path, "w") as handle:
            for line in lines:
                handle.write(json.dumps(line) + "\n")
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def read_ledger(self):
        with open(os.path.join(self.root, ".usage", "ledger.json")) as handle:
            return json.load(handle)

    def standard_manager(self):
        """Manager session: timestamp + one 150-fresh-token Claude message."""
        return self.write_manager([
            timestamp_line(),
            assistant_line("m1", "claude-opus-4-8", input_tokens=100, output_tokens=50),
        ])


class DispatchDetectionTests(UsageTestBase):
    def test_non_dispatch_bash_prints_nothing(self):
        self.standard_manager()
        self.make_worker("glm")
        for command in ("ls -la /tmp", "git status", self.root + "/glm/status"):
            result = self.run_usage("hook-post-dispatch", stdin=json.dumps(
                self.dispatch_payload(command=command)))
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")

    def test_agent_worker_dispatch_is_detected(self):
        self.standard_manager()
        self.make_worker("glm")
        self.write_worker_file("glm", "a.jsonl", [
            assistant_line("w1", "glm-5.3", input_tokens=100, output_tokens=50)])
        payload = self.hook_payload(
            tool_name="Agent",
            tool_input={"subagent_type": "model-orchestration:worker-dispatch"})
        result = self.run_usage("hook-post-dispatch", stdin=json.dumps(payload))
        self.assertEqual(result.returncode, 0)
        message = json.loads(result.stdout)["systemMessage"]
        self.assertIn("workers handled", message)

    def test_literal_tilde_command_form_is_detected(self):
        self.standard_manager()
        self.make_worker("glm")
        self.write_worker_file("glm", "a.jsonl", [
            assistant_line("w1", "glm-5.3", input_tokens=100, output_tokens=50)])
        payload = self.dispatch_payload(command="~/.claude-workers/glm/run -p hi")
        result = self.run_usage("hook-post-dispatch", stdin=json.dumps(payload))
        self.assertIn("workers handled", json.loads(result.stdout)["systemMessage"])


class ParsingTests(UsageTestBase):
    def test_dedupe_by_message_id_last_wins(self):
        self.standard_manager()
        self.make_worker("glm")
        self.write_worker_file("glm", "a.jsonl", [
            # streaming lines for one message id: fresh must come from the LAST
            assistant_line("w1", "glm-5.3", input_tokens=100, output_tokens=50),
            assistant_line("w1", "glm-5.3", input_tokens=100, output_tokens=200),
            assistant_line("w2", "glm-5.3", input_tokens=10, output_tokens=5),
            # <synthetic> messages never count
            assistant_line("w3", "<synthetic>", input_tokens=999, output_tokens=999),
            "this line is not valid json",
        ])
        result = self.run_usage("hook-post-dispatch",
                                stdin=json.dumps(self.dispatch_payload()))
        self.assertEqual(result.returncode, 0)
        entry = self.read_ledger()["files"][
            os.path.join(self.root, "glm", "projects", "-proj", "a.jsonl")]
        # 300 (w1, last line wins) + 15 (w2); w3 synthetic and the broken
        # line are skipped
        self.assertEqual(entry["fresh"], 315)

    def test_cache_reads_excluded(self):
        self.standard_manager()
        self.make_worker("glm")
        self.write_worker_file("glm", "a.jsonl", [
            assistant_line("w1", "glm-5.3", input_tokens=100, output_tokens=30,
                           cache_create=20, cache_read=5000)])
        self.run_usage("hook-post-dispatch", stdin=json.dumps(self.dispatch_payload()))
        entry = self.read_ledger()["files"][
            os.path.join(self.root, "glm", "projects", "-proj", "a.jsonl")]
        self.assertEqual(entry["fresh"], 150)  # 100 + 20 + 30, not 5150

    def test_subagent_transcripts_included_in_claude_side(self):
        main_path = self.standard_manager()
        # subagents live at <main without .jsonl>/subagents/*.jsonl
        sub_dir = os.path.join(main_path[:-len(".jsonl")], "subagents")
        os.makedirs(sub_dir)
        with open(os.path.join(sub_dir, "sub1.jsonl"), "w") as handle:
            handle.write(json.dumps(assistant_line(
                "s1", "claude-haiku-4-5", input_tokens=50)) + "\n")
        self.make_worker("glm")
        self.write_worker_file("glm", "a.jsonl", [
            assistant_line("w1", "glm-5.3", input_tokens=100, output_tokens=50)])
        self.run_usage("hook-post-dispatch", stdin=json.dumps(self.dispatch_payload()))
        session = self.read_ledger()["sessions"]["t1"]
        # standard_manager is 150 fresh (100 input + 50 output), so 150 + 50
        self.assertEqual(session["claude_fresh"], 200)  # 150 manager + 50 subagent
        self.assertEqual(session["claude_by_model"], {
            "claude-opus-4-8": 150, "claude-haiku-4-5": 50})


class LedgerTests(UsageTestBase):
    def test_session_attribution_by_mtime(self):
        self.standard_manager()
        self.make_worker("glm")
        self.make_worker("kimi")
        self.write_worker_file("glm", "old.jsonl", [
            assistant_line("w1", "glm-5.3", input_tokens=1000)],
            mtime=SESSION_START_EPOCH - 3600)
        self.write_worker_file("glm", "new.jsonl", [
            assistant_line("w2", "glm-5.3", input_tokens=1000)],
            mtime=SESSION_START_EPOCH + 60)
        self.write_worker_file("kimi", "new.jsonl", [
            assistant_line("k1", "kimi-k2", input_tokens=500)],
            mtime=SESSION_START_EPOCH + 120)

        result = self.run_usage("hook-post-dispatch",
                                stdin=json.dumps(self.dispatch_payload()))
        files = self.read_ledger()["files"]
        self.assertIsNone(files[os.path.join(
            self.root, "glm", "projects", "-proj", "old.jsonl")]["session"])
        self.assertEqual(files[os.path.join(
            self.root, "glm", "projects", "-proj", "new.jsonl")]["session"], "t1")
        self.assertEqual(files[os.path.join(
            self.root, "kimi", "projects", "-proj", "new.jsonl")]["session"], "t1")

        # per-dispatch line: glm 1000 (fmt "1.0k") + kimi 500 vs Claude 150 -> 91%
        self.assertEqual(
            json.loads(result.stdout)["systemMessage"],
            "model-orchestration: workers handled 91% of this session's tokens "
            "(glm 1.0k + kimi 500 vs Claude 150)")

    def test_no_duplicate_notice_when_nothing_changed(self):
        self.standard_manager()
        self.make_worker("glm")
        self.write_worker_file("glm", "a.jsonl", [
            assistant_line("w1", "glm-5.3", input_tokens=100, output_tokens=50)])
        payload = json.dumps(self.dispatch_payload())
        first = self.run_usage("hook-post-dispatch", stdin=payload)
        self.assertIn("workers handled", json.loads(first.stdout)["systemMessage"])
        second = self.run_usage("hook-post-dispatch", stdin=payload)
        self.assertEqual(second.returncode, 0)
        self.assertEqual(second.stdout, "")

    def test_corrupt_ledger_starts_fresh(self):
        self.standard_manager()
        self.make_worker("glm")
        self.write_worker_file("glm", "a.jsonl", [
            assistant_line("w1", "glm-5.3", input_tokens=100, output_tokens=50)])
        usage_dir = os.path.join(self.root, ".usage")
        os.makedirs(usage_dir)
        with open(os.path.join(usage_dir, "ledger.json"), "w") as handle:
            handle.write("this is not json{{{")
        result = self.run_usage("hook-post-dispatch",
                                stdin=json.dumps(self.dispatch_payload()))
        self.assertEqual(result.returncode, 0)
        # ledger was rebuilt and is valid JSON again
        ledger = self.read_ledger()
        self.assertEqual(len(ledger["files"]), 1)
        # and a notice was printed
        self.assertIn("workers handled", json.loads(result.stdout)["systemMessage"])

    def test_savings_opt_out_prints_nothing(self):
        self.standard_manager()
        self.make_worker("glm")
        self.write_worker_file("glm", "a.jsonl", [
            assistant_line("w1", "glm-5.3", input_tokens=100, output_tokens=50)])
        for value in ("off", "OFF", "disabled", "0"):
            result = self.run_usage("hook-post-dispatch",
                                    stdin=json.dumps(self.dispatch_payload()),
                                    extra_env={"MODEL_ORCHESTRATION_SAVINGS": value})
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "", value)


class LineAndReportTests(UsageTestBase):
    def test_session_start_line(self):
        self.standard_manager()
        self.make_worker("glm")
        self.write_worker_file("glm", "a.jsonl", [
            assistant_line("w1", "glm-5.3", input_tokens=1000, output_tokens=500)],
            mtime=SESSION_START_EPOCH + 60)
        self.run_usage("hook-post-dispatch", stdin=json.dumps(self.dispatch_payload()))
        result = self.run_usage("session-start-line")
        self.assertEqual(
            result.stdout.strip(),
            "model-orchestration: workers have handled 1.5k tokens "
            "(91% of the total across 1 session)")

    def test_session_start_line_nothing_without_usage(self):
        result = self.run_usage("session-start-line")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")

    def test_report(self):
        self.standard_manager()
        self.make_worker("glm")
        self.write_worker_file("glm", "a.jsonl", [
            assistant_line("w1", "glm-5.3", input_tokens=1000, output_tokens=500)],
            mtime=SESSION_START_EPOCH + 60)
        result = self.run_usage("report", "--transcript", self.manager_transcript())
        self.assertEqual(result.returncode, 0)
        self.assertIn("This session (t1)", result.stdout)
        self.assertIn("glm: 1.5k fresh tokens", result.stdout)
        self.assertIn("Claude claude-opus-4-8: 150 fresh tokens", result.stdout)
        self.assertIn("All time", result.stdout)
        self.assertIn("dispatches (worker transcript files): 1", result.stdout)
        self.assertIn("sessions with worker usage: 1", result.stdout)


class NumberFormattingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, os.path.join(REPO, "scripts"))
        import usage
        cls.usage = usage

    def test_formatting(self):
        fmt = self.usage.fmt_tokens
        self.assertEqual(fmt(0), "0")
        self.assertEqual(fmt(999), "999")
        self.assertEqual(fmt(1000), "1.0k")
        self.assertEqual(fmt(3400), "3.4k")
        self.assertEqual(fmt(9999), "10.0k")
        self.assertEqual(fmt(35000), "35k")
        self.assertEqual(fmt(123456), "123k")
        self.assertEqual(fmt(999999), "999k")
        self.assertEqual(fmt(1200000), "1.2M")
        self.assertEqual(fmt(12345678), "12M")


if __name__ == "__main__":
    unittest.main()
