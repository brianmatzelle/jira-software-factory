"""jiraoauth.py: Jira over Atlassian OAuth 2.0 (3LO): the protocol pieces, with no hub and no database under them.

The authorization URL, a signed state that says which factory a consent was for, the token calls, verifying a
webhook delivery (a JWT, not X-Hub-Signature), and the dynamic webhook API. Stdlib only.
"""
import base64
import hashlib
import hmac
import json
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

try:
    from . import jira
except ImportError:  # imported as a top-level module (the tests do)
    import jira

AUTHORIZE = "https://auth.atlassian.com/authorize"
TOKEN = "https://auth.atlassian.com/oauth/token"
RESOURCES = "https://api.atlassian.com/oauth/token/accessible-resources"
ME = "https://api.atlassian.com/me"
SCOPES = "read:jira-work write:jira-work manage:jira-webhook read:me offline_access"
EVENTS = ["jira:issue_created", "jira:issue_updated"]


class OAuthError(Exception):
    def __init__(self, status, text):
        super().__init__(f"{status}: {text}")
        self.status = status
        self.text = text


def http(method, url, body=None, token=None):
    """JSON in, JSON out. An empty answer is None; an HTTP error is an OAuthError."""
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            got = r.read()
    except urllib.error.HTTPError as e:
        raise OAuthError(e.code, e.read().decode(errors="replace")[:300]) from None
    return json.loads(got) if got and got.strip() else None


# -- 1. the authorization URL
def authorize_url(client_id, redirect_uri, state):
    q = [("audience", "api.atlassian.com"), ("client_id", client_id), ("scope", SCOPES), ("redirect_uri", redirect_uri),
         ("state", state), ("response_type", "code"), ("prompt", "consent")]
    return AUTHORIZE + "?" + urllib.parse.urlencode(q, quote_via=urllib.parse.quote)


# -- 2. the state
def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _mac(secret, payload):
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest()


def make_state(secret, factory_id, now, ttl=600):
    payload = _b64(json.dumps({"f": factory_id, "e": int(now) + int(ttl), "n": secrets.token_hex(8)}).encode())
    return payload + "." + _b64(_mac(secret, payload))


def read_state(secret, state, now):
    """The factory id the state was made for, or None."""
    try:
        payload, sig = state.split(".")
        if not hmac.compare_digest(_mac(secret, payload), _unb64(sig)):
            return None
        d = json.loads(_unb64(payload))
        if not isinstance(d, dict) or d["e"] < now or not isinstance(d["f"], str):
            return None
        return d["f"]
    except Exception:
        return None


# -- 3. tokens
def exchange(app, code, redirect_uri, call=http):
    return call("POST", TOKEN, {"grant_type": "authorization_code", "client_id": app["client_id"],
                                "client_secret": app["client_secret"], "code": code, "redirect_uri": redirect_uri})


def refresh(app, refresh_token, call=http):
    """The answer carries a new refresh token; the old one stops working."""
    return call("POST", TOKEN, {"grant_type": "refresh_token", "client_id": app["client_id"],
                                "client_secret": app["client_secret"], "refresh_token": refresh_token})


def tokens(answer, now):
    return {"access_token": answer["access_token"], "refresh_token": answer.get("refresh_token"),
            "expires_at": now + int(answer["expires_in"])}


def resources(access_token, call=http):
    return call("GET", RESOURCES, token=access_token)


def me(access_token, call=http):
    """Who approved the consent: Atlassian's answer, whose account_id is what a factory keeps."""
    return call("GET", ME, token=access_token)


# -- 4. verifying a webhook delivery
def verify_delivery(app, header, now, leeway=60):
    """The claims of a delivery's Authorization header, or None. Never raises."""
    try:
        parts = str(header).strip().split()
        if len(parts) != 2 or parts[0] != "Bearer":
            return None
        seg = parts[1].split(".")
        if len(seg) != 3:
            return None
        head = json.loads(_unb64(seg[0]))
        if not isinstance(head, dict) or head.get("alg") != "HS256":
            return None
        want = hmac.new(app["client_secret"].encode(), (seg[0] + "." + seg[1]).encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(want, _unb64(seg[2])):
            return None
        claims = json.loads(_unb64(seg[1]))
        if not isinstance(claims, dict) or claims.get("iss") != app["client_id"]:
            return None
        exp = claims.get("exp")
        if isinstance(exp, bool) or not isinstance(exp, (int, float)) or exp < now - leeway:
            return None
        ctx = claims.get("context")
        if not isinstance(ctx, dict) or not ctx.get("cloudId"):
            return None
        return claims
    except Exception:
        return None


# -- 5. the webhook API
def projects(base, token, call=http):
    keys, start = [], 0
    while len(keys) < 500:
        a = call("GET", f"{base}/rest/api/3/project/search?maxResults=100&startAt={start}", token=token) or {}
        vals = a.get("values") or []
        keys += [v["key"] for v in vals if isinstance(v, dict) and v.get("key")]
        if a.get("isLast", True) or not vals:
            break
        start += len(vals)
    return sorted(keys[:500])


def jql_for(keys):
    ok = [k for k in keys if isinstance(k, str) and re.fullmatch(r"[A-Z][A-Z0-9_]*", k)]
    return "project in (%s)" % ", ".join(ok) if ok else None


def register(base, token, url, jql, call=http):
    a = call("POST", f"{base}/rest/api/3/webhook", {"url": url, "webhooks": [{"events": EVENTS, "jqlFilter": jql}]}, token=token)
    res = ((a or {}).get("webhookRegistrationResult") or [{}])[0]
    if res.get("errors"):
        raise OAuthError(400, "; ".join(str(e) for e in res["errors"])[:300])
    if res.get("createdWebhookId") is None:
        raise OAuthError(502, "no webhook id in the answer")
    return res["createdWebhookId"]


def extend(base, token, ids, call=http):
    a = call("PUT", f"{base}/rest/api/3/webhook/refresh", {"webhookIds": ids}, token=token)
    return when((a or {}).get("expirationDate"))


def unregister(base, token, ids, call=http):
    call("DELETE", f"{base}/rest/api/3/webhook", {"webhookIds": ids}, token=token)


def when(text):
    """2027-01-05T19:18:36.510-0500 -> seconds since the epoch; None when unreadable."""
    try:
        s = str(text).strip()
        m = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(Z|[+-]\d\d:?\d\d)", s)
        if not m:
            return None
        off = m.group(2)
        off = "+0000" if off == "Z" else off.replace(":", "")
        return int(datetime.strptime(m.group(1) + off, "%Y-%m-%dT%H:%M:%S%z").timestamp())
    except Exception:
        return None
