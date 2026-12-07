"""jira.py: Jira Cloud's side. Verifying and reading a webhook; writing back to a ticket; an emitter for tests.

A Jira Cloud webhook registered with a secret arrives with
    X-Hub-Signature: sha256=<hex HMAC-SHA256 of the raw body, keyed with the secret>
    X-Atlassian-Webhook-Identifier: <an id that is the same on every retry of this delivery>
    X-Atlassian-Webhook-Retry: <n>          on a retry
Jira retries a delivery that isn't answered 2xx in time, so the same event can come several times, and two
events for one ticket can come out of order. Stdlib only.
"""
import base64
import hashlib
import hmac
import json
import re
import time
import urllib.error
import urllib.request
import uuid


def verify(secret, raw, header):
    """The signature header is for these bytes under this secret. Constant time; False for anything malformed."""
    if not header or "=" not in header:
        return False
    algo, _, sent = header.strip().partition("=")
    if algo.lower() != "sha256":
        return False
    want = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, sent.strip().lower())


def dedupe_key(headers, raw):
    """What makes two deliveries the same delivery: Jira's own id for it, or failing that, its bytes."""
    return headers.get("x-atlassian-webhook-identifier") or "sha256:" + hashlib.sha256(raw).hexdigest()


def _text(v):
    """A description: a string in webhooks today; Atlassian Document Format (a tree) from the v3 API."""
    if isinstance(v, str):
        return v
    if isinstance(v, dict):
        own = v.get("text") or ""
        kids = "".join(_text(c) for c in v.get("content") or [])
        return own + kids + ("\n" if v.get("type") in ("paragraph", "heading", "listItem", "codeBlock") else "")
    if isinstance(v, list):
        return "".join(_text(c) for c in v)
    return ""


def _is_status(item):
    """A changelog item for the status field: by fieldId, or without one by field name, any case (created sends "Status")."""
    if not isinstance(item, dict):
        return False
    if item.get("fieldId"):
        return item["fieldId"] == "status"
    return str(item.get("field") or "").lower() == "status"


def _scalar(v):
    return v if isinstance(v, (str, int, float)) and not isinstance(v, bool) else None


def _pick(src, keys):
    """The scalar values of `keys` in `src`, only those it has."""
    if not isinstance(src, dict):
        return {}
    return {k: src[k] for k in keys if _scalar(src.get(k)) is not None}


def slim(payload):
    """A webhook payload reduced to what the hub uses, from an allow-list: nothing about people (no user, comment,
    reporter, assignee, creator, custom field, or changelog item about anything but the status). Pure; never raises.
    parse(slim(p)) == parse(p)."""
    out = {"_slim": True}
    try:
        if not isinstance(payload, dict):
            return out
        out.update(_pick(payload, ("webhookEvent", "issue_event_type_name", "timestamp")))
        if isinstance(payload.get("timestamp"), str) and not payload["timestamp"].isdigit():
            out.pop("timestamp", None)
        ids = payload.get("matchedWebhookIds")
        if isinstance(ids, list):
            out["matchedWebhookIds"] = [i for i in ids if isinstance(i, int) and not isinstance(i, bool)]
        cl = payload.get("changelog")
        if isinstance(cl, dict) and isinstance(cl.get("items"), list):
            out["changelog"] = {"items": [_pick(i, ("field", "fieldId", "fromString", "toString"))
                                          for i in cl["items"] if _is_status(i)]}
        issue = payload.get("issue")
        if isinstance(issue, dict):
            oi = _pick(issue, ("id", "key", "self"))
            f = issue.get("fields")
            if isinstance(f, dict):
                of = _pick(f, ("summary",))
                if "description" in f and f["description"] is not None:
                    d = f["description"]
                    of["description"] = d if isinstance(d, str) else _text(d)
                if isinstance(f.get("labels"), list):
                    of["labels"] = [x for x in f["labels"] if _scalar(x) is not None]
                if isinstance(f.get("components"), list):
                    of["components"] = [_pick(c, ("name",)) for c in f["components"] if isinstance(c, dict)]
                for k, sub in (("project", ("key", "name")), ("issuetype", ("name",)), ("status", ("name",))):
                    if isinstance(f.get(k), dict):
                        of[k] = _pick(f[k], sub)
                oi["fields"] = of
            out["issue"] = oi
    except Exception:  # noqa: BLE001  never raises
        return {"_slim": True}
    return out


def parse(payload):
    """-> {"event", "at", "issue": {...}, "status_to", "status_from"} or None when the payload carries no issue.
    Only what the factory uses, by name; everything else in the payload is kept in the delivery row as it came."""
    issue = payload.get("issue") if isinstance(payload, dict) else None
    if not isinstance(issue, dict) or not issue.get("key"):
        return None
    f = issue.get("fields") or {}
    site = ""
    if isinstance(issue.get("self"), str) and "/rest/" in issue["self"]:
        site = issue["self"].split("/rest/")[0]
    to = frm = None
    for item in (payload.get("changelog") or {}).get("items") or []:
        if _is_status(item):
            to, frm = item.get("toString"), item.get("fromString")
    return {
        "event": payload.get("webhookEvent") or "",
        "at": int(payload.get("timestamp") or 0),
        "status_to": to, "status_from": frm,
        "issue": {
            "key": str(issue["key"])[:64], "jira_id": str(issue.get("id") or ""),
            "project": (f.get("project") or {}).get("key") or str(issue["key"]).rsplit("-", 1)[0],
            "type": (f.get("issuetype") or {}).get("name"),
            "summary": str(f.get("summary") or "")[:500],
            "description": _text(f.get("description")).strip()[:20000],
            "labels": [str(x) for x in f.get("labels") or []][:50],
            "components": [str(c.get("name")) for c in f.get("components") or [] if isinstance(c, dict)][:50],
            # the changelog is the event; the snapshot of the ticket may be older than it
            "status": to if to is not None else (f.get("status") or {}).get("name"),
            "url": f"{site}/browse/{issue['key']}" if site else None,
        },
    }


# -- writing back (optional: a factory that gave an API token)
SERVICE_ACCOUNT = "@serviceaccount.atlassian.com"
GATEWAY = "https://api.atlassian.com/ex/jira/"


def cloud_id(site):
    """The id Atlassian's gateway knows a site by. The site says it to anyone who asks."""
    with urllib.request.urlopen(site.rstrip("/") + "/_edge/tenant_info", timeout=30) as r:
        return json.loads(r.read())["cloudId"]


class Client:
    """A person's API token is used at the site's own address. A service account's token is refused there:
    it goes through Atlassian's gateway, which names the site by its cloud id (conf["cloud_id"])."""

    def __init__(self, conf):
        self.site = (conf.get("site") or "").rstrip("/")
        self.base = GATEWAY + conf["cloud_id"] if conf.get("cloud_id") else self.site
        self.auth = "Basic " + base64.b64encode(f"{conf.get('email')}:{conf.get('token')}".encode()).decode()
        self.ok = bool(self.site and conf.get("email") and conf.get("token"))
        oa = conf.get("oauth")
        if isinstance(oa, dict) and oa.get("cloud_id") and oa.get("access_token"):  # an OAuth app wins over a pasted token
            self.base = GATEWAY + oa["cloud_id"]
            self.auth = "Bearer " + oa["access_token"]
            self.ok = True

    def call(self, method, path, body=None):
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(), method=method,
                                     headers={"Authorization": self.auth, "Content-Type": "application/json", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            got = r.read()
        return json.loads(got) if got else {}

    def comment(self, key, text):
        return self.call("POST", f"/rest/api/2/issue/{key}/comment", {"body": text})

    def link(self, key, url, title, global_id, summary=None, resolved=False):
        """A remote issue link; a POST with a globalId already on the issue updates that link."""
        return self.call("POST", f"/rest/api/2/issue/{key}/remotelink", remote_link(url, title, global_id, summary, resolved))

    def transition(self, key, name=None):
        """Move the ticket to the status (or by the transition) called `name`; with no name, to whichever status
        the site counts as done. -> the status it went to, or None when the workflow offers no such move from here."""
        ts = self.call("GET", f"/rest/api/2/issue/{key}/transitions").get("transitions") or []
        t = pick_transition(ts, name)
        if t is None:
            return None
        self.call("POST", f"/rest/api/2/issue/{key}/transitions", {"transition": {"id": t["id"]}})
        return (t.get("to") or {}).get("name") or t.get("name")


def remote_link(url, title, global_id, summary=None, resolved=False):
    """The body of Jira's remote issue link."""
    obj = {"url": url, "title": title}
    if summary is not None:
        obj["summary"] = summary
    obj["status"] = {"resolved": bool(resolved)}
    return {"globalId": global_id, "application": {"type": "cc.starting.factory", "name": "Software Factory"},
            "relationship": "built by", "object": obj}


def run_url(public_url, run_id):
    return f"{str(public_url).rstrip('/')}/#run={run_id}"


def link_global_id(factory_id, issue_key):
    """One link per ticket: a later run of the same ticket replaces it."""
    return f"factory={factory_id}&issue={issue_key}"


def pick_transition(ts, name=None):
    to = lambda t: t.get("to") or {}  # noqa: E731
    if name:
        want = name.strip().lower()
        return next((t for t in ts if want in ((t.get("name") or "").lower(), (to(t).get("name") or "").lower())), None)
    done = [t for t in ts if (to(t).get("statusCategory") or {}).get("key") == "done"]
    # a workflow can have several done statuses (Done, Won't do, ...): the one named Done when there is one
    return next((t for t in done if (to(t).get("name") or "").lower() == "done"), done[0] if done else None)


# -- the emitter: a webhook shaped and signed as Jira Cloud's, for tests and for a demo without a Jira site
def payload_for(key, status, frm, summary, description="", project=None, type_="Task", labels=(), components=()):
    project = project or key.rsplit("-", 1)[0]
    return {
        "timestamp": int(time.time() * 1000), "webhookEvent": "jira:issue_updated", "issue_event_type_name": "issue_generic",
        "user": {"displayName": "the emitter"},
        "issue": {"id": str(abs(hash(key)) % 10 ** 6), "key": key, "self": f"https://emitter.invalid/rest/api/2/issue/{key}",
                  "fields": {"summary": summary, "description": description, "labels": list(labels),
                             "components": [{"name": c} for c in components], "project": {"key": project, "name": project},
                             "issuetype": {"name": type_}, "status": {"name": status}}},
        "changelog": {"id": "1", "items": [{"field": "status", "fieldtype": "jira", "fromString": frm, "toString": status}]},
    }


def send(url, secret, payload, delivery_id=None, retry=0, sign=True):
    raw = json.dumps(payload).encode()
    h = {"Content-Type": "application/json", "X-Atlassian-Webhook-Identifier": delivery_id or str(uuid.uuid4()),
         "User-Agent": "Atlassian Webhook HTTP Client"}
    if sign:
        h["X-Hub-Signature"] = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if retry:
        h["X-Atlassian-Webhook-Retry"] = str(retry)
    req = urllib.request.Request(url, data=raw, method="POST", headers=h)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        body = e.read()
        try:
            return e.code, json.loads(body)
        except ValueError:
            return e.code, {"raw": body.decode(errors="replace")[:200]}


def emit(a):
    split = lambda s: [x.strip() for x in s.split(",") if x.strip()]  # noqa: E731
    p = payload_for(a.key, a.status, a.frm, a.summary, a.description, a.project, a.type, split(a.labels), split(a.components))
    did = a.id or str(uuid.uuid4())
    print(*send(a.url, a.secret, p, did))
    if a.twice:
        print(*send(a.url, a.secret, p, did, retry=1), "(the same delivery again)")
    return 0


# -- what the factory says on a ticket as a run goes (pure: the engine passes the values)
def mr_text(number, repo, public_url, path):
    """`merge request !N in REPO`, with its URL when the forge has a public one."""
    pub = (public_url or "").rstrip("/")
    return f"merge request !{number} in {repo}" + (f" ({pub}{path})" if pub and path else "")


def quoted(text, most=1500):
    """Agent-written text (Markdown) inside a no-format block, so Jira's wiki markup leaves it alone."""
    t = re.sub(r"\{noformat[^}]*\}", "", str(text or "").strip(), flags=re.I).strip()
    if not t:
        return "(nothing written)"
    if len(t) > most:
        t = t[:most].rstrip() + " […]"
    return "{noformat}\n" + t + "\n{noformat}"


def text_queued(run_id, repo, trace):
    return f"The factory received this: run {run_id} for {repo} is queued and starts when a slot is free. Live trace: {trace}"


def text_started(run_id, repo, branch, trace):
    return f"The factory started on this: run {run_id}, in {repo} on the branch {branch}. Live trace: {trace}"


def text_opened(mr, summary):
    return f"The programmer opened {mr}; it is with the reviewer now. Its summary:\n" + quoted(summary)


def text_pushed(feedback, rounds, base):
    kind = (feedback or {}).get("kind")
    if kind == "review":
        what = f"The programmer pushed changes answering the review (round {rounds}); it is with the reviewer again."
    elif kind == "conflict":
        what = f"The programmer rebased onto {base}; it is with the reviewer again."
    elif kind == "tests":
        what = "The programmer pushed a fix for the failing tests; it is with the reviewer again."
    else:
        what = "The programmer pushed more work; it is with the reviewer again."
    return what


def text_review(rounds, most, body):
    return f"The reviewer asked for changes (round {rounds} of {most}); it is back with the programmer. The review:\n" + quoted(body)


def text_conflict(number, base):
    return f"Merge request {number} conflicts with {base}, which moved in the meantime; it is back with the programmer to rebase."


def text_tests(number):
    return f"The tests fail on merge request !{number}, so it was not merged; it is back with the programmer."


def text_deployed(url, sha):
    return f"This is live: {url} now runs {sha[:10]}."


def text_deploy_failed(url, sha, error, public_url):
    return (f"The deploy of {sha[:10]} to {url} failed, and the version before it is still running: {error}\n"
            f"It is tried again on the next merge, or with \"Deploy again\" on the factory's page ({public_url}).")


def say(db, client_for, run_id, issue_key, step, text, log=print):
    """A comment on a run's ticket, at most once per (run, step); the run's `jira` event is the mark. Never raises.
    client_for() -> a Client (called only when there is something to post)."""
    try:
        if db.one("SELECT 1 AS x FROM run_events WHERE run_id = %s AND kind = 'jira' AND data->>'step' = %s", run_id, step):
            return
        try:
            c = client_for()
            if c.ok:
                c.comment(issue_key, text)
                data = {"step": step, "text": text, "told": True}
            else:
                data = {"step": step, "told": False}
        except Exception as e:  # noqa: BLE001  nothing depends on Jira; tried once
            data = {"step": step, "told": False, "error": str(e)[:200]}
        db.emit(run_id, "jira", data)
    except Exception as e:  # noqa: BLE001
        log(f"run {run_id}: say_jira {step}: {type(e).__name__}: {e}")
