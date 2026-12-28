"""The search page for researchers. Run it, then open the address it prints.

    python app.py

It only runs on this computer, uses the same functions as query.py, and keeps no record of what was typed.
"""
import argparse
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl

import find
import query

# On Windows this setting would let a second copy start on the same port, and the browser could reach either one.
ThreadingHTTPServer.allow_reuse_address = os.name != "nt"
PAGE = Path(__file__).with_name("page.html")
LANGUAGES = Path(__file__).with_name("languages.json")
LONGEST_ADDRESS = 4000  # a very long word would keep the computer busy for seconds


def from_web(pairs):
    """Turn ?diagnosis=diabetes&min_age=18 into filters for count_patients."""
    filters = {}
    for key, value in pairs:
        if key in ("diagnosis", "drug", "lab"):
            filters.setdefault(key, []).append(value)
        elif key in ("min_age", "max_age"):
            if not (value.isdecimal() and len(value) <= 3):
                raise query.BadQuestion("Ages must be whole numbers")
            filters[key] = int(value)
        elif key in ("age_at", "sex"):
            filters[key] = value
        elif key == "lab_after_drug" and value in ("yes", "no"):
            filters[key] = value == "yes"
        else:
            raise query.BadQuestion(f"Unknown filter: {key}")
    return filters


def make_server(db, port, model=None):
    options = {kind: query.codes(db, kind) for kind in ("diagnosis", "drug", "lab")}

    def reply(path, pairs):
        if path == "/languages":
            return json.loads(LANGUAGES.read_text(encoding="utf-8"))
        if path == "/count":
            return query.count_patients(db.cursor(), **from_web(pairs))
        asked = dict(pairs)
        if path == "/suggest" and asked.get("kind") in options:
            return find.suggest(options[asked["kind"]], asked["kind"], asked.get("text", ""), model)
        raise query.BadQuestion("There is nothing at this address")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path, _, asked = self.path.partition("?")
            status, kind = 200, "application/json"
            # Another website must not be able to use this page through the visitor's browser.
            if self.headers.get("Host", "").rsplit(":", 1)[0] not in ("127.0.0.1", "localhost"):
                status, body = 403, b"{}"
            elif path == "/":
                kind, body = "text/html; charset=utf-8", PAGE.read_bytes()
            else:
                try:
                    if len(asked) > LONGEST_ADDRESS:
                        raise query.BadQuestion("The question is too long")
                    body = json.dumps(reply(path, parse_qsl(asked, keep_blank_values=True))).encode()
                except query.BadQuestion as problem:
                    status, body = 400, json.dumps({"error": str(problem)}).encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            # The page may only talk to this program, never to the internet.
            self.send_header("Content-Security-Policy", "default-src 'none'; connect-src 'self'; "
                             "img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass  # searches are not written down anywhere

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main():
    parser = argparse.ArgumentParser(description="Open the search page on this computer.")
    parser.add_argument("--db", default=query.DATABASE)
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    db, model = query.open_clean(args.db), find.load_model()
    if not model:
        print("Word matching only. For better matches: pip install -r requirements-ai.txt")
    try:
        server = make_server(db, args.port, model)
    except OSError:
        sys.exit(f"Port {args.port} is in use. Try: python app.py --port {args.port + 1}")
    print(f"Open http://127.0.0.1:{args.port} in your browser. Press Ctrl+C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
