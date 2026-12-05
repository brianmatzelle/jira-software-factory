"""check.py: what `sh test` runs. Every page parses, and every local thing a page names exists."""
import html.parser
import os
import sys
import urllib.parse

PUBLIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "public")
problems = []


class Links(html.parser.HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.page = page

    def handle_starttag(self, tag, attrs):
        for k, v in attrs:
            if k not in ("href", "src") or not v or v.startswith(("#", "mailto:", "data:")):
                continue
            u = urllib.parse.urlparse(v)
            if u.scheme or u.netloc:
                if tag in ("script", "link", "img"):
                    problems.append(f"{self.page}: {tag} loads {v} from the network; put the file in public/")
                continue
            base = PUBLIC if u.path.startswith("/") else os.path.dirname(os.path.join(PUBLIC, self.page))
            target = os.path.normpath(os.path.join(base, u.path.lstrip("/")))
            if os.path.isdir(target):
                target = os.path.join(target, "index.html")
            if not os.path.isfile(target):
                problems.append(f"{self.page}: {v} is not a file in public/")


pages = [os.path.relpath(os.path.join(r, f), PUBLIC) for r, _, fs in os.walk(PUBLIC) for f in fs if f.endswith(".html")]
if "index.html" not in pages:
    problems.append("public/index.html is missing")
for p in pages:
    with open(os.path.join(PUBLIC, p), encoding="utf-8") as f:
        Links(p).feed(f.read())
print("\n".join(problems) if problems else f"{len(pages)} page(s), every local link resolves")
sys.exit(1 if problems else 0)
