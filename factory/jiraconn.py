"""jiraconn.py: a factory's Jira OAuth tokens, kept fresh. Stdlib only (no PyYAML, no psycopg)."""
import json
import time

try:
    from . import jiraoauth
except ImportError:  # imported as a top-level module (the tests do)
    import jiraoauth


def due(oauth, now, margin=120):
    """True when the access token has no known expiry or expires within `margin` seconds."""
    exp = (oauth or {}).get("expires_at")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)):
        return True
    return exp - now <= margin


def fresh(db, app, factory_id, now=None, refresh=jiraoauth.refresh):
    """The factory's whole jira object with a good access token, or None (no oauth, no app, or a broken connection).

    Refresh tokens rotate, so the read, the refresh and the write happen under one row lock."""
    if app is None:
        return None
    now = time.time() if now is None else now
    with db.tx():
        row = db.one("SELECT jira FROM factories WHERE id = %s FOR UPDATE", factory_id)
        j = (row or {}).get("jira") or {}
        if isinstance(j, str):
            j = json.loads(j)
        oa = j.get("oauth")
        if not isinstance(oa, dict) or oa.get("error"):
            return None
        if not due(oa, now):
            return j
        try:
            got = refresh(app, oa.get("refresh_token"))
            new = jiraoauth.tokens(got, now)
        except jiraoauth.OAuthError as e:
            if 400 <= e.status <= 499:
                oa["error"] = f"Atlassian no longer accepts this connection ({e.text[:150]}); connect again"
                db.q("UPDATE factories SET jira = %s::jsonb WHERE id = %s", json.dumps(j), factory_id)
                return None
            raise
        oa["access_token"] = new["access_token"]
        if new["refresh_token"]:
            oa["refresh_token"] = new["refresh_token"]
        oa["expires_at"] = new["expires_at"]
        db.q("UPDATE factories SET jira = %s::jsonb WHERE id = %s", json.dumps(j), factory_id)
        return j
