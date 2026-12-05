"""server.py: the app. `sh run` starts it on $PORT; the tests start it on a spare port.

A route is a function from the request to (status, content type, body). Add one to ROUTES.
"""
import http.server
import json
import mimetypes
import os
import urllib.parse

from . import pages

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC = os.path.join(ROOT, "static")
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(ROOT, "data")     # survives deploys; see the README
HTML = "text/html; charset=utf-8"


def home(req):
    return 200, HTML, pages.home()


def healthz(req):
    return 200, "text/plain; charset=utf-8", "ok\n"


def api_hello(req):
    return 200, "application/json", json.dumps({"hello": req["query"].get("name", ["world"])[0]})


ROUTES = {("GET", "/"): home, ("GET", "/healthz"): healthz, ("GET", "/api/hello"): api_hello}


def static(path):
    full = os.path.realpath(os.path.join(STATIC, path))
    if not full.startswith(os.path.realpath(STATIC) + os.sep) or not os.path.isfile(full):
        return None
    with open(full, "rb") as f:
        return 200, mimetypes.guess_type(full)[0] or "application/octet-stream", f.read()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def answer(self):
        url = urllib.parse.urlparse(self.path)
        n = int(self.headers.get("content-length") or 0)
        req = {"path": url.path, "query": urllib.parse.parse_qs(url.query), "headers": self.headers,
               "body": self.rfile.read(n) if n else b""}
        fn = ROUTES.get((self.command if self.command != "HEAD" else "GET", url.path))
        got = None
        if fn:
            got = fn(req)
        elif self.command in ("GET", "HEAD") and url.path.startswith("/static/"):
            got = static(url.path[len("/static/"):])
        status, ctype, body = got or (404, HTML, pages.not_found(url.path))
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(status)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = answer


def serve(port):
    os.makedirs(DATA_DIR, exist_ok=True)
    return http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    serve(int(os.environ.get("PORT") or 8080)).serve_forever()
