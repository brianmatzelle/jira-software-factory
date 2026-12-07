"""selfdeploy.py: the factory's own repository, deployed onto the hub that runs it.

A factory can hold this repository like any other (`factory self FACTORY`): tickets change it, the reviewer
approves, the hub merges on the git VM. What is different is where a merge goes. An app's merge goes into a VM
with no network and no credential; this one becomes the hub, a process on the host that holds the database's
DSN and the forge's admin token. So it is not the hub that deploys it. This is a second process
(`factory self-deploy`, factory-selfdeploy.service) that outlives the hub's restart and can put the old commit
back:

    1. the row: `apps` has one row of kind 'self'. want_sha is the commit that should run, live_sha the one that
       does. A merge sets want_sha when the row's `auto` is on, once the ticket has been told of the merge (engine.finish); otherwise the owner asks from the page;
    2. fetch the base branch from the git VM into the host's checkout. Only a fast-forward is taken: a checkout
       with uncommitted changes, or with commits the forge doesn't have, is left alone and the row says why;
    3. test the commit in a worktree of its own, with the hub's Python: the unit tests, and an import of the hub;
    4. wait (up to five minutes) for runs under way to finish, so a restart interrupts as little as it can;
    5. fast-forward the checkout; `factory up` when stacks/ or factory.yaml changed; restart the hub;
    6. GET /health must say ok three times in a row, and then a smoke check must pass: /health names the commit
       the hub was started on (the new one, not the old code still running), / is a non-empty HTML page, every
       script and stylesheet that page refers to loads, /privacy answers, and GET /v1/apps answers JSON without
       a 5xx. If any of it fails (the check is repeated once after 2 s), the checkout goes back to the commit
       before, the hub is restarted on it, and the row is `failed` with the reason;
    7. push the commit to the checkout's mirror remote (factory.yaml, self.mirror), and exit so systemd starts
       this process again on the new code.

What it cannot undo: a change to the schema (migrations here only add), and whatever a bad commit did while it
ran. units/ are not installed by it (deploy/setup.sh does that).
"""
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

from . import config, jira, jiraconn, pending as pendingmod

HUB_UNIT = os.environ.get("FACTORY_HUB_UNIT", "factory-hub.service")
QUIET_S = 300
CRASH_LIMIT = 3
LIVE = ("provisioning", "coding", "reviewing", "merging")


class Failed(Exception):
    """This commit is not going to be deployed as things stand. The row says why; asking again tries again."""


def log(msg):
    print(time.strftime("%F %T ") + msg, flush=True)


def tail(text, n=500):
    return " ".join((text or "").split())[-n:]


def needs_up(paths):
    """Changed files that mean the host must be made to match again (`factory up`)."""
    return any(p == "factory.yaml" or p.startswith("stacks/") for p in paths)


def git_env(user, token):
    """git reaches the git VM as the hub's account, with the token in the environment and not in a URL or argv."""
    basic = base64.b64encode(f"{user}:{token}".encode()).decode()
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.extraHeader", "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}"}


def git(*args, env=None, cwd=None, check=True, timeout=300):
    r = subprocess.run(["git", *args], cwd=cwd or config.REPO, env=env, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise Failed(f"git {args[0]}: {tail(r.stderr or r.stdout, 300)}")
    return r.stdout.strip()


def ancestor(a, b):
    return subprocess.run(["git", "merge-base", "--is-ancestor", a, b], cwd=config.REPO, capture_output=True).returncode == 0


def parse_log(out):
    """`git log --reverse --format=%H%x00%B%x00%x00` -> [{"sha", "message"}], oldest first."""
    commits = []
    for part in (out or "").split("\x00\x00"):
        sha, sep, msg = part.strip("\n").partition("\x00")
        sha = sha.strip()
        if sha and sep:
            commits.append({"sha": sha, "message": msg.strip()})
    return commits


def crash_looping(baseline, now, limit=CRASH_LIMIT):
    """systemd restarted the hub `limit` or more times since the baseline. False when either count is unknown."""
    return baseline is not None and now is not None and now - baseline >= limit


def last_words(text, unit):
    """The last line of the hub's own log: not empty, not systemd's lines about the unit. None when nothing is left."""
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if not line or line.startswith(unit) or line.startswith(("Started ", "Stopped ", "Stopping ")) \
                or "Scheduled restart job" in line:
            continue
        return line[:200]
    return None


class _Refs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.found = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        v = a.get("src") if tag == "script" else a.get("href") if tag == "link" else None
        if v and v.strip():
            v = v.strip()
            if not v.lower().startswith(("http:", "https:", "//", "data:", "#")) and v not in self.found:
                self.found.append(v)


def local_refs(html):
    """The local script src and link href values of a page, in order, once each."""
    p = _Refs()
    p.feed(html or "")
    p.close()
    return p.found


def smoke(fetch, sha):
    """What a hub that is healthy must also do. fetch(path) -> (status, content_type, body). None, or the first thing wrong."""
    pre = f"the hub is up on {sha[:10]} but "
    status, _, body = fetch("/health")
    try:
        commit = json.loads(body).get("commit") if status == 200 else None
    except (ValueError, AttributeError):
        commit = None
    if commit and commit != sha[:10]:
        return f"the hub answers as {commit}, not {sha[:10]}: it did not restart on the new code"
    status, ctype, body = fetch("/")
    if status != 200:
        return f"{pre}GET / answered {status}"
    if "text/html" not in (ctype or "").lower():
        return f"{pre}GET / answered {ctype or 'no content type'}, not text/html"
    if not body:
        return f"{pre}GET / answered an empty page"
    for ref in local_refs(body.decode("utf-8", "replace")):
        path = ref if ref.startswith("/") else "/" + ref.split("?")[0].split("#")[0]
        status, _, data = fetch(path)
        if status != 200:
            return f"{pre}GET {path} answered {status}"
        if not data:
            return f"{pre}GET {path} answered an empty body"
    status, _, _ = fetch("/privacy")
    if status != 200:
        return f"{pre}GET /privacy answered {status}"
    status, _, body = fetch("/v1/apps")
    if status == 0 or status >= 500:
        return f"{pre}GET /v1/apps answered {status}"
    try:
        json.loads(body)
    except ValueError:
        return f"{pre}GET /v1/apps answered {status} with a body that is not JSON"
    return None


class Self:
    def __init__(self, cfg):
        from . import db as dbmod, forge as forgemod
        dsn, fj = config.read_secret(cfg, "dsn"), config.read_secret(cfg, "forge.json")
        if not dsn or not fj:
            raise SystemExit("the hub's home has no DSN or forge token yet: run `factory up` first")
        self.cfg, self.db = cfg, dbmod.DB(dsn, size=2)
        self.db.migrate()
        self.admin, token = json.loads(fj)["admin"], json.loads(fj)["token"]
        self.forge = forgemod.Forge(config.forge_url(cfg), token)
        self.env = git_env(self.admin, token)
        self.oauth_app = jiraconn.read_oauth_app(cfg)
        self.mirror = str((cfg.get("self") or {}).get("mirror") or "")

    def remote(self, path):
        return f"{config.forge_url(self.cfg)}/{path}.git"

    # ------------------------------------------------------------------ the loop
    def forever(self):
        log(f"watching for a commit of the factory's own to deploy onto {config.REPO}")
        while True:
            try:
                app = self.db.one("SELECT * FROM apps WHERE kind = 'self' AND want_sha IS NOT NULL "
                                  "AND want_sha IS DISTINCT FROM live_sha AND state <> 'failed'")
                if app is not None and self.one(app):
                    return 0                # the code under this process changed: systemd starts it again
            except Exception as e:  # noqa: BLE001  the database is away; the row waits
                log(f"{type(e).__name__}: {e}")
            time.sleep(4)

    def one(self, app):
        """-> True when the checkout moved to app['want_sha'] and the hub runs it."""
        fid, repo, sha = app["factory_id"], app["repo"], app["want_sha"]
        try:
            moved = self.deploy(app)
        except (Failed, OSError, subprocess.SubprocessError) as e:
            log(f"{sha[:10]} was not deployed: {e}")
            self.db.q("UPDATE apps SET error = %s, tries = tries + 1, state = CASE WHEN want_sha = %s THEN 'failed' ELSE state END "
                      "WHERE factory_id = %s AND repo = %s", str(e)[:600], sha, fid, repo)
            self.db.q("SELECT pg_notify('board', %s)", fid)
            url = f"https://{app['host']}"
            self.tell(app, f"deploy-failed:{sha[:12]}",
                      jira.text_deploy_failed(url, sha, str(e)[:600], self.cfg["hub"]["public_url"]))
            return False
        self.db.q("UPDATE apps SET live_sha = %s, deployed_at = now(), error = NULL, tries = 0, "
                  "state = CASE WHEN want_sha = %s THEN 'live' ELSE 'deploying' END WHERE factory_id = %s AND repo = %s", sha, sha, fid, repo)
        self.db.q("SELECT pg_notify('board', %s)", fid)
        log(f"{sha[:10]} is what the hub runs")
        if moved:
            self.push_mirror(sha, app["base"])
        if moved:
            self.tell(app, f"deployed:{sha[:12]}", jira.text_deployed(f"https://{app['host']}", sha))
        return moved

    # ------------------------------------------------------------------ telling the tickets
    def tickets(self, app):
        """The tickets in this deploy ([{"key", "run", ...}]), from the host's checkout. [] (and a log line) on any failure."""
        try:
            out = git("log", "--reverse", "--format=%H%x00%B%x00%x00", f"{app['live_sha']}..{app['want_sha']}")
            runs = self.db.q(
                "SELECT DISTINCT ON (i.key) i.key, r.id AS run, r.pr_number, r.pr_url, i.url AS issue_url FROM runs r JOIN issues i ON i.id = r.issue_id "
                "WHERE r.factory_id = %s AND r.repo = %s AND r.state = 'merged' AND r.pr_number IS NOT NULL ORDER BY i.key, r.id DESC",
                app["factory_id"], app["repo"])
            return pendingmod.pending(parse_log(out), runs)["tickets"]
        except Exception as e:  # noqa: BLE001  the wanted commit may never have been fetched: nobody to tell
            log(f"no tickets to tell for {str(app.get('want_sha'))[:10]}: {type(e).__name__}: {e}")
            return []

    def jira_client(self, fid):
        row = self.db.one("SELECT jira FROM factories WHERE id = %s", fid)
        conf = (row or {}).get("jira") or {}
        if conf.get("oauth"):
            conf = jiraconn.fresh(self.db, self.oauth_app, fid) or {}
        return jira.Client(conf)

    def tell(self, app, step, text):
        """Each ticket of the deploy is told once (per step). Never raises."""
        try:
            for t in self.tickets(app):
                jira.say(self.db, lambda: self.jira_client(app["factory_id"]), t["run"], t["key"], step, text, log=log)
        except Exception as e:  # noqa: BLE001
            log(f"telling the tickets: {type(e).__name__}: {e}")

    # ------------------------------------------------------------------ one commit
    def deploy(self, app):
        sha = app["want_sha"]
        r = self.db.one("SELECT forge_path, base FROM repos WHERE factory_id = %s AND name = %s", app["factory_id"], app["repo"])
        if r is None:
            raise Failed(f"no repository named {app['repo']!r}")
        app["base"] = r["base"]
        prev = git("rev-parse", "HEAD")
        if sha == prev:
            return False
        if git("status", "--porcelain", "--untracked-files=no"):
            raise Failed(f"the host's checkout ({config.REPO}) has uncommitted changes; commit or drop them, then deploy again")
        git("fetch", "--quiet", self.remote(r["forge_path"]), f"+refs/heads/{r['base']}:refs/remotes/forge/{r['base']}", env=self.env)
        if git("cat-file", "-t", sha, check=False) != "commit" or not ancestor(sha, f"refs/remotes/forge/{r['base']}"):
            raise Failed(f"{sha[:10]} is not a commit on {r['base']} of {r['forge_path']}")
        if not ancestor(prev, sha):
            raise Failed(f"the host's checkout is at {prev[:10]}, which {r['base']} on the git VM does not contain; "
                         f"push it there (as {self.admin}) or reset the checkout, then deploy again")
        self.test(sha)
        self.quiet()
        changed = git("diff", "--name-only", prev, sha).splitlines()
        log(f"moving {prev[:10]} -> {sha[:10]} ({len(changed)} file(s))")
        git("merge", "--ff-only", "--quiet", sha)
        try:
            if needs_up(changed):
                self.up()
            self.restart()
            why = self.healthy(sha)
            if why:
                raise Failed(why)
        except (Failed, OSError, subprocess.SubprocessError) as e:
            git("reset", "--hard", "--quiet", prev)
            try:
                if needs_up(changed):
                    self.up()
                self.restart()
                back = self.healthy(prev, words=False) is None
            except (Failed, OSError, subprocess.SubprocessError):
                back = False
            raise Failed(f"{e}; the checkout is back on {prev[:10]} and the hub " + ("is healthy" if back else "is NOT healthy: it needs a person"))
        return True

    def test(self, sha):
        """The commit's unit tests and an import of everything the hub loads, in a worktree, before the checkout moves."""
        tmp = tempfile.mkdtemp(prefix="factory-self-")
        wt = os.path.join(tmp, "src")
        git("worktree", "add", "--detach", "--quiet", wt, sha)
        try:
            for what, cmd in (("its unit tests failed", [sys.executable, "-m", "unittest", "discover", "-s", "tests"]),
                              ("the hub can't be imported", [sys.executable, "-c", "import factory.hub, factory.selfdeploy, factory.cli, factory.up"])):
                r = subprocess.run(cmd, cwd=wt, capture_output=True, text=True, timeout=600)
                if r.returncode:
                    raise Failed(f"{sha[:10]}: {what}: {tail(r.stderr or r.stdout)}")
        finally:
            git("worktree", "remove", "--force", wt, check=False)
            shutil.rmtree(tmp, ignore_errors=True)

    def quiet(self):
        """Runs under way finish first, for up to five minutes. A restart loses none of them (their leases lapse
        and the new hub adopts them), but it does cut an agent's turn off from its trace for a minute."""
        until = time.time() + QUIET_S
        while time.time() < until and self.db.one("SELECT 1 FROM runs WHERE state = ANY(%s) LIMIT 1", list(LIVE)):
            time.sleep(3)

    def up(self):
        r = subprocess.run([os.path.join(config.REPO, "bin", "factory"), "up"], capture_output=True, text=True, timeout=3600)
        if r.returncode:
            raise Failed(f"`factory up` failed: {tail(r.stdout + r.stderr)}")

    def restart(self):
        r = subprocess.run(["systemctl", "--user", "restart", HUB_UNIT], capture_output=True, text=True, timeout=120)
        if r.returncode:
            raise Failed(f"systemctl restart {HUB_UNIT}: {tail(r.stderr, 300)}")

    def restarts(self):
        """systemd's count of automatic restarts of the hub's unit, or None when it can't be read. Never raises."""
        try:
            r = subprocess.run(["systemctl", "--user", "show", HUB_UNIT, "-p", "NRestarts", "--value"],
                               capture_output=True, text=True, timeout=10)
            return int(r.stdout.strip()) if r.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, ValueError):
            return None

    def hub_said(self):
        """The last line the hub logged, or None (journalctl missing or failing, or nothing but systemd's lines)."""
        try:
            r = subprocess.run(["journalctl", "--user", "-u", HUB_UNIT, "-n", "30", "--no-pager", "-o", "cat"],
                               capture_output=True, text=True, timeout=10)
            return last_words(r.stdout, HUB_UNIT) if r.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            return None

    def healthy(self, sha, within=90, words=True):
        """Three ok answers in a row from the hub's own /health (it checks the database, sosad and the git VM), then the smoke check.
        -> None when healthy, else why not. A hub systemd has restarted CRASH_LIMIT times is given up on early."""
        url, good, start = f"http://{self.cfg['hub']['listen']}/health", 0, time.time()
        baseline = self.restarts()
        while True:
            try:
                with urllib.request.urlopen(url, timeout=5) as r:
                    good = good + 1 if json.load(r).get("ok") else 0
            except (OSError, ValueError):
                good = 0
            if good >= 3:
                return self.smoked(sha)
            now = self.restarts()
            if crash_looping(baseline, now):
                why = f"the hub kept crashing on {sha[:10]} ({now - baseline} restarts in {int(time.time() - start)} s)"
                break
            if time.time() >= start + within:
                why = f"the hub did not answer /health as ok within {within} s of restarting on {sha[:10]}"
                break
            time.sleep(2)
        said = self.hub_said() if words else None
        return f"{why}: {said}" if said else why

    def fetch(self, path):
        """GET a path of the hub -> (status, content_type, body). (0, "", b"") when the connection fails."""
        try:
            with urllib.request.urlopen(f"http://{self.cfg['hub']['listen']}{path}", timeout=10) as r:
                return r.status, r.headers.get("Content-Type", ""), r.read()
        except urllib.error.HTTPError as e:
            try:
                return e.code, e.headers.get("Content-Type", ""), e.read()
            except OSError:
                return e.code, "", b""
        except (OSError, ValueError):
            return 0, "", b""

    def smoked(self, sha):
        """The smoke check; a miss is looked at once more after 2 s. -> None or the reason."""
        why = smoke(self.fetch, sha)
        if why:
            time.sleep(2)
            why = smoke(self.fetch, sha)
        return why

    def push_mirror(self, sha, base):
        if not self.mirror or self.mirror not in git("remote", check=False).split():
            return
        r = subprocess.run(["git", "push", "--quiet", self.mirror, f"{sha}:refs/heads/{base}"], cwd=config.REPO,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, capture_output=True, text=True, timeout=120)
        log(f"mirror {self.mirror}: " + ("pushed" if r.returncode == 0 else f"not pushed ({tail(r.stderr, 200)})"))

    # ------------------------------------------------------------------ `factory self FACTORY`
    def adopt(self, fid, name, auto):
        """This checkout becomes a repository of a factory, and the hub its served app. Safe to run again."""
        from . import forge as forgemod
        from .db import J  # noqa: F401
        fac = self.db.one("SELECT id, name, forge FROM factories WHERE id = %s", fid)
        if fac is None:
            have = ", ".join(f"{f['id']} ({f['name']})" for f in self.db.q("SELECT id, name FROM factories ORDER BY created_at"))
            print(f"factory: no factory with the id {fid!r} (there are: {have or 'none'})", file=sys.stderr)
            return 2
        other = self.db.one("SELECT factory_id, repo FROM apps WHERE kind = 'self'")
        if other and (other["factory_id"], other["repo"]) != (fid, name):
            print(f"factory: this hub's code is already the repository {other['repo']} of {other['factory_id']}", file=sys.stderr)
            return 2
        fg = fac["forge"]
        org, head = fg["org"], git("rev-parse", "HEAD")
        path, desc = f"{org}/{name}", "The software factory itself: the hub this factory runs on."
        if self.db.one("SELECT 1 FROM repos WHERE factory_id = %s AND name = %s", fid, name) is None:
            try:
                self.forge.call("POST", f"/orgs/{org}/repos", {"name": name, "description": desc, "private": True,
                                                               "auto_init": False, "default_branch": "main"})
            except forgemod.ForgeError as e:
                if e.status != 409:
                    raise
            for u in (fg["dev"]["user"], fg["rev"]["user"]):
                self.forge.call("PUT", f"/repos/{path}/collaborators/{u}", {"permission": "write"})
            git("push", "--quiet", self.remote(path), "HEAD:refs/heads/main", env=self.env)
            self.forge.protect(path, "main", self.admin, pushers=(self.admin,))
            self.db.q("INSERT INTO repos (factory_id, name, forge_path, description, base) VALUES (%s, %s, %s, %s, 'main')", fid, name, path, desc)
            print(f"{path}: pushed {head[:10]} to the git VM; main is protected (the hub's account merges and may push)")
        host = urllib.parse.urlparse(self.cfg["hub"]["public_url"]).hostname
        self.db.q("INSERT INTO apps (factory_id, repo, host, box, kind, auto, want_sha, live_sha, state, dns, deployed_at) "
                  "VALUES (%s, %s, %s, 'host', 'self', %s, %s, %s, 'live', 'ok', now()) "
                  "ON CONFLICT (factory_id, repo) DO UPDATE SET auto = EXCLUDED.auto", fid, name, host, auto, head, head)
        self.db.q("SELECT pg_notify('board', %s)", fid)
        print(f"{name} is a repository of {fac['name']} ({fid}), served at https://{host} by this hub.\n"
              + ("A merge to main is deployed here by itself." if auto else "A merge to main waits for 'Deploy' on the factory's page.")
              + "\nThe deployer is factory-selfdeploy.service (deploy/setup.sh installs it; enable it once).")
        return 0


def serve(cfg):
    return Self(cfg).forever()


def adopt(cfg, fid, name, auto):
    return Self(cfg).adopt(fid, name, auto)
