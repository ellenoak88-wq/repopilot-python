"""Test cancellation during a pending SDK model request without calling a model provider."""

import json
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from deepseek_harness import DeepSeekHarness
from sdk_turn import profile
from tools import mcp_server


def probe():
    """Stop an in-flight disposable runtime and verify that its waiting turn returns no late answer."""
    arrived, release = Event(), Event()

    class Slow(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            arrived.set()
            release.wait(15)

        def log_message(self, *args):
            pass

    with (
        tempfile.TemporaryDirectory() as tmp,
        ThreadingHTTPServer(("127.0.0.1", 0), Slow) as server,
    ):
        root = Path(tmp)
        corpus = root / "corpus.json"
        corpus.write_text('{"README.md":"example"}')
        endpoint = mcp_server(corpus, root / "reads.jsonl", "offline")
        for service in (server, endpoint):
            Thread(target=service.serve_forever, daemon=True).start()
        runtime = DeepSeekHarness(
            profile="sdk-minimal",
            patches=(profile(root, endpoint.server_port, "offline"),),
            cwd=tmp,
            dsh_home=str(root / "home"),
            model="deepseek-flash",
            api_key="offline",
            base_url=f"http://127.0.0.1:{server.server_port}",
        )
        outcome = []

        def question():
            try:
                result = runtime.run("test")
                outcome.append(result.finish_reason)
            except Exception as exc:
                outcome.append(type(exc).__name__)

        thread = Thread(target=question, daemon=True)
        try:
            runtime.start()
            thread.start()
            assert arrived.wait(15), "request did not reach the mock provider"
            runtime.close()
            release.set()
            thread.join(8)
            assert (
                outcome and outcome != ["completed"] and not thread.is_alive()
            ), outcome
            print(
                json.dumps(
                    dict(pendingRequest=True, waiterExited=True, outcome=outcome)
                )
            )
        finally:
            release.set()
            runtime.close()
            for service in (server, endpoint):
                service.shutdown()
            endpoint.server_close()


if __name__ == "__main__":
    probe()
