"""apps.py: web apps, served. A repository made from a web template gets an address and a VM of its own, and
every merge to its base branch is deployed there.

Like a run, an app is a row, and this is what makes the world match it. `want_sha` is the commit that should be
live and `live_sha` the one that is; whenever they differ the deployer:

    1. makes sure the app's VM exists and is running (fac-app: no network, no credentials);
    2. fetches that commit from the git VM as an archive and unpacks it in the VM under /srv/releases/<sha>;
    3. asks the VM's keeper to load it: the new version starts beside the live one, and takes over only when
       GET /healthz answers. If it never does, the live one stays and the row says why;
    4. asks it for /healthz itself, through the address requests will come by, and writes `live_sha`.

Every step looks at what is already true, so a hub that dies part way is picked up by whoever next finds the
row's lease lapsed. Requests reach an app through the hub: one DNS record per app points its name at the
factory's tunnel, and the hub passes anything for that name to the VM's port (hub.py, `proxy`).

One row may be of kind 'self': the hub's own repository. Nothing here touches it; selfdeploy.py deploys it.

The contract a repository keeps to be served is in its template's README: `sh run` listens on $PORT,
GET /healthz answers 200, `sh test` passes, and nothing is fetched from the network.
"""
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request

from . import config, forge as forgemod, sosa as sosamod
from .pending import pending  # noqa: F401  (also importable without PyYAML from factory.pending)

TEMPLATES = os.path.join(config.REPO, "templates")
MAX_ARCHIVE = 2_500_000          # bytes of .tar.gz: it goes into the VM through one exec
SHA = re.compile(r"^[0-9a-f]{7,64}$")
PORT = "8080"


class DeployFailed(Exception):
    """This commit can't be served (no `run`, or it never became healthy). Trying it again would not help."""


def log(msg):
    print(time.strftime("%F %T ") + msg, flush=True)


def templates():
    """templates/<name>/: template.json says what it is; every other file is what a new repository starts with."""
    out = {}
    for name in sorted(os.listdir(TEMPLATES)) if os.path.isdir(TEMPLATES) else []:
        d = os.path.join(TEMPLATES, name)
        try:
            with open(os.path.join(d, "template.json")) as f:
                meta = json.load(f)
        except (OSError, ValueError):
            continue
        files = {}
        for root, dirs, fns in os.walk(d):
            dirs[:] = [x for x in dirs if x != "__pycache__"]
            for fn in fns:
                rel = os.path.relpath(os.path.join(root, fn), d)
                if rel != "template.json":
                    with open(os.path.join(root, fn), encoding="utf-8") as f:
                        files[rel] = f.read()
        out[name] = {"name": name, "description": str(meta.get("description") or ""), "app": bool(meta.get("app")), "files": files}
    return out


def fill(text, name, description):
    return text.replace("@NAME@", name).replace("@DESCRIPTION@", description or f"The {name} app.")


def host_for(repo, fid, domain):
    """<repo>-<factory>.<domain>, one DNS label deep. A name with characters a label can't hold gets a short
    hash so two repositories never share an address."""
    label = re.sub(r"[^a-z0-9]+", "-", repo.lower()).strip("-") or "app"
    if label != repo:
        label += "-" + hashlib.sha1(repo.encode()).hexdigest()[:4]
    return f"{label[:62 - len(fid)].rstrip('-')}-{fid}.{domain}"


def box_for(repo, fid):
    return f"a-{fid}-" + hashlib.sha1(repo.encode()).hexdigest()[:10]


def strip_cookie_domain(v):
    """An app's cookies are for its own name only: it shares a parent domain with other sites."""
    return "; ".join(p for p in (x.strip() for x in v.split(";")) if p and not p.lower().startswith("domain="))


class Apps:
    def __init__(self, cfg, db, sosa, forge):
        self.cfg, self.db, self.sosa, self.forge = cfg, db, sosa, forge
        self.a = cfg.get("apps") or {}
        self.domain = str(self.a.get("domain") or "").lower().strip(".")
        self.hub_host = (urllib.parse.urlparse(cfg["hub"]["public_url"]).hostname or "").lower()
        self.git_host = (urllib.parse.urlparse(cfg["services"]["git"].get("public_url") or "").hostname or "").lower()
        self.enabled = bool(self.a.get("stack") and self.domain)
        self.me = f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(3)}"
        self.poked, self.checked = threading.Event(), 0
        self.cache, self.under_way, self.mu = {}, set(), threading.Lock()

    # ------------------------------------------------------------------ what the hub asks
    def is_app_host(self, host):
        return bool(self.domain) and host.endswith("." + self.domain) and host not in (self.hub_host, self.git_host)

    def lookup(self, host):
        """The app at this name, for the proxy. Read from the table at most every two seconds per name."""
        at, row = self.cache.get(host, (0, None))
        if time.time() - at > 2:
            row = self.db.one("SELECT host, repo, upstream, live_sha, state FROM apps WHERE host = %s", host)
            if len(self.cache) > 2000:
                self.cache.clear()
            self.cache[host] = (time.time(), row)
        return row

    def create(self, fid, repo):
        """A repository becomes an app: its row, its DNS record, and its first deploy asked for."""
        host = host_for(repo, fid, self.domain)
        self.db.q("INSERT INTO apps (factory_id, repo, host, box) VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                  fid, repo, host, box_for(repo, fid))
        threading.Thread(target=self.dns, args=(fid, repo, host), daemon=True).start()
        try:
            self.want_head(fid, repo)
        except forgemod.ForgeError as e:
            log(f"app {fid}/{repo}: its first deploy wasn't asked for ({e})")
        return f"https://{host}"

    def want_head(self, fid, repo):
        """The repository's base branch, as it stands on the git VM, is what should be live. -> its commit.
        Asking again for a commit whose deploy failed tries it again."""
        r = self.db.one("SELECT forge_path, base FROM repos WHERE factory_id = %s AND name = %s", fid, repo)
        if r is None:
            raise forgemod.ForgeError(404, f"no repository named {repo!r}")
        sha = self.forge.head(r["forge_path"], r["base"])
        self.db.q("UPDATE apps SET want_sha = %s, tries = 0, error = NULL, "
                  "state = CASE WHEN live_sha = %s THEN 'live' ELSE 'deploying' END WHERE factory_id = %s AND repo = %s", sha, sha, fid, repo)
        self.db.q("SELECT pg_notify('apps', ''), pg_notify('board', %s)", fid)
        return sha

    # ------------------------------------------------------------------ the deployer
    def start(self):
        if self.enabled:
            threading.Thread(target=self.forever, daemon=True, name="apps").start()

    def poke(self):
        self.poked.set()

    def forever(self):
        while True:
            try:
                rows = self.db.q(
                    "UPDATE apps SET lease_owner = %s, lease_expires = now() + interval '10 minutes' "
                    "WHERE kind = 'vm' AND want_sha IS NOT NULL AND want_sha IS DISTINCT FROM live_sha AND state <> 'failed' "
                    "AND (lease_expires IS NULL OR lease_expires < now()) RETURNING *", self.me)
                for app in rows:
                    threading.Thread(target=self.one, args=(app,), daemon=True, name=f"deploy-{app['box']}").start()
                if time.time() - self.checked > 30:
                    self.checked = time.time()
                    self.check()
            except Exception as e:  # noqa: BLE001  the database or the daemon is away; the rows wait
                log(f"apps: {type(e).__name__}: {e}")
                time.sleep(3)
            self.poked.wait(3)
            self.poked.clear()

    def one(self, app):
        fid, repo, sha = app["factory_id"], app["repo"], app["want_sha"]
        try:
            upstream = self.deploy(app)
            # another merge may have landed meanwhile: this commit is live, and the newer one is next
            self.db.q("UPDATE apps SET live_sha = %s, upstream = %s, deployed_at = now(), error = NULL, tries = 0, lease_owner = NULL, "
                      "lease_expires = NULL, state = CASE WHEN want_sha = %s THEN 'live' ELSE 'deploying' END "
                      "WHERE factory_id = %s AND repo = %s", sha, upstream, sha, fid, repo)
            log(f"app {fid}/{repo}: {sha[:10]} is live at {app['host']}")
        except Exception as e:  # noqa: BLE001
            final = isinstance(e, DeployFailed) or app["tries"] + 1 >= 3 or not isinstance(e, (sosamod.SosaError, forgemod.ForgeError, OSError))
            log(f"app {fid}/{repo}: deploying {sha[:10]}: {type(e).__name__}: {e}" + ("" if final else "; again in 20 s"))
            self.db.q("UPDATE apps SET tries = tries + 1, error = %s, state = CASE WHEN %s AND want_sha = %s THEN 'failed' ELSE state END, "
                      "lease_owner = NULL, lease_expires = CASE WHEN %s THEN NULL ELSE now() + interval '20 seconds' END "
                      "WHERE factory_id = %s AND repo = %s", str(e)[:600], final, sha, final, fid, repo)
        self.db.q("SELECT pg_notify('board', %s)", fid)
        self.poke()

    def deploy(self, app):
        """Steps 1 to 4 above, for app['want_sha']. -> the address the VM's port is at on this host."""
        box, sha = app["box"], app["want_sha"]
        if not SHA.match(sha or ""):
            raise DeployFailed(f"{sha!r} is not a commit")
        path = self.db.one("SELECT forge_path FROM repos WHERE factory_id = %s AND name = %s", app["factory_id"], app["repo"])["forge_path"]
        b = self.sosa.box(box)
        if b is None:
            a = self.a
            b = self.sosa.create(box, a["stack"], mem=a.get("mem"), cpus=a.get("cpus"), disk=a.get("disk"), idle=0, owner=app["factory_id"])
        elif not b.get("running"):
            b = self.sosa.start(box)
        upstream = ((b.get("preview") or {}).get(PORT) or ((self.sosa.box(box) or {}).get("preview") or {}).get(PORT))
        if not upstream:
            raise sosamod.SosaError(500, f"{box} has no port on this host")
        tar = self.forge.archive(path, sha)
        if len(tar) > MAX_ARCHIVE:
            raise DeployFailed(f"the repository is {len(tar) // 1000} kB as an archive; an app's limit is {MAX_ARCHIVE // 1000} kB")
        try:
            self.sosa.sh(box, f"""set -e
d=/srv/releases/{sha}
rm -rf "$d.new"; mkdir -p "$d.new"
base64 -d | tar -xz -C "$d.new" --strip-components=1
[ -f "$d.new/run" ] || {{ rm -rf "$d.new"; echo "no run file at the repository's root" >&2; exit 3; }}
rm -rf "$d"; mv "$d.new" "$d"
cat /srv/releases/want > /srv/releases/prev 2>/dev/null || : > /srv/releases/prev
echo {sha} > /srv/releases/want
""", user="sosa", stdin=base64.b64encode(tar).decode(), timeout=120)
        except sosamod.SosaError as e:
            if "rc 3" in str(e):
                raise DeployFailed("the repository has no `run` file at its root, so there is nothing to start")
            raise
        r = self.sosa.exec(box, ["/opt/sosa/bin/sosa-app", "load"], timeout=300)
        if r.get("rc") != 0 or not self.healthy(upstream):
            # the keeper left the live version serving; make a restart of it start that one too
            self.sosa.sh(box, f'cd /srv/releases; if [ -s prev ]; then cp prev want; else rm -f want; fi; rm -rf "{sha}"', user="sosa", timeout=60)
            tail = " ".join(((r.get("stdout") or "") + (r.get("stderr") or "")).split())[-300:]
            raise DeployFailed(f"{sha[:10]} did not come up healthy (GET /healthz on $PORT must answer 200): {tail}")
        self.sosa.sh(box, f'cd /srv/releases && for d in */; do [ "$d" = "{sha}/" ] || rm -rf "$d"; done', user="sosa", timeout=60)
        return upstream

    @staticmethod
    def healthy(upstream, tries=5):
        for i in range(tries):
            try:
                with urllib.request.urlopen(upstream + "/healthz", timeout=5) as r:
                    if r.status == 200:
                        return True
            except OSError:
                pass
            time.sleep(1)
        return False

    def check(self):
        """Apps that should be up: a VM that stopped is started, one that is gone is deployed again, and a DNS
        record that wasn't made is tried again (three times in all)."""
        for app in self.db.q("SELECT * FROM apps WHERE kind = 'vm' AND live_sha IS NOT NULL AND lease_owner IS NULL"):
            try:
                b = self.sosa.box(app["box"])
                if b is None:
                    self.db.q("UPDATE apps SET live_sha = NULL, state = 'deploying' WHERE factory_id = %s AND repo = %s", app["factory_id"], app["repo"])
                elif not b.get("running"):
                    log(f"app {app['factory_id']}/{app['repo']}: its VM had stopped; starting it")
                    self.sosa.start(app["box"])
            except sosamod.SosaError as e:
                log(f"app {app['factory_id']}/{app['repo']}: {e}")
        for app in self.db.q("SELECT factory_id, repo, host FROM apps WHERE kind = 'vm' AND dns IS DISTINCT FROM 'ok' AND dns_tries BETWEEN 1 AND 2"):
            self.dns(app["factory_id"], app["repo"], app["host"])

    # ------------------------------------------------------------------ its name
    def dns(self, fid, repo, host):
        """One CNAME, host -> the factory's tunnel, made by cloudflared with the tunnel's own config. A name that
        already has a record is left alone and reported: nothing is overwritten."""
        conf = self.a.get("cloudflared_config")
        if not conf:
            return
        with self.mu:
            if host in self.under_way:
                return
            self.under_way.add(host)
        try:
            conf = config.expand(conf)
            with open(conf) as f:
                tunnel = next((ln.split(":", 1)[1].strip() for ln in f if ln.startswith("tunnel:")), None)
            exe = shutil.which("cloudflared") or "/usr/local/bin/cloudflared"
            if not tunnel:
                raise OSError(f"{conf} names no tunnel")
            r = subprocess.run([exe, "tunnel", "--config", conf, "route", "dns", tunnel, host], capture_output=True, text=True, timeout=90)
            said = " ".join((r.stderr + r.stdout).split())[-300:]
            got = "ok" if r.returncode == 0 else said or f"cloudflared exited {r.returncode}"
        except (OSError, subprocess.SubprocessError) as e:
            got = str(e)[:300]
        finally:
            with self.mu:
                self.under_way.discard(host)
        log(f"app {fid}/{repo}: DNS for {host}: {got}")
        self.db.q("UPDATE apps SET dns = %s, dns_tries = dns_tries + 1 WHERE factory_id = %s AND repo = %s", got, fid, repo)
        self.db.q("SELECT pg_notify('board', %s)", fid)
