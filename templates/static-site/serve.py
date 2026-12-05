"""serve.py: public/ over HTTP on $PORT, and /healthz. The factory starts this with `sh run`."""
import functools
import http.server
import os

PUBLIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "public")


class Handler(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            self.send_response(200)
            self.send_header("content-type", "text/plain; charset=utf-8")
            self.send_header("content-length", "3")
            self.end_headers()
            self.wfile.write(b"ok\n")
            return
        super().do_GET()

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    http.server.ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("PORT") or 8080)),
                                    functools.partial(Handler, directory=PUBLIC)).serve_forever()
