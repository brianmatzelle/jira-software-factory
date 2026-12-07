"""welcome.py: the small pieces of signing up with Jira. Standard library only.

Once: a value handed over once, by a code that is short-lived. allow: a count of recent events. factory_name: what a new
factory is called, from the Jira site it was made for."""
import re
import secrets
import threading
import urllib.parse


class Once:
    def __init__(self):
        self.lock = threading.Lock()
        self.items = {}                                   # code -> (expires, value)

    def put(self, value, now, ttl=300):
        with self.lock:
            self.items = {k: v for k, v in self.items.items() if v[0] > now}
            code = secrets.token_urlsafe(24)
            self.items[code] = (now + ttl, value)
            return code

    def take(self, code, now):
        with self.lock:
            hit = self.items.pop(code, None) if isinstance(code, str) else None
        return hit[1] if hit and hit[0] > now else None


def allow(times, now, most, window):
    kept = [t for t in times if now - t < window]
    return len(kept) < most, kept


def factory_name(resource):
    try:
        name = resource.get("name")
        if not isinstance(name, str) or not name.strip():
            host = urllib.parse.urlparse(str(resource.get("url") or "")).hostname or ""
            name = host.split(".")[0]
        return re.sub(r"[^\w .-]", "", name)[:60].strip() or "a factory"
    except Exception:  # noqa: BLE001
        return "a factory"
