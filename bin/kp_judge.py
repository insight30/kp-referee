"""Serve only the Kp referee's judge-facing evidence."""

import argparse
import re
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PAGE = Path(__file__).resolve().parents[1] / "kp-judge.html"
EXPORTS = {"/api/ledger", "/api/verify", "/api/leaderboard"}
RECEIPT = re.compile(r"/api/receipts/[a-f0-9]{64}")


class JudgeHandler(BaseHTTPRequestHandler):
    timeout = 10

    def __init__(self, *args, upstream=("127.0.0.1", 8080), **kwargs):
        self.upstream = upstream
        super().__init__(*args, **kwargs)

    def send(self, status, body, content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Robots-Tag", "noindex")
        self.send_header("Content-Security-Policy", "default-src 'none'; connect-src 'self'; "
                         "style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                         "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        if status == 405:
            self.send_header("Allow", "GET, HEAD")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        path = self.path
        if path == "/":
            self.send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            return
        if path not in EXPORTS and not RECEIPT.fullmatch(path):
            self.send(404, b'{"error":"Not on the judge view"}')
            return

        try:
            with closing(HTTPConnection(*self.upstream, timeout=5)) as conn:
                conn.request("GET", path)
                with conn.getresponse() as response:
                    status, body = response.status, response.read() if response.status == 200 else b""
        except (OSError, HTTPException):
            status = 503
        if status == 200:
            self.send(status, body)
        elif status == 404:
            self.send(404, b'{"error":"Receipt not found"}')
        else:
            self.send(503, b'{"error":"Referee evidence is temporarily unavailable"}')

    do_HEAD = do_GET

    def do_POST(self):
        self.send(405, b'{"error":"The judge view is read-only"}')

    do_PUT = do_PATCH = do_DELETE = do_POST


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8081, type=int)
    args = parser.parse_args()
    with ThreadingHTTPServer((args.host, args.port), JudgeHandler) as server:
        print(f"Kp judge view listening on {args.host}:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
