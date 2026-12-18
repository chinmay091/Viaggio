"""
Test helper: a real local HTTP server with scripted replies (see ScriptedServer).
Used by the ingestion tests for timeouts, rate limits and partial responses.
"""
import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@dataclass
class Reply:
    """One scripted HTTP response. ``body`` may be a dict/list (sent as JSON) or a str."""

    status: int = 200
    body: object = None
    headers: dict = field(default_factory=dict)
    delay_s: float = 0.0


class ScriptedServer:
    """
    Real HTTP server on 127.0.0.1 that answers requests with scripted replies,
    so retry, timeout and rate-limit handling run through the real
    requests/urllib3 stack. ``replies`` is consumed in order; a callable reply
    receives the request (method, path, query, body) and returns a Reply. Once
    the script runs out, the last reply repeats.
    """

    def __init__(self):
        self.replies: list = []
        self.requests: list[dict] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self):
                length = int(self.headers.get("Content-Length") or 0)
                request = {
                    "method": self.command,
                    "path": self.path,
                    "body": self.rfile.read(length).decode() if length else "",
                }
                server.requests.append(request)
                reply = server.replies[min(len(server.requests), len(server.replies)) - 1]
                if callable(reply):
                    reply = reply(request)
                if reply.delay_s:
                    time.sleep(reply.delay_s)
                body = reply.body if isinstance(reply.body, str) else json.dumps(reply.body)
                payload = body.encode()
                try:
                    self.send_response(reply.status)
                    for key, value in reply.headers.items():
                        self.send_header(key, value)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):  # client timed out first
                    pass

            do_GET = do_POST = _answer

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def script(self, *replies):
        self.replies = list(replies)
        self.requests = []

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
