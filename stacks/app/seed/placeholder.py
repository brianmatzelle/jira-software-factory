"""What an app's VM serves before its first deploy."""
import http.server
import os


class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        ok = self.path == "/healthz"
        body = b"ok\n" if ok else b"This app has not been deployed yet.\n"
        self.send_response(200 if ok else 503)
        self.send_header("content-type", "text/plain; charset=utf-8")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


http.server.ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("PORT") or 8080)), H).serve_forever()
