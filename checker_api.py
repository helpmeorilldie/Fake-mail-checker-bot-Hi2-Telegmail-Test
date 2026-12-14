"""
checker_api.py - tiny HTTP front for engine.py.

Run it on any machine where OUTBOUND PORT 25 IS OPEN (a normal VPS; Render blocks port 25).
The Telegram bot on Render then sets CHECKER_URL=http://<this-host>:<port> and the same
CHECKER_KEY, and every check goes through here.

    export CHECKER_KEY=<long random string>
    python checker_api.py                # listens on 0.0.0.0:8080  (PORT / CHECKER_WORKERS to change)

Endpoints
    GET  /health                       -> {"ok": true}
    POST /check  {"email": "a@hi2.in"} -> {"result": "taken|not_taken|unknown"}
    POST /check  {"emails": [...]}     -> {"results": {"a@hi2.in": "...", ...}}   (max 100)
Auth: header  X-API-Key: <CHECKER_KEY>.  Put it behind HTTPS (Caddy / Cloudflare Tunnel) if it is public.
"""
import hmac
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ.pop("CHECKER_URL", None)          # this process must always probe locally
import engine                                # noqa: E402

KEY = os.getenv("CHECKER_KEY", "").strip()
if len(KEY) < 16:
    sys.exit("Set CHECKER_KEY to a random string of at least 16 characters.")

WORKERS = int(os.getenv("CHECKER_WORKERS", "6"))
# Fixed worker threads (not one thread per request) so each keeps its SMTP session alive.
POOL = ThreadPoolExecutor(WORKERS)


class H(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/") == "/health":
            return self._send(200, {"ok": True, "stats": engine.STATS})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path.rstrip("/") != "/check":
            return self._send(404, {"error": "not found"})
        if not hmac.compare_digest(self.headers.get("X-API-Key", ""), KEY):
            return self._send(401, {"error": "bad key"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n <= 0 or n > 65536:
                return self._send(400, {"error": "bad length"})
            data = json.loads(self.rfile.read(n).decode())
        except Exception:
            return self._send(400, {"error": "bad json"})
        if isinstance(data.get("email"), str):
            return self._send(200, {"result": POOL.submit(engine.check_hi2_email, data["email"]).result()})
        emails = data.get("emails")
        if isinstance(emails, list) and 0 < len(emails) <= 100:
            emails = [str(e) for e in emails]
            futs = {e: POOL.submit(engine.check_hi2_email, e) for e in emails}
            return self._send(200, {"results": {e: f.result() for e, f in futs.items()}})
        self._send(400, {"error": "send 'email' or 'emails'"})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8080"))
    print(f"checker_api listening on :{port} ({WORKERS} workers)")
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()