"""A local stand-in for POST /v1/search. Offline: it binds 127.0.0.1 only.

`stub.script[query]` is a list of replies taken in order; the last one repeats.
A reply is `(status, body)` or `(status, body, headers)`; a str body is sent
verbatim (an edge error page). `DROP` closes the connection with no reply.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DROP = "drop"


def ok(items, charged=1, request_id="req_stubok"):
    return (200, {"request_id": request_id,
                  "credits": {"charged": charged, "balance": 900},
                  "data": {"items": items}})


def organic(rank, url):
    return {"type": "organic", "rank": rank, "url": url}


def error(status, code, message="nope", headers=None, **extra):
    body = {"error": {"type": "t", "code": code, "message": message},
            "request_id": "req_stuberr", **extra}
    return (status, body, headers or {})


class Stub:
    def __init__(self):
        self.script = {}
        self.calls = []  # (path, headers, body)
        stub = self
        lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with lock:
                    stub.calls.append((self.path, dict(self.headers), body))
                    replies = stub.script.get(body["query"]) or [ok([])]
                    reply = replies.pop(0) if len(replies) > 1 else replies[0]
                if reply == DROP:
                    self.close_connection = True
                    return
                status, payload, *rest = reply
                raw = payload if isinstance(payload, str) else json.dumps(payload)
                raw = raw.encode()
                self.send_response(status)
                for name, value in (rest[0] if rest else {}).items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def keys(self):
        return [headers.get("Idempotency-Key") for _, headers, _ in self.calls]
