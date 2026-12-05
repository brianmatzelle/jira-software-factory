"""The app, started on a spare port and asked things over HTTP, as the factory will."""
import json
import threading
import unittest
import urllib.error
import urllib.request

from app import server


class App(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = server.serve(0)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def get(self, path):
        try:
            with urllib.request.urlopen(self.base + path, timeout=5) as r:
                return r.status, r.headers.get("content-type"), r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("content-type"), e.read().decode()

    def test_healthz(self):
        self.assertEqual(self.get("/healthz")[::2], (200, "ok\n"))

    def test_home_is_a_page(self):
        status, ctype, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertTrue(ctype.startswith("text/html"))
        self.assertIn("<h1>", body)

    def test_api(self):
        self.assertEqual(json.loads(self.get("/api/hello?name=factory")[2]), {"hello": "factory"})

    def test_static_and_missing(self):
        self.assertEqual(self.get("/static/style.css")[0], 200)
        self.assertEqual(self.get("/static/../run")[0], 404)
        self.assertEqual(self.get("/nope")[0], 404)


if __name__ == "__main__":
    unittest.main()
