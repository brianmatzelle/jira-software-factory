"""jiraconn.py: a factory's Jira OAuth tokens, kept fresh. Stdlib only (no PyYAML, no psycopg)."""
import json
import time

try:
    from . import jira, jiraoauth
except ImportError:  # imported as a top-level module (the tests do)
    import jira
    import jiraoauth


def read_oauth_app(cfg):
    """The Atlassian app's credentials from the hub's home, or None (OAuth off). The hub and the deployer both use it."""
    from . import config
    try:
        d = json.loads(config.read_secret(cfg, "jira-oauth.json") or "")
    except ValueError:
        return None
    if isinstance(d, dict) and all(isinstance(d.get(k), str) and d[k] for k in ("client_id", "client_secret")):
        return {"client_id": d["client_id"], "client_secret": d["client_secret"]}
    return None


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


WEBHOOK_LIFE = 30 * 86400


def plan(webhook, keys, now, margin=7 * 86400):
    """What to do about a factory's webhook: "register", "extend" or "keep". Pure."""
    w = webhook if isinstance(webhook, dict) else {}
    exp = w.get("expires_at")
    if w.get("id") is None or sorted(keys) != sorted(w.get("projects") or []):
        return "register"
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or exp <= now:
        return "register"
    if exp - now <= margin:
        return "extend"
    return "keep"


def _store(db, factory_id, patch):
    """Merge `patch` into oauth.webhook in one UPDATE; nothing beside it is written (a token refresh may be)."""
    db.q("UPDATE factories SET jira = jsonb_set(jira, '{oauth,webhook}', "
         "COALESCE(jira #> '{oauth,webhook}', '{}'::jsonb) || %s::jsonb) WHERE id = %s", json.dumps(patch), factory_id)


def upkeep(db, app, factory_id, url, now=None, api=jiraoauth):
    """One pass over one factory's webhook. -> "register", "extend", "keep", or None (no working connection)."""
    now = int(time.time() if now is None else now)
    j = fresh(db, app, factory_id, now)
    if j is None:
        return None
    oa = j["oauth"]
    base, token = jira.GATEWAY + oa["cloud_id"], oa["access_token"]
    old = oa.get("webhook") if isinstance(oa.get("webhook"), dict) else {}
    try:
        keys = api.projects(base, token)
        if not keys:
            _store(db, factory_id, {"error": "this Jira account sees no project"})
            return None
        what = plan(old, keys, now)
        if what == "register":
            new = api.register(base, token, url, api.jql_for(keys))
            _store(db, factory_id, {"id": new, "projects": sorted(keys), "expires_at": now + WEBHOOK_LIFE, "error": None})
            if old.get("id") is not None and old["id"] != new:
                try:
                    api.unregister(base, token, [old["id"]])
                except Exception:  # noqa: BLE001
                    pass
        elif what == "extend":
            exp = api.extend(base, token, [old["id"]])
            _store(db, factory_id, {"expires_at": exp if exp is not None else now + WEBHOOK_LIFE, "error": None})
        else:
            if old.get("error"):
                _store(db, factory_id, {"error": None})
        return what
    except jiraoauth.OAuthError as e:
        _store(db, factory_id, {"error": str(e.text)[:200]})
        return None


MSG_PASTED_TWICE = "this factory takes Jira's events through its OAuth connection; delete the webhook pasted into Jira's settings"


def admit(jira_conf, webhook_secret, headers, raw, app, now):
    """Whether a delivery is to be applied: ("apply", None), ("ignore", detail) or ("refuse", message). Pure."""
    oa = (jira_conf or {}).get("oauth")
    oa = oa if isinstance(oa, dict) else None
    sig = headers.get("x-hub-signature")
    if sig:
        if not jira.verify(webhook_secret, raw, sig):
            return "refuse", "X-Hub-Signature doesn't match this factory's secret"
        wh = (oa or {}).get("webhook")
        if isinstance(wh, dict) and wh.get("id") is not None:
            return "ignore", MSG_PASTED_TWICE
        return "apply", None
    auth = headers.get("authorization") or ""
    if auth.startswith("Bearer "):
        if app is None or oa is None:
            return "refuse", "the delivery's token isn't from this factory's Jira app"
        claims = jiraoauth.verify_delivery(app, auth, now)
        if claims is None:
            return "refuse", "the delivery's token isn't from this factory's Jira app"
        if claims["context"]["cloudId"] != oa.get("cloud_id"):
            return "refuse", "the delivery is from another Jira site than the one this factory is connected to"
        return "apply", None
    return "refuse", "X-Hub-Signature doesn't match this factory's secret"
