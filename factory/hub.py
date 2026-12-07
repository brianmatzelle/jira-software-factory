"""hub.py: the factory's one HTTP service. Webhooks in, the API, live progress out, and the web client.

  POST /hooks/jira/{factory}           Jira Cloud's webhook for one factory. Authenticated by its HMAC signature
                                       (X-Hub-Signature) under that factory's secret; answered in milliseconds
                                       from one transaction (intake.py); safe to deliver any number of times.

  GET  /join                           the page to give someone, with the password: they name a factory and get its key
  POST /v1/factories   {name, invite}  make a factory -> {id, token, webhook_url, webhook_secret}. `invite` is the
                                       sign-up password (`factory invite`); the token is the factory's API key,
                                       shown once; everything below needs `Authorization: Bearer <token>`. The
                                       factory's orchestrator VM is made at once.
  GET  /oauth/jira/start               sign up with Jira: Atlassian's consent, then a new factory, connected, named for the site
                                       Pressing it again as the person who connected the site signs in to that factory instead
  POST /v1/welcome     {code}          trade the one-time code (in the page's #welcome=) once for {token, name, kind}: the new
                                       factory's key (kind "key"), or a 30-day session token (kind "session") for a sign-in
  DELETE /v1/session                   forget the session this request was made with (nothing under the key)
  GET  /v1/factory                     the factory: webhook URL and secret, repositories, policy, capacity
  PUT  /v1/factory/jira {site,email,token,done_transition}   optional: lets the factory comment on tickets (keeps `oauth`)
  POST/DELETE /v1/factory/jira/oauth      start / remove the OAuth connection;  GET /oauth/jira/callback is Atlassian's return
  POST /v1/repos       {name, description?, template?, import_url?, demo?}   a repository on the git VM. `template`
                                       starts it from templates/<name>; a web template also gives it an address and
                                       a VM, and every merge is deployed there (apps.py)
  GET  /v1/apps                        the factory's served apps: address, the commit live, the commit wanted, state
  POST /v1/apps/{repo}/deploy          deploy the base branch as it stands now (again, after a deploy that failed)
  GET  /v1/policy | PUT /v1/policy     the routing policy, by hand (the orchestrator chat is the usual way)
  GET  /v1/chat?after=N                the conversation with the orchestrator
  POST /v1/chat        {text}          say something to it -> NDJSON: status, delta, tool, done|error, line, end
  GET  /v1/issues                      every Issue with its latest Run
  GET  /v1/issues/{key}                one Issue and all its Runs
  POST /v1/issues/{key}/runs           a new Run for it (a retry) -> 201 {run} | 409 when one is under way
  GET  /v1/runs/{id}                   a Run: state, queue position, VM, merge request, cost
  POST /v1/runs/{id}/cancel            ask for it to stop -> 202
  GET  /v1/runs/{id}/events?after=N    its trace, a page at a time (JSON)
  GET  /v1/runs/{id}/stream            its trace, live (SSE). Each event's id is its seq; `Last-Event-ID` (or
                                       ?after=N) resumes after that seq with nothing lost and nothing repeated.
  POST /v1/runs/{id}/share             make a read-only link to this run -> {token, url}; DELETE takes it back
  GET  /v1/shared/{token}              no factory token: the run a share link names (share.py)
  GET  /v1/shared/{token}/stream       no factory token: that run's trace, live, resumable like the one above
  GET  /v1/stream                      SSE: {"type":"board"} whenever anything on the factory's board changed
  GET  /v1/deliveries                  the last webhooks and what each one did
  GET  /health                         the hub, the database, the daemon, the git VM
  *    anything, Host: <app's name>    passed to that app's VM (the name is <repo>-<factory>.<apps.domain>)

The stream is the trace table read forward. An agent's output is written to Postgres first and a NOTIFY says so;
a watcher is sent what is in the table past the seq it has. So a reconnect, a second watcher, a hub restart and
"show me yesterday's run" are all the same read.
"""
import hashlib
import http.client
import http.server
import json
import os
import queue
import re
import secrets
import threading
import time
import urllib.parse

import psycopg

from . import apps as appsmod, pending as pendingmod, chat as chatmod, config, db as dbmod, engine as enginemod, forge as forgemod, gitinfo, intake, jira as jiramod, jiraoauth, jiraconn, policy as policymod, share as sharemod, sosa as sosamod, welcome as welcomemod
from .db import J, LIVE, TERMINAL

WEB = os.path.join(config.REPO, "web")
DEMO = os.path.join(config.REPO, "demo", "seed")
SIGNUP = "+signup"                  # the factory id a sign-up's state carries; a real id never starts with +
STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/join": ("index.html", "text/html; charset=utf-8"), "/privacy": ("privacy.html", "text/html; charset=utf-8"), "/markdown.js": ("markdown.js", "text/javascript"), "/app.js": ("app.js", "text/javascript"), "/style.css": ("style.css", "text/css")}
CSP = "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
MAX_BODY = 2 << 20
REPO_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade",
       "content-length", "host", "server", "date", "x-robots-tag", "x-content-type-options"}
MAX_APP_BODY = 8 << 20


def log(msg):
    print(time.strftime("%F %T ") + msg, flush=True)


def dumps(o):
    return json.dumps(o, default=str)


def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()


class Refused(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class Bus:
    """Who is waiting for what changed. Postgres says a run has new events (NOTIFY); every stream watching that
    run wakes and reads the table. If the listener is down, streams still wake every few seconds and read."""

    def __init__(self):
        self.cv, self.v = threading.Condition(), {}

    def bump(self, key):
        with self.cv:
            self.v[key] = self.v.get(key, 0) + 1
            self.cv.notify_all()

    def version(self, key):
        with self.cv:
            return self.v.get(key, 0)

    def wait(self, key, seen, timeout):
        with self.cv:
            self.cv.wait_for(lambda: self.v.get(key, 0) != seen, timeout)
            return self.v.get(key, 0)


class Hub:
    def __init__(self, cfg):
        self.cfg = cfg
        self.commit = gitinfo.commit_of(config.REPO)  # read once: the hub is restarted on every deploy
        dsn = config.read_secret(cfg, "dsn")
        fj = config.read_secret(cfg, "forge.json")
        if not dsn or not fj:
            raise SystemExit("the hub's home has no DSN or forge token yet: run `factory up` first")
        self.dsn = dsn
        self.db = dbmod.DB(dsn, size=16)
        self.db.migrate()
        self.sosa = sosamod.Daemon(cfg["sosa"]["home"])
        self.git_public = (cfg["services"]["git"].get("public_url") or "").rstrip("/")
        self.forge = forgemod.Forge(config.forge_url(cfg), json.loads(fj)["token"])
        self.forge_admin = json.loads(fj)["admin"]
        self.bus = Bus()
        self.apps = appsmod.Apps(cfg, self.db, self.sosa, self.forge)
        self.oauth_app = self.read_oauth_app(cfg)
        self.engine = enginemod.Engine(cfg, self.db, self.sosa, self.forge, self.apps, oauth_app=self.oauth_app)
        self.chat = chatmod.Chat(cfg, self.db, self.sosa, self.make_repo)
        self.wrong = {}
        self.welcome = welcomemod.Once()
        self.signup_lock = threading.Lock()
        self.signups_by = {}                    # address -> times of sign-ups
        self.signups = []                       # times of every sign-up on the host
        self.pending_cache = {}
        self.public = cfg["hub"]["public_url"].rstrip("/")

    @staticmethod
    def read_oauth_app(cfg):
        return jiraconn.read_oauth_app(cfg)

    def start(self):
        threading.Thread(target=self.listen_forever, daemon=True, name="listen").start()
        self.engine.start()
        self.apps.start()
        self.chat.start()
        threading.Thread(target=self.slim_deliveries, daemon=True, name="slim-deliveries").start()
        if self.oauth_app is not None:
            threading.Thread(target=self.webhooks_forever, daemon=True, name="jira-webhooks").start()

    def slim_deliveries(self, batch=200):
        """Once, in the background: deliveries stored before the hub kept only what it uses are reduced the same way.
        One batch per transaction; a failure ends the pass and the next start carries on."""
        done = 0
        try:
            while True:
                with self.db.tx():
                    rows = self.db.q("SELECT id, body FROM deliveries WHERE NOT (body ? '_slim') ORDER BY id LIMIT %s", batch)
                    for r in rows:
                        self.db.q("UPDATE deliveries SET body = %s WHERE id = %s", J(jiramod.slim(r["body"])), r["id"])
                if not rows:
                    break
                done += len(rows)
        except Exception as e:  # noqa: BLE001
            log(f"slim-deliveries: {type(e).__name__}: {e}; stopped after {done} rows, the next start carries on")
            return
        log(f"slim-deliveries: reduced {done} rows")

    def webhook_url(self, fid):
        return f"{self.public}/hooks/jira/{fid}"

    def webhooks_forever(self):
        """A minute after the start and every six hours: each connected factory's webhook is registered, extended or kept."""
        time.sleep(60)
        while True:
            try:
                self.db.q("DELETE FROM sessions WHERE expires_at <= now()")
            except Exception as e:  # noqa: BLE001
                log(f"sessions: {type(e).__name__}: {e}")
            try:
                for r in self.db.q("SELECT id FROM factories WHERE jira ? 'oauth'"):
                    try:
                        jiraconn.upkeep(self.db, self.oauth_app, r["id"], self.webhook_url(r["id"]))
                    except Exception as e:  # noqa: BLE001
                        log(f"jira-webhooks: factory {r['id']}: {type(e).__name__}: {e}")
            except Exception as e:  # noqa: BLE001
                log(f"jira-webhooks: {type(e).__name__}: {e}")
            time.sleep(6 * 3600)

    def listen_forever(self):
        """One connection that only listens. What it hears wakes streams, the scheduler, and a run being cancelled."""
        while True:
            try:
                with psycopg.connect(self.dsn, autocommit=True) as c:
                    for ch in ("run_events", "board", "run_ctl", "queue", "apps", "dispatch"):
                        c.execute(f"LISTEN {ch}")
                    log("listening to Postgres")
                    for n in c.notifies():
                        if n.channel == "run_events":
                            self.bus.bump(("run", int(n.payload)))
                        elif n.channel == "board":
                            self.bus.bump(("board", n.payload))
                        elif n.channel == "run_ctl":
                            self.engine.on_cancel(int(n.payload))
                        elif n.channel == "queue":
                            self.engine.poke()
                        elif n.channel == "apps":
                            self.apps.poke()
                        elif n.channel == "dispatch":
                            self.chat.poke()
            except Exception as e:  # noqa: BLE001
                log(f"listen: {type(e).__name__}: {e}; again in 2 s")
                time.sleep(2)

    # -- factories
    def factory_by_token(self, token):
        """The factory a key opens, else the one a session that has not expired opens."""
        if not token:
            return None
        d = digest(token)
        return (self.db.one("SELECT * FROM factories WHERE token_hash = %s", d)
                or self.db.one("SELECT f.* FROM sessions s JOIN factories f ON f.id = s.factory_id WHERE s.token_hash = %s AND s.expires_at > now()", d))

    def make_session(self, fid):
        token = "fcs_" + secrets.token_urlsafe(32)
        self.db.q("INSERT INTO sessions (token_hash, factory_id, expires_at) VALUES (%s, %s, now() + interval '30 days')", digest(token), fid)
        return token

    def end_session(self, token):
        if token:
            self.db.q("DELETE FROM sessions WHERE token_hash = %s", digest(token))

    def make_factory(self, name, invite, where):
        want = config.read_secret(self.cfg, "invite")
        t = time.time()
        tries = self.wrong[where] = [x for x in self.wrong.get(where, []) if t - x < 600]
        if len(tries) >= 8:
            raise Refused(429, "slow_down", "too many wrong passwords from here; try again in ten minutes")
        if not want or not isinstance(invite, str) or not secrets.compare_digest(invite.strip().encode(), want.encode()):
            tries.append(t)
            raise Refused(403, "invite", "that isn't the password")
        return self.new_factory(name, where)

    def new_factory(self, name, where):
        name = re.sub(r"[^\w .-]", "", str(name or ""))[:60].strip() or "a factory"
        fid = "f" + secrets.token_hex(4)
        token, secret = "fct_" + secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        try:                                    # its corner of the git VM: an org and two bot accounts of its own
            self.forge.make_org(fid)
            fg = {"org": fid, "dev": {"user": f"{fid}-dev", "token": self.forge.make_bot(f"{fid}-dev")},
                  "rev": {"user": f"{fid}-rev", "token": self.forge.make_bot(f"{fid}-rev")}}
        except forgemod.ForgeError as e:
            raise Refused(502, "forge", f"the git VM couldn't set up the factory: {e}")
        with self.db.tx():
            self.db.q("INSERT INTO factories (id, name, token_hash, webhook_secret, forge, policy) VALUES (%s, %s, %s, %s, %s, %s)",
                      fid, name, digest(token), secret, J(fg), J(policymod.DEFAULT))
            self.db.q("INSERT INTO policy_versions (factory_id, version, policy, author) VALUES (%s, 1, %s, 'default')", fid, J(policymod.DEFAULT))
        log(f"factory {fid} ({name}) made from {where}")
        threading.Thread(target=self.chat.warm, args=(fid,), daemon=True).start()     # its orchestrator, ready before it's spoken to
        return {"id": fid, "name": name, "token": token, "webhook_url": f"{self.public}/hooks/jira/{fid}", "webhook_secret": secret}

    def app_pending(self, fid, repo, path, base, live_sha):
        """The merged tickets on the base branch that the running commit lacks; None if it can't be worked out."""
        key = (fid, repo, live_sha)
        hit = self.pending_cache.get(key)
        if hit and time.time() - hit[0] < 5:
            return hit[1]
        try:
            commits = self.forge.commits_between(path, live_sha, base)
            runs = self.db.q(
                "SELECT DISTINCT ON (i.key) i.key, r.id AS run, r.pr_number, r.pr_url, i.url AS issue_url FROM runs r JOIN issues i ON i.id = r.issue_id "
                "WHERE r.factory_id = %s AND r.repo = %s AND r.state = 'merged' AND r.pr_number IS NOT NULL ORDER BY i.key, r.id DESC", fid, repo)
            out = pendingmod.pending(commits, runs)
        except (forgemod.ForgeError, psycopg.Error, OSError, KeyError, ValueError) as e:
            log(f"factory {fid}: couldn't list what waits for Deploy ({e})")
            out = None
        self.pending_cache = {k: v for k, v in self.pending_cache.items() if time.time() - v[0] < 5}
        self.pending_cache[key] = (time.time(), out)
        return out

    def factory_view(self, fac):
        fid = fac["id"]
        live = self.db.one("SELECT count(*) AS n FROM runs WHERE state = ANY(%s)", list(LIVE))["n"]
        queued = self.db.one("SELECT count(*) AS n FROM runs WHERE state = 'queued'")["n"]
        j = fac["jira"] or {}
        oa = j.get("oauth") if isinstance(j.get("oauth"), dict) else {}
        oa_ok = oa.get("access_token") and not oa.get("error")
        git = None
        if self.git_public:                       # a read-only sign-in for the forge's pages, made the first time it's asked for
            fg = fac["forge"]
            if not fg.get("view"):
                try:
                    fg["view"] = {"user": f"{fid}-view", "password": self.forge.make_viewer(fg["org"], f"{fid}-view")}
                    self.db.q("UPDATE factories SET forge = %s WHERE id = %s", J(fg), fid)
                except forgemod.ForgeError as e:
                    log(f"factory {fid}: no viewer account ({e})")
            v = fg.get("view")
            if v:                                 # a person may rename the account on the forge: its id says who it is now
                try:
                    u = self.forge.account(uid=v["id"]) if v.get("id") else self.forge.account(name=v["user"])
                    if u and (u["id"], u["login"]) != (v.get("id"), v["user"]):
                        v["id"], v["user"] = u["id"], u["login"]
                        self.db.q("UPDATE factories SET forge = %s WHERE id = %s", J(fg), fid)
                except forgemod.ForgeError as e:
                    log(f"factory {fid}: couldn't check the viewer account's name ({e})")
            if v:
                git = {"url": f"{self.git_public}/{fg['org']}", "user": fg["view"]["user"], "password": fg["view"]["password"]}
        repos = self.db.q(
            "SELECT p.name, p.description, p.forge_path, p.base, a.host AS app_host, a.state AS app_state, a.error AS app_error, "
            "a.live_sha AS app_live, a.dns AS app_dns, a.kind AS app_kind, a.auto AS app_auto FROM repos p LEFT JOIN apps a ON a.factory_id = p.factory_id AND a.repo = p.name "
            "WHERE p.factory_id = %s ORDER BY p.name", fid)
        for r in repos:
            if r["app_kind"] == "self" and r["app_live"]:
                r["app_pending"] = self.app_pending(fid, r["name"], r["forge_path"], r["base"], r["app_live"])
        return {"id": fid, "git": git, "git_url": self.git_public, "name": fac["name"], "webhook_url": f"{self.public}/hooks/jira/{fid}", "webhook_secret": fac["webhook_secret"],
                "repos": repos,
                "templates": [{"name": t["name"], "description": t["description"], "app": t["app"]} for t in appsmod.templates().values()
                              if self.apps.enabled or not t["app"]],
                "policy": fac["policy"], "policy_version": fac["policy_version"], "set_up": policymod.set_up(fac["policy_version"]),
                "jira": {"site": j.get("site"), "email": j.get("email"), "done_transition": j.get("done_transition"),
                         "connected": bool(j.get("token")) or bool(oa_ok),
                         "oauth": {"available": self.oauth_app is not None, "connected": bool(oa), "owner": bool(oa.get("account_id")), "site": oa.get("site"), "error": oa.get("error"),
                                   "events": (oa.get("webhook") or {}).get("id") is not None, "projects": (oa.get("webhook") or {}).get("projects") or [],
                                   "webhook_error": (oa.get("webhook") or {}).get("error")}},
                "capacity": {"runs_at_once": self.cfg["capacity"]["runs"], "under_way": live, "queued": queued},
                "orchestrator_busy": fid in self.chat.busy}

    def make_repo(self, fac, b):
        name = str(b.get("name") or "").strip().lower()
        if not REPO_NAME.match(name):
            raise Refused(400, "name", "a repository's name is lower-case letters, digits, . _ - (up to 40)")
        if self.db.one("SELECT 1 FROM repos WHERE factory_id = %s AND name = %s", fac["id"], name):
            raise Refused(409, "exists", f"there is already a repository named {name}")
        org, fg = fac["forge"]["org"], fac["forge"]
        desc = str(b.get("description") or "")[:300]
        tpl, tname = None, str(b.get("template") or "").strip()
        if tname and tname not in ("empty", "none"):
            tpl = appsmod.templates().get(tname)
            if tpl is None:
                raise Refused(400, "template", f"no template named {tname!r} (there are: {', '.join(appsmod.templates()) or 'none'})")
            if tpl["app"]:
                if not self.apps.enabled:
                    raise Refused(400, "template", "this host serves no apps (factory.yaml has no apps.domain)")
                most = int(self.apps.a.get("per_factory") or 5)
                if self.db.one("SELECT count(*) AS n FROM apps WHERE factory_id = %s AND kind = 'vm'", fac["id"])["n"] >= most:
                    raise Refused(409, "apps", f"a factory may have {most} served apps, and this one has them")
        writers = (fg["dev"]["user"], fg["rev"]["user"])
        try:
            if b.get("import_url"):
                self.forge.migrate_repo(org, name, str(b["import_url"]), desc, writers)
            else:
                self.forge.make_repo(org, name, desc, writers)
                if tpl:
                    self.forge.commit_files(f"{org}/{name}", "main", {fp: appsmod.fill(text, name, desc) for fp, text in tpl["files"].items()},
                                            f"Start from the {tname} template")
                elif b.get("demo"):
                    files = {}
                    for root, _, fns in os.walk(DEMO):
                        for fn in fns:
                            p = os.path.join(root, fn)
                            files[os.path.relpath(p, DEMO)] = open(p).read()
                    self.forge.commit_files(f"{org}/{name}", "main", files, "A small app to work on")
            info = self.forge.call("GET", f"/repos/{org}/{name}")
            self.forge.protect(f"{org}/{name}", info.get("default_branch") or "main", self.forge_admin)
        except forgemod.ForgeError as e:
            raise Refused(502, "forge", str(e))
        self.db.q("INSERT INTO repos (factory_id, name, forge_path, description, base) VALUES (%s, %s, %s, %s, %s)",
                  fac["id"], name, f"{org}/{name}", desc, info.get("default_branch") or "main")
        url = self.apps.create(fac["id"], name) if tpl and tpl["app"] else None
        self.db.q("SELECT pg_notify('board', %s)", fac["id"])
        return {"name": name, "forge_path": f"{org}/{name}", "description": desc, "template": tname or None, "url": url}

    # -- reads
    def issues(self, fid):
        return self.db.q(
            "SELECT i.key, i.summary, i.project, i.type, i.status, i.labels, i.components, i.url, i.updated_at, i.dispatch, i.dispatch_note, "
            "r.id AS run, r.state, r.attempt, r.repo, r.rounds, r.pr_number, r.error, r.cost_usd, r.queued_at, r.finished_at "
            "FROM issues i LEFT JOIN LATERAL (SELECT * FROM runs WHERE issue_id = i.id ORDER BY attempt DESC LIMIT 1) r ON true "
            "WHERE i.factory_id = %s ORDER BY COALESCE(r.queued_at, i.updated_at) DESC LIMIT 300", fid)

    def run_view(self, fid, rid):
        r = self.db.one(
            "SELECT r.id, r.state, r.attempt, r.trigger, r.repo, r.route, r.group_key, r.branch, r.box, r.reviewer_box, r.pr_number, r.pr_url, "
            "r.head_sha, r.rounds, r.cancel_requested, r.error, r.cost_usd, r.last_seq, r.queued_at, r.started_at, r.finished_at, r.share_token, "
            "i.key AS issue, i.summary, i.url AS issue_url FROM runs r JOIN issues i ON i.id = r.issue_id WHERE r.id = %s AND r.factory_id = %s",
            rid, fid)
        if r is None:
            raise Refused(404, "no_run", "no such run")
        if r["state"] == "queued":
            r["queue_position"] = self.db.one("SELECT count(*) AS n FROM runs WHERE state = 'queued' AND (queued_at, id) <= (%s, %s)",
                                              r["queued_at"], r["id"])["n"]
            blocker = self.db.one("SELECT id FROM runs WHERE factory_id = %s AND group_key = %s AND state = ANY(%s) LIMIT 1",
                                  fid, r["group_key"], list(LIVE))
            r["waiting_for"] = (f"run {blocker['id']}, which has this repository's VM" if blocker else "a free slot")
        return r

    def shared_run(self, token):
        """The run a share link names. The same answer for a token that was never one and one taken back."""
        r = self.db.one(
            "SELECT r.id, r.state, r.attempt, r.repo, r.branch, r.pr_number, r.rounds, r.error, r.cost_usd, r.queued_at, r.started_at, "
            "r.finished_at, i.key AS issue, i.summary, f.name AS factory FROM runs r JOIN issues i ON i.id = r.issue_id "
            "JOIN factories f ON f.id = r.factory_id WHERE r.share_token = %s", token) if sharemod.well_formed(token) else None
        if r is None:
            raise Refused(404, "no_share", "this link isn't shared: it was taken back, or was never a link")
        return r

    def health(self):
        out = {"ok": True, "commit": self.commit[:10] if self.commit else None, "jira_signup": self.oauth_app is not None}
        for name, fn in (("database", lambda: self.db.one("SELECT 1 AS ok")), ("sosad", self.sosa.health),
                         ("git", lambda: self.forge.healthy() or (_ for _ in ()).throw(OSError("not answering")))):
            try:
                got = fn()
                out[name] = "ok" if name != "sosad" else {"ok": True, "relay": bool(got.get("relay")), "vms_up": got.get("boxes_up")}
            except Exception as e:  # noqa: BLE001
                out[name], out["ok"] = f"down: {str(e)[:120]}", False
        return out


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "factory-hub"

    def log_message(self, *a):
        pass

    @property
    def hub(self):
        return self.server.hub

    def where(self):
        ip = self.client_address[0]
        return (self.headers.get("cf-connecting-ip") or ip) if ip in ("127.0.0.1", "::1") else ip

    def end_headers(self):
        self.send_header("x-robots-tag", "noindex, nofollow")
        self.send_header("x-content-type-options", "nosniff")
        super().end_headers()

    def reply(self, code, obj):
        data = dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.send_header("cache-control", "no-store")
        if self.close_connection:
            self.send_header("connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def raw_body(self):
        try:
            n = int(self.headers.get("content-length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > MAX_BODY:
            self.close_connection = True
            raise Refused(413, "too_big", "a body needs a content-length of at most 2 MB")
        self.took = True
        return self.rfile.read(n) if n else b""

    def body(self):
        raw = self.raw_body()
        try:
            d = json.loads(raw) if raw else {}
        except ValueError:
            raise Refused(400, "bad_json", "the body isn't JSON")
        if not isinstance(d, dict):
            raise Refused(400, "bad_json", "the body must be an object")
        return d

    def factory(self):
        auth = self.headers.get("authorization") or ""
        fac = self.hub.factory_by_token(auth[7:].strip() if auth.lower().startswith("bearer ") else None)
        if fac is None:
            raise Refused(401, "token", "this needs a factory's token: Authorization: Bearer ...")
        return fac

    def handle_one(self, method):
        self.took = False
        try:
            host = (self.headers.get("host") or "").split(":")[0].lower()
            if self.hub.apps.is_app_host(host):
                self.proxy(host)                # an app's name: nothing of the hub's own is served under it
            else:
                self.route(method)
        except Refused as e:
            self.reply(e.status, {"ok": False, "error": e.code, "message": e.message})
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except psycopg.Error as e:
            log(f"{method} {self.path}: database: {e}")
            self.close_connection = True
            self.reply(503, {"ok": False, "error": "database", "message": "the database isn't answering; try again"})
        except Exception as e:  # noqa: BLE001
            log(f"{method} {self.path}: {type(e).__name__}: {e}")
            self.close_connection = True
            self.reply(500, {"ok": False, "error": "internal", "message": "the hub hit an error"})
        if self.command not in ("GET", "HEAD") and not self.took:
            self.close_connection = True      # a body nobody read would be taken for the next request

    def do_GET(self):
        self.handle_one("GET")

    def do_HEAD(self):
        self.handle_one("GET")

    def do_POST(self):
        self.handle_one("POST")

    def do_PUT(self):
        self.handle_one("PUT")

    def do_DELETE(self):
        self.handle_one("DELETE")

    def do_PATCH(self):
        self.handle_one("PATCH")

    def do_OPTIONS(self):
        self.handle_one("OPTIONS")

    # -- an app's name: the request goes to its VM
    def page(self, code, text):
        data = (text + "\n").encode()
        self.send_response(code)
        self.send_header("content-type", "text/plain; charset=utf-8")
        self.send_header("content-length", str(len(data)))
        self.send_header("cache-control", "no-store")
        if self.close_connection:
            self.send_header("connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def proxy(self, host):
        """The request, as it came, to the app's port on this host; the answer streamed back. Bodies need a
        content-length; upgrades (WebSockets) are not carried."""
        app = self.hub.apps.lookup(host)
        if app is None:
            return self.page(404, "No app at this address.")
        if not app["upstream"] or not app["live_sha"]:
            return self.page(503, "This app has not been deployed yet. Its state is on the factory's page.")
        try:
            n = int(self.headers.get("content-length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > MAX_APP_BODY or "chunked" in (self.headers.get("transfer-encoding") or "").lower():
            self.close_connection = True
            return self.page(413, "A request body needs a content-length of at most 8 MB.")
        body = self.rfile.read(n) if n else None
        self.took = True
        up = urllib.parse.urlparse(app["upstream"])
        heads = {k: v for k, v in self.headers.items() if k.lower() not in HOP and not k.lower().startswith(("x-forwarded-", "cf-"))}
        heads.update({"Host": host, "X-Forwarded-Host": host, "X-Forwarded-Proto": "https", "X-Forwarded-For": self.where(), "Connection": "close"})
        c = http.client.HTTPConnection(up.hostname, up.port, timeout=120)
        try:
            try:
                c.request(self.command, self.path, body=body, headers=heads)
                r = c.getresponse()
            except (OSError, http.client.HTTPException):
                return self.page(502, "The app isn't answering. If it was just deployed, try again in a moment.")
            length = r.getheader("content-length")
            bodiless = self.command == "HEAD" or r.status in (204, 304) or r.status < 200
            self.send_response(r.status)
            for k, v in r.getheaders():
                if k.lower() not in HOP:
                    self.send_header(k, appsmod.strip_cookie_domain(v) if k.lower() == "set-cookie" else v)
            if length is not None:
                self.send_header("content-length", length)
            elif not bodiless:                  # no length: the body ends when the connection does
                self.send_header("connection", "close")
                self.close_connection = True
            self.end_headers()
            while not bodiless:
                chunk = r.read1(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                if length is None:
                    self.wfile.flush()
        except (OSError, http.client.HTTPException):
            self.close_connection = True
        finally:
            c.close()

    def redirect(self, location):
        self.send_response(302)
        self.send_header("location", location)
        self.send_header("cache-control", "no-store")
        self.send_header("content-length", "0")
        if self.close_connection:
            self.send_header("connection", "close")
        self.end_headers()

    def jira_callback(self, qs):
        """The browser coming back from Atlassian's consent. Nothing secret is logged or shown."""
        hub, db = self.hub, self.hub.db
        app = hub.oauth_app
        if app is None:
            return self.reply(404, {"error": "no_oauth"})
        one = lambda k: (qs.get(k) or [""])[0]  # noqa: E731
        fid = jiraoauth.read_state(app["client_secret"], one("state"), time.time())
        if fid is None:
            return self.page(400, "This link to connect Jira has expired or isn't ours. Start again from the factory's page.")
        if one("error"):
            why = (one("error_description") or one("error"))[:200]
            return self.page(400, f"Jira was not connected: {why}")
        if not one("code"):
            return self.page(400, "Jira was not connected: Atlassian sent no code.")
        redirect_uri = hub.public + "/oauth/jira/callback"
        signup, made = fid == SIGNUP, None
        try:
            now = int(time.time())
            tk = jiraoauth.tokens(jiraoauth.exchange(app, one("code"), redirect_uri), now)
            res = jiraoauth.resources(tk["access_token"]) or []
            if not res:
                return self.page(400, "Jira was not connected: the consent covered no Jira site.")
            who = (jiraoauth.me(tk["access_token"]) or {}).get("account_id")
            if not isinstance(who, str) or not who:
                raise KeyError("account_id")
            if signup:
                row = db.one("SELECT id, name, jira #>> '{oauth,account_id}' AS owner FROM factories WHERE jira #>> '{oauth,cloud_id}' = %s LIMIT 1", str(res[0]["id"]))
                what = welcomemod.choice(row is not None, row and row["owner"], who)
                site = res[0].get("url") or "this Jira site"
                if what == "403":
                    return self.page(403, f"A factory is already connected to {site} by someone else. Ask them for its key.")
                if what == "409":
                    return self.page(409, f'A factory is already connected to {site}, from before signing in with Jira existed. Open it with its key once and press "Turn on sign-in with Jira".')
                if what == "signin":       # the tokens of this consent are dropped; nothing about the connection changes, no sign-up is counted
                    code = hub.welcome.put({"token": hub.make_session(row["id"]), "name": row["name"], "kind": "session"}, time.time())
                    return self.redirect(hub.public + "/#welcome=" + code)
                no = self.signup_gate(res[0])
                if no:
                    return self.page(*no)
                try:
                    made = hub.new_factory(welcomemod.factory_name(res[0]), self.where())
                except Refused as e:
                    return self.page(502, e.message if hasattr(e, "message") else str(e))
                with hub.signup_lock:
                    hub.signups_by.setdefault(self.where(), []).append(time.time())
                    hub.signups.append(time.time())
                fid = made["id"]
            with db.tx():
                row = db.one("SELECT jira FROM factories WHERE id = %s FOR UPDATE", fid)
                if row is None:
                    return self.page(400, "This link to connect Jira has expired or isn't ours. Start again from the factory's page.")
                j = row["jira"] or {}
                j["oauth"] = {"cloud_id": res[0]["id"], "account_id": who, "site": res[0]["url"], "access_token": tk["access_token"],
                              "refresh_token": tk["refresh_token"], "expires_at": tk["expires_at"], "connected_at": now, "error": None}
                db.q("UPDATE factories SET jira = %s WHERE id = %s", J(j), fid)
        except jiraoauth.OAuthError as e:
            return self.not_stored(made, f"Jira was not connected: {e.text[:200]}")
        except (KeyError, TypeError, IndexError):
            return self.not_stored(made, "Jira was not connected: Atlassian's answer was not what we expected.")
        try:
            jiraconn.upkeep(db, app, fid, hub.webhook_url(fid))
        except Exception as e:  # noqa: BLE001
            log(f"factory {fid}: webhook after connecting: {type(e).__name__}: {e}")
        if signup:
            code = hub.welcome.put({"token": made["token"], "name": made["name"], "kind": "key"}, time.time())
            return self.redirect(hub.public + "/#welcome=" + code)
        return self.redirect(hub.public + "/")

    def not_stored(self, made, text):
        """The connection was not stored. If a factory was already made, the person still gets its key."""
        if made is None:
            return self.page(400, text)
        log(f"factory {made['id']}: made, but the Jira connection was not stored")
        code = self.hub.welcome.put({"token": made["token"], "name": made["name"], "kind": "key"}, time.time())
        return self.redirect(self.hub.public + "/#welcome=" + code)

    def signup_gate(self, resource):
        """None if a factory may be made for this Jira site now, else (status, text). Writes nothing."""
        hub = self.hub
        taken = hub.db.one("SELECT 1 AS x FROM factories WHERE jira #>> '{oauth,cloud_id}' = %s LIMIT 1", str(resource["id"]))
        now = time.time()
        with hub.signup_lock:
            mine, hub.signups = hub.signups_by.get(self.where(), []), hub.signups
            hub.signups_by[self.where()] = welcomemod.allow(mine, now, 3, 3600)[1]
            hub.signups = welcomemod.allow(hub.signups, now, 20, 86400)[1]
            return welcomemod.refusal((resource.get("url") or "this Jira site") if taken else None, mine, hub.signups, now)

    def route(self, method):
        url = urllib.parse.urlparse(self.path)
        path, qs = url.path.rstrip("/") or "/", urllib.parse.parse_qs(url.query)
        hub, db = self.hub, self.hub.db
        p = path.split("/")[1:]
        if method == "GET" and path in STATIC:
            return self.static(path)
        if path == "/health":
            h = hub.health()
            return self.reply(200 if h["ok"] else 503, h)
        # -- webhooks: no token; the signature is the authentication
        if method == "POST" and len(p) == 3 and p[:2] == ["hooks", "jira"]:
            raw = self.raw_body()
            fac = db.one("SELECT * FROM factories WHERE id = %s", p[2])
            if fac is None:
                raise Refused(404, "no_factory", "no such factory")
            code, out = intake.handle(db, fac, {k.lower(): v for k, v in self.headers.items()}, raw, hub.oauth_app)
            return self.reply(code, out)
        # -- a shared run: no factory token; the link's token names one run and reads only that
        if method == "GET" and len(p) in (3, 4) and p[:2] == ["v1", "shared"] and (len(p) == 3 or p[3] == "stream"):
            run = hub.shared_run(p[2])
            if len(p) == 3:
                return self.reply(200, sharemod.public(run))
            last = self.headers.get("last-event-id") or ""
            return self.run_stream(run["id"], int(last) if last.isdigit() else self.num(qs, "after"))
        if path == "/v1/factories" and method == "POST":
            b = self.body()
            return self.reply(201, {"ok": True, **hub.make_factory(b.get("name"), b.get("invite"), self.where())})
        if path == "/v1/welcome" and method == "POST":
            got = hub.welcome.take(self.body().get("code"), time.time())
            if got is None:
                return self.reply(404, {"ok": False, "error": "welcome", "message": "that sign-up link has been used or has expired"})
            return self.reply(200, {"ok": True, "token": got["token"], "name": got["name"], "kind": got.get("kind", "key")})
        if method == "GET" and path == "/oauth/jira/start":
            app = hub.oauth_app
            if app is None:
                return self.page(404, "Signing up with Jira isn't set up on this factory host.")
            return self.redirect(jiraoauth.authorize_url(app["client_id"], hub.public + "/oauth/jira/callback",
                                                         jiraoauth.make_state(app["client_secret"], SIGNUP, time.time())))
        if method == "GET" and path == "/oauth/jira/callback":
            return self.jira_callback(qs)
        if not path.startswith("/v1/"):
            raise Refused(404, "no_route", f"no route {method} {path}")
        fac = self.factory()
        if path == "/v1/session" and method == "DELETE":
            auth = self.headers.get("authorization") or ""
            tok = auth[7:].strip()
            if tok.startswith("fcs_"):
                hub.end_session(tok)
            return self.reply(200, {"ok": True})
        fid = fac["id"]
        if p == ["v1", "factory"] and method == "GET":
            return self.reply(200, hub.factory_view(fac))
        if p == ["v1", "factory", "jira", "oauth"] and method in ("POST", "DELETE"):
            if method == "DELETE":
                try:
                    wid = (((fac["jira"] or {}).get("oauth") or {}).get("webhook") or {}).get("id")
                    if wid is not None and hub.oauth_app is not None:
                        j = jiraconn.fresh(db, hub.oauth_app, fid)
                        if j:
                            jiraoauth.unregister(jiramod.GATEWAY + j["oauth"]["cloud_id"], j["oauth"]["access_token"], [wid])
                except Exception as e:  # noqa: BLE001
                    log(f"factory {fid}: couldn't unregister the webhook while disconnecting: {type(e).__name__}: {e}")
                db.q("UPDATE factories SET jira = COALESCE(jira, '{}'::jsonb) - 'oauth' WHERE id = %s", fid)
                return self.reply(200, {"ok": True})
            if hub.oauth_app is None:
                return self.reply(404, {"error": "no_oauth"})
            state = jiraoauth.make_state(hub.oauth_app["client_secret"], fid, time.time())
            return self.reply(200, {"ok": True, "url": jiraoauth.authorize_url(hub.oauth_app["client_id"], hub.public + "/oauth/jira/callback", state)})
        if p == ["v1", "factory", "jira"] and method == "PUT":
            b = self.body()
            only_done = "done_transition" in b and not any(k in b for k in ("site", "email", "token", "cloud_id"))
            if only_done:
                if b.get("done_transition"):
                    db.q("UPDATE factories SET jira = jsonb_set(COALESCE(jira, '{}'::jsonb), '{done_transition}', %s::jsonb) WHERE id = %s",
                         J(str(b["done_transition"]).strip()), fid)
                else:
                    db.q("UPDATE factories SET jira = COALESCE(jira, '{}'::jsonb) - 'done_transition' WHERE id = %s", fid)
                return self.reply(200, {"ok": True, "as": None})
            j = {k: str(b[k]).strip() for k in ("site", "email", "token", "done_transition") if b.get(k)}
            if j.get("site") and not re.match(r"^https://[a-z0-9.-]+\.atlassian\.net/?$", j["site"]):
                raise Refused(400, "site", "the site is https://<yours>.atlassian.net")
            who = None
            if j:
                if not (j.get("site") and j.get("email") and j.get("token")):
                    raise Refused(400, "jira", "the site, the account's email and an API token, all three")
                try:                                              # asked once, now, so a wrong token isn't found out at a merge
                    if j["email"].lower().endswith(jiramod.SERVICE_ACCOUNT):
                        j["cloud_id"] = jiramod.cloud_id(j["site"])
                    who = jiramod.Client(j).call("GET", "/rest/api/2/myself").get("displayName")
                except Exception as e:  # noqa: BLE001
                    raise Refused(400, "jira", f"Jira refused that email and token ({str(e)[:120]})")
            db.q("UPDATE factories SET jira = (COALESCE(jira, '{}'::jsonb) - 'site' - 'email' - 'token' - 'cloud_id' - 'done_transition') || %s::jsonb WHERE id = %s",
                 J(j), fid)
            return self.reply(200, {"ok": True, "as": who})
        if p == ["v1", "repos"] and method == "POST":
            return self.reply(201, {"ok": True, "repo": hub.make_repo(fac, self.body())})
        if p == ["v1", "apps"] and method == "GET":
            return self.reply(200, {"apps": db.q(
                "SELECT repo, host, 'https://' || host AS url, kind, auto, state, want_sha, live_sha, error, dns, deployed_at FROM apps WHERE factory_id = %s ORDER BY repo", fid)})
        if len(p) == 4 and p[:2] == ["v1", "apps"] and p[3] == "deploy" and method == "POST":
            self.took = True
            repo = urllib.parse.unquote(p[2])
            if db.one("SELECT 1 FROM apps WHERE factory_id = %s AND repo = %s", fid, repo) is None:
                raise Refused(404, "no_app", "no served app for that repository")
            try:
                return self.reply(202, {"ok": True, "want_sha": hub.apps.want_head(fid, repo)})
            except forgemod.ForgeError as e:
                raise Refused(502, "forge", str(e))
        if p == ["v1", "policy"] and method == "GET":
            return self.reply(200, {"policy": fac["policy"], "version": fac["policy_version"],
                                    "versions": db.q("SELECT version, author, at FROM policy_versions WHERE factory_id = %s ORDER BY version DESC LIMIT 50", fid)})
        if p == ["v1", "policy"] and method == "PUT":
            clean, problems = policymod.validate(self.body(), [r["name"] for r in db.q("SELECT name FROM repos WHERE factory_id = %s", fid)])
            if problems:
                return self.reply(400, {"ok": False, "error": "policy", "message": "the policy was refused", "problems": problems})
            new = intake.set_policy(db, fid, clean, "owner")
            return self.reply(200, {"ok": True, "version": new["policy_version"], "started": intake.reroute(db, new)})
        if p == ["v1", "chat"] and method == "GET":
            return self.reply(200, {"lines": hub.chat.lines(fid, self.num(qs, "after")), "busy": fid in hub.chat.busy})
        if p == ["v1", "chat"] and method == "POST":
            text = str(self.body().get("text") or "").strip()[:8000]
            if not text:
                raise Refused(400, "empty", "say something")
            if fid in hub.chat.busy:
                raise Refused(409, "busy", "the orchestrator is still answering")
            return self.ndjson(lambda send: hub.chat.say(fac, text, send))
        if p == ["v1", "issues"] and method == "GET":
            return self.reply(200, {"issues": hub.issues(fid)})
        if len(p) >= 3 and p[:2] == ["v1", "issues"]:
            issue = db.one("SELECT * FROM issues WHERE factory_id = %s AND key = %s", fid, urllib.parse.unquote(p[2]))
            if issue is None:
                raise Refused(404, "no_issue", "no such issue")
            if len(p) == 3 and method == "GET":
                runs = db.q("SELECT id, attempt, state, trigger, repo, rounds, pr_number, error, cost_usd, queued_at, started_at, finished_at "
                            "FROM runs WHERE issue_id = %s ORDER BY attempt DESC", issue["id"])
                return self.reply(200, {"issue": issue, "runs": runs})
            if len(p) == 4 and p[3] == "runs" and method == "POST":
                self.took = True
                placed = policymod.route(fac["policy"], issue)
                if placed is None:                # no route fits: the orchestrator is asked, and its answer starts the run
                    if not intake.want_dispatch(db, issue["id"]):
                        raise Refused(409, "live", "this issue already has a run under way")
                    return self.reply(202, {"ok": True, "run": None, "asked": "orchestrator"})
                rid = intake.create_run(db, fac, issue, placed, "api")
                if rid is None:
                    raise Refused(409, "live", "this issue already has a run under way")
                return self.reply(201, {"ok": True, "run": rid})
        if len(p) >= 3 and p[:2] == ["v1", "runs"] and p[2].isdigit():
            rid = int(p[2])
            if len(p) == 3 and method == "GET":
                return self.reply(200, hub.run_view(fid, rid))
            if len(p) == 4 and p[3] == "cancel" and method == "POST":
                self.took = True
                hub.run_view(fid, rid)
                got = intake.request_cancel(db, fid, run_id=rid)
                return self.reply(202, {"ok": True, "requested": bool(got)})
            if len(p) == 4 and p[3] == "share" and method in ("POST", "DELETE"):
                self.took = True
                hub.run_view(fid, rid)
                if method == "DELETE":
                    db.q("UPDATE runs SET share_token = NULL WHERE id = %s AND factory_id = %s", rid, fid)
                    return self.reply(200, {"ok": True, "token": None})
                # asked twice, the link stays the one already given out
                tok = db.one("UPDATE runs SET share_token = COALESCE(share_token, %s) WHERE id = %s AND factory_id = %s RETURNING share_token",
                             sharemod.new_token(), rid, fid)["share_token"]
                return self.reply(200, {"ok": True, "token": tok, "url": f"{hub.public}/#share={tok}"})
            if len(p) == 4 and p[3] == "events" and method == "GET":
                hub.run_view(fid, rid)
                rows = db.q("SELECT seq, at, kind, data FROM run_events WHERE run_id = %s AND seq > %s ORDER BY seq LIMIT 1000", rid, self.num(qs, "after"))
                return self.reply(200, {"events": rows, "next": rows[-1]["seq"] if rows else self.num(qs, "after")})
            if len(p) == 4 and p[3] == "stream" and method == "GET":
                hub.run_view(fid, rid)
                last = self.headers.get("last-event-id") or ""
                return self.run_stream(rid, int(last) if last.isdigit() else self.num(qs, "after"))
        if p == ["v1", "stream"] and method == "GET":
            return self.board_stream(fid)
        if p == ["v1", "deliveries"] and method == "GET":
            return self.reply(200, {"deliveries": db.q(
                "SELECT id, received_at, event, outcome, detail, body->'issue'->>'key' AS issue FROM deliveries WHERE factory_id = %s "
                "ORDER BY id DESC LIMIT 50", fid)})
        raise Refused(404, "no_route", f"no route {method} {path}")

    @staticmethod
    def num(qs, name):
        v = (qs.get(name) or ["0"])[0]
        return int(v) if v.isdigit() else 0

    # -- streams
    def begin_stream(self, ctype):
        self.send_response(200)
        self.send_header("content-type", ctype)
        self.send_header("cache-control", "no-store")
        self.send_header("x-accel-buffering", "no")
        self.send_header("connection", "close")
        self.end_headers()
        self.close_connection = True

    def ndjson(self, fn):
        self.begin_stream("application/x-ndjson")
        lock, last, over = threading.Lock(), [time.time()], threading.Event()

        def send(ev):
            with lock:
                try:
                    self.wfile.write((dumps(ev) + "\n").encode())
                    self.wfile.flush()
                except OSError:
                    pass                      # the page went away; the turn goes on and the chat keeps what it does
                last[0] = time.time()

        def beat():                           # a proxy in front (Cloudflare: 100 s) cuts a stream that says nothing
            while not over.wait(5):
                if time.time() - last[0] >= 20:
                    send({"type": "ping"})
        threading.Thread(target=beat, daemon=True).start()
        try:
            fn(send)
        finally:
            over.set()

    def sse(self, event, data, eid=None):
        self.wfile.write(((f"id: {eid}\n" if eid is not None else "") + f"event: {event}\ndata: {dumps(data)}\n\n").encode())

    def run_stream(self, rid, last):
        """The run's trace past `last`, then each new event as it is written, until the run is over and read."""
        db, bus, key = self.hub.db, self.hub.bus, ("run", rid)
        self.begin_stream("text/event-stream")
        try:
            while True:
                seen = bus.version(key)
                rows = db.q("SELECT seq, at, kind, data FROM run_events WHERE run_id = %s AND seq > %s ORDER BY seq LIMIT 500", rid, last)
                for r in rows:
                    self.sse(r["kind"], {"seq": r["seq"], "at": r["at"], **r["data"]}, r["seq"])
                    last = r["seq"]
                if rows:
                    self.wfile.flush()
                    continue
                run = db.one("SELECT state, last_seq FROM runs WHERE id = %s", rid)
                if run is None or (run["state"] in TERMINAL and run["last_seq"] <= last):
                    self.sse("end", {"state": run["state"] if run else "gone"})
                    self.wfile.flush()
                    return
                if bus.wait(key, seen, 15) == seen:
                    self.wfile.write(b": tick\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def board_stream(self, fid):
        bus, key = self.hub.bus, ("board", fid)
        self.begin_stream("text/event-stream")
        try:
            self.sse("hello", {})
            self.wfile.flush()
            seen = bus.version(key)
            while True:
                now = bus.wait(key, seen, 15)
                if now == seen:
                    self.wfile.write(b": tick\n\n")
                else:
                    seen = now
                    self.sse("board", {"type": "board"})
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def static(self, path):
        name, ctype = STATIC[path]
        try:
            with open(os.path.join(WEB, name), "rb") as f:
                data = f.read()
        except OSError:
            raise Refused(404, "no_file", f"no {name}")
        self.send_response(200)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(data)))
        self.send_header("cache-control", "no-store")
        if name.endswith(".html"):
            self.send_header("content-security-policy", CSP)
            self.send_header("referrer-policy", "no-referrer")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128


def serve(cfg):
    hub = Hub(cfg)
    host, _, port = cfg["hub"]["listen"].rpartition(":")
    srv = Server((host or "127.0.0.1", int(port)), Handler)
    srv.hub = hub
    hub.start()
    log(f"factory hub on http://{cfg['hub']['listen']} (public {hub.public}); this hub is {hub.engine.me}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0
