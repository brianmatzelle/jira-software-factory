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


def refusal(taken_site, mine, all_times, now):
    """None when a factory may be made, else (status, text). The 409 is checked first."""
    if taken_site is not None:
        return 409, f"A factory is already connected to {taken_site}. Open it with its key, or ask whoever connected it for the key."
    if not (allow(mine, now, 3, 3600)[0] and allow(all_times, now, 20, 86400)[0]):
        return 429, "Too many factories were made just now. Try again in an hour."
    return None


def factory_name(resource):
    try:
        name = resource.get("name")
        if not isinstance(name, str) or not name.strip():
            host = urllib.parse.urlparse(str(resource.get("url") or "")).hostname or ""
            name = host.split(".")[0]
        return re.sub(r"[^\w .-]", "", name)[:60].strip() or "a factory"
    except Exception:  # noqa: BLE001
        return "a factory"


def choice(taken, stored_owner, account_id):
    """What the callback does for a sign-up's consent: "signup" (the site is free), "signin" (same person), "403"
    (someone else) or "409" (taken, and no person was stored: connected before sign-in existed)."""
    if not taken:
        return "signup"
    if not stored_owner:
        return "409"
    return "signin" if account_id and stored_owner == account_id else "403"
