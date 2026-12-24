import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "setup-worker.sh")


def serve(models):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, obj):
            body = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.reply({"data": [{"id": i, "created": t} for i, t in models]})

        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length", 0)))
            self.reply({})

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class TierSelectionTest(unittest.TestCase):
    def refresh(self, models):
        server = serve(models)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as root:
            worker = os.path.join(root, "w")
            os.mkdir(worker)
            settings = os.path.join(worker, "settings.json")
            with open(settings, "w") as f:
                json.dump({"env": {
                    "ANTHROPIC_AUTH_TOKEN": "dummy",
                    "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                }}, f)
            subprocess.run(["bash", SCRIPT, "refresh-models", "w"], check=True,
                           capture_output=True,
                           env={**os.environ, "CLAUDE_WORKERS_ROOT": root})
            with open(settings) as f:
                env = json.load(f)["env"]
            with open(os.path.join(worker, "models.json")) as f:
                usable = json.load(f)["usable"]
        tiers = [env[f"ANTHROPIC_DEFAULT_{t}_MODEL"] for t in ("SONNET", "OPUS", "HAIKU")]
        return tiers, usable

    def test_specialty_variant_never_takes_a_tier(self):
        tiers, usable = self.refresh([
            ("glm-5.3", 100), ("glm-5.3-flash", 100), ("glm-5.3-flashx", 100),
            ("glm-5.3-flashx-legal", 200), ("glm-5.4", 300),
        ])
        self.assertEqual(tiers, ["glm-5.4", "glm-5.4", "glm-5.3-flashx"])
        self.assertIn("glm-5.3-flashx-legal", usable)

    def test_minimax_is_not_a_fast_model(self):
        tiers, _ = self.refresh([
            ("MiniMax-M3.1-Flash", 100), ("MiniMax-M4", 200),
            ("MiniMax-M4-Highspeed", 300),
        ])
        self.assertEqual(tiers, ["MiniMax-M4", "MiniMax-M4", "MiniMax-M3.1-Flash"])


if __name__ == "__main__":
    unittest.main()
