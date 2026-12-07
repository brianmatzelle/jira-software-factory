"""engine.py: runs, from `queued` to over. The scheduler, the leases, and the steps of a run.

    queued -> provisioning -> coding -> reviewing -> merging -> merged
                                 ^          |
                                 +----------+   the reviewer requested changes (or the merge conflicted)
    any of them -> failed | cancelled

A run is a row; this is what moves it. Nothing here is remembered between steps except in that row and the run's
events, so every step can be run again from the top: each one looks at what is already true (the VM exists, the
branch is pushed, the merge request is open, the reviewer's verdict on this commit is in) and does only the rest.
That is the whole recovery story. A hub that dies stops renewing its runs' leases; a minute later the scheduler
(this one restarted, or another) adopts them and runs the current step again. A VM that dies takes only what was
done since the last checkpoint: while the programmer's turn runs, its working tree is pushed to the run's branch
every `limits.checkpoint_s` seconds (checkpoint.py), and the VM made in its place starts from that.

Capacity: at most `capacity.runs` runs are under way. The rest stay `queued` in Postgres, in order, and one is
claimed whenever a slot frees. Runs with the same group key (one VM per repository, say) go one at a time.
"""
import contextlib
import hashlib
import json
import os
import re
import secrets
import socket
import threading
import time
import traceback

import psycopg

from . import checkpoint, config, forge as forgemod, jira, jiraconn, sosa as sosamod
from .db import LIVE, TERMINAL
from .sosa import q

FORGE_IN_BOX = "http://127.0.0.1:3000"
OURS = re.compile(r"no token yet|sosa token|relay|api[ _-]?key|authentication|credit balance|out of credits|billing|budget|"
                  r"permission_error|not_found_error|subscription", re.I)


class Fatal(Exception):
    """This run cannot go on; trying the step again would not help."""


def gate_script(head):
    """The script the merge gate runs in the reviewer's VM: a fresh copy of the repository at `head`, then its ./test.
    Exits 111 when there is no executable test file; a 111 from the tests themselves is mapped to 1."""
    return f"""rm -rf /tmp/gate
git clone -q /srv/work /tmp/gate || exit 1
git -C /tmp/gate checkout -q --detach {q(head)} || exit 1
[ -f /tmp/gate/test ] && [ -x /tmp/gate/test ] || exit 111
cd /tmp/gate
./test 2>&1
rc=$?
[ "$rc" = 111 ] && rc=1
exit $rc
"""


def gate_outcome(rc, out):
    """("none" | "green" | "red", the last 3000 characters of the output)"""
    tail = (out or "")[-3000:]
    if rc == 111:
        return "none", tail
    return ("green" if rc == 0 else "red"), tail


def coding_prompt(run, ticket):
    """What the programmer is told, from the run's feedback; None when there is none."""
    fb = run["feedback"]
    if fb and fb.get("kind") == "conflict":
        return (f"Merge request !{run['pr_number']} can't be merged: it conflicts with {run['base']}, which moved while you worked. "
                f"Run `git fetch origin` and `git rebase origin/{run['base']}`, resolve the conflicts keeping both sides' intent, "
                f"run the tests, and say what you resolved. The ticket, for reference:\n\n{ticket}")
    if fb and fb.get("kind") == "tests":
        return (f"The reviewer approved merge request !{run['pr_number']}, but the factory ran the repository's tests (`./test` at its root) "
                f"on your last commit and they fail, so it was not merged. The end of the output:\n\n{fb.get('output') or ''}\n\n"
                f"Fix it, run `./test` yourself until it passes, commit, and end with your summary. The ticket, for reference:\n\n{ticket}")
    if fb:
        inline = "\n".join(f"- {c['path']}:{c.get('line') or '?'}: {c['body']}" for c in fb.get("comments") or [])
        return (f"The reviewer requested changes on merge request !{run['pr_number']} (round {run['rounds']}).\n\n"
                f"Their review:\n{fb.get('body') or '(no message)'}\n\n" + (f"Inline comments:\n{inline}\n\n" if inline else "")
                + "Address every point, in code or with a reason. Commit, run the tests, and answer on the merge request with "
                  "`mr comment -m ...` saying what you did about each. Then end with your summary.")
    return None


class Cancelled(Exception):
    pass


def log(msg):
    print(time.strftime("%F %T ") + msg, flush=True)


class Engine:
    def __init__(self, cfg, db, sosa, forge, apps=None, oauth_app=None):
        self.cfg, self.db, self.sosa, self.forge, self.apps = cfg, db, sosa, forge, apps
        self.oauth_app = oauth_app
        self.me = f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(3)}"
        self.lease = int(cfg["limits"]["lease_s"])
        self.drivers = {}            # run id -> thread
        self.turns = {}              # run id -> the box whose turn is under way (what a cancel stops)
        self.wakes = {}              # run id -> Event: a driver that is waiting is woken by a cancel
        self.mu = threading.Lock()
        self.poked = threading.Event()
        self.swept = 0

    # ------------------------------------------------------------------ the scheduler
    def start(self):
        threading.Thread(target=self.schedule_forever, daemon=True, name="scheduler").start()
        threading.Thread(target=self.heartbeat_forever, daemon=True, name="leases").start()

    def poke(self):
        self.poked.set()

    def schedule_forever(self):
        while True:
            try:
                self.adopt()
                self.claim()
                self.tell_queued()
                if time.time() - self.swept > 60:
                    self.swept = time.time()
                    self.sweep()
            except Exception as e:  # noqa: BLE001  the database or the daemon is away; the rows wait
                log(f"scheduler: {type(e).__name__}: {e}")
                time.sleep(3)
            self.poked.wait(2)
            self.poked.clear()

    def heartbeat_forever(self):
        while True:
            time.sleep(max(2, self.lease // 3))
            with self.mu:
                mine = [r for r, t in self.drivers.items() if t.is_alive()]
            if not mine:
                continue
            try:
                # only runs whose driver thread is alive: a driver that died must not keep its run
                self.db.q("UPDATE runs SET lease_expires = now() + make_interval(secs => %s) WHERE lease_owner = %s AND id = ANY(%s)",
                          self.lease, self.me, mine)
            except Exception as e:  # noqa: BLE001
                log(f"leases: {type(e).__name__}: {e}")

    def adopt(self):
        """Runs under way that nobody is driving: their hub died, or its driver did."""
        rows = self.db.q("UPDATE runs SET lease_owner = %s, lease_expires = now() + make_interval(secs => %s) "
                         "WHERE state = ANY(%s) AND (lease_expires IS NULL OR lease_expires < now()) RETURNING id, state",
                         self.me, self.lease, list(LIVE))
        for r in rows:
            self.db.emit(r["id"], "status", {"text": f"picked up again at {r['state']}: the hub driving this run stopped"})
            self.spawn(r["id"])

    def claim(self):
        """Queued runs into free slots, oldest first, never two of one group at once. One at a time under an
        advisory lock, so several hubs claiming at once still respect the capacity."""
        cap = int(self.cfg["capacity"]["runs"])
        while True:
            with self.db.tx():
                self.db.q("SELECT pg_advisory_xact_lock(74210)")
                if self.db.one("SELECT count(*) AS n FROM runs WHERE state = ANY(%s)", list(LIVE))["n"] >= cap:
                    return
                row = self.db.one(
                    "SELECT id FROM runs r WHERE state = 'queued' AND NOT cancel_requested AND NOT EXISTS ("
                    "  SELECT 1 FROM runs a WHERE a.factory_id = r.factory_id AND a.group_key = r.group_key AND a.state = ANY(%s)) "
                    "ORDER BY queued_at, id LIMIT 1 FOR UPDATE SKIP LOCKED", list(LIVE))
                if row is None:
                    return
                self.db.q("UPDATE runs SET state = 'provisioning', started_at = now(), lease_owner = %s, "
                          "lease_expires = now() + make_interval(secs => %s) WHERE id = %s", self.me, self.lease, row["id"])
                self.db.emit(row["id"], "state", {"state": "provisioning"})
            self.spawn(row["id"])

    def sweep(self):
        """VMs of runs that are over and should be gone: a hub that died between ending a run and deleting its VMs."""
        names = {b.get("name") for b in self.sosa.boxes().get("boxes") or []}
        for r in self.db.q("SELECT id, box, reviewer_box, group_key FROM runs WHERE state = ANY(%s) AND finished_at > now() - interval '2 days'",
                           list(TERMINAL)):
            for b in ((r["box"] if r["group_key"].startswith("ticket:") else None), r["reviewer_box"]):
                if b and b in names:
                    log(f"run {r['id']}: sweeping {b}")
                    self.sosa.delete(b)
                    names.discard(b)

    def spawn(self, rid):
        with self.mu:
            t = self.drivers.get(rid)
            if t and t.is_alive():
                return
            self.wakes[rid] = threading.Event()
            t = self.drivers[rid] = threading.Thread(target=self.drive, args=(rid,), daemon=True, name=f"run-{rid}")
        t.start()

    def on_cancel(self, rid):
        """Told by Postgres (NOTIFY run_ctl) that a run's cancel flag was set: stop its turn, wake its driver."""
        box = self.turns.get(rid)
        ev = self.wakes.get(rid)
        if ev:
            ev.set()
        if box:
            try:
                self.sosa.cancel(box)
            except sosamod.SosaError as e:
                log(f"run {rid}: cancel in {box}: {e}")

    # ------------------------------------------------------------------ one run
    def load(self, rid):
        return self.db.one(
            "SELECT r.*, i.key AS issue_key, i.summary, i.description, i.url AS issue_url, i.labels, i.components, "
            "f.forge AS f_forge, f.jira AS f_jira, f.policy AS f_policy, p.forge_path, p.base "
            "FROM runs r JOIN issues i ON i.id = r.issue_id JOIN factories f ON f.id = r.factory_id "
            "LEFT JOIN repos p ON p.factory_id = r.factory_id AND p.name = r.repo WHERE r.id = %s", rid)

    def drive(self, rid):
        try:
            while True:
                run = self.load(rid)
                if run is None or run["state"] not in LIVE or run["lease_owner"] != self.me:
                    return
                if run["cancel_requested"]:
                    return self.finish(run, "cancelled", None)
                try:
                    nxt, cols = getattr(self, "step_" + run["state"])(run)
                except Cancelled:
                    continue
                except Fatal as e:
                    return self.finish(run, "failed", str(e))
                except (sosamod.SosaError, forgemod.ForgeError, OSError) as e:
                    tries = run["step_tries"] + 1
                    most = int(self.cfg["limits"]["step_retries"])
                    if tries > most:
                        return self.finish(run, "failed", f"{run['state']} failed {tries} times; the last: {e}")
                    wait = min(60, 5 * 2 ** (tries - 1))
                    self.db.q("UPDATE runs SET step_tries = %s WHERE id = %s", tries, rid)
                    self.db.emit(rid, "error", {"text": str(e)[:600], "retry_in_s": wait, "try": tries, "of": most + 1})
                    self.wakes[rid].wait(wait)
                    continue
                if nxt in TERMINAL:
                    return self.finish(run, nxt, None, **cols)
                if not self.db.move(rid, nxt, frm=run["state"], owner=self.me, step_tries=0, **cols):
                    return                      # the lease went to another hub, or the row moved under us
        except psycopg.Error as e:
            log(f"run {rid}: the database: {e}; the run waits for its lease to be picked up")
        except Exception as e:  # noqa: BLE001  a bug here must not wedge the run: its lease lapses and it is tried again
            log(f"run {rid}: {type(e).__name__}: {e}\n{traceback.format_exc()}")
            try:
                self.db.q("UPDATE runs SET step_tries = step_tries + 1 WHERE id = %s", rid)
                run = self.load(rid)
                if run and run["state"] in LIVE and run["step_tries"] > int(self.cfg["limits"]["step_retries"]) + 1:
                    self.finish(run, "failed", f"the hub hit an error it didn't expect at {run['state']}: {type(e).__name__}: {e}")
            except Exception:  # noqa: BLE001
                pass
        finally:
            with self.mu:
                self.drivers.pop(rid, None)
                self.wakes.pop(rid, None)
            self.poke()

    def finish(self, run, state, error, **cols):
        """A run ends. What it wrote is pushed first, so the branch on the git VM is the workspace as it stood;
        then the row says so; then its VMs go."""
        rid = run["id"]
        if state != "merged" and run["box"]:
            try:
                if (self.sosa.box(run["box"]) or {}).get("running"):
                    self.push(run, run["box"], note="as the run ended")
                    self.db.emit(rid, "status", {"text": f"the work so far is on the branch {run['branch']}"})
            except Exception as e:  # noqa: BLE001  best effort: the VM may be the thing that broke
                self.db.emit(rid, "status", {"text": f"the work so far could not be pushed ({str(e)[:200]})"})
        if error:
            cols["error"] = error[:2000]
        if not self.db.move(rid, state, owner=self.me, **cols):
            return
        log(f"run {rid} ({run['issue_key']}): {state}" + (f": {error}" if error else ""))
        for b in ((run["box"] if run["group_key"].startswith("ticket:") else None), run["reviewer_box"]):
            if b:
                try:
                    self.sosa.delete(b)
                except Exception as e:  # noqa: BLE001  the sweep gets it
                    log(f"run {rid}: deleting {b}: {e}")
        done = self.load(rid)
        self.link_jira(done, f"Software factory: run {rid} ({state})", resolved=state == "merged")
        self.tell_jira(done)
        if state == "merged":
            # Last, so the hub's restart cannot cut off the ticket's move to Done. If this hub dies in the second or two
            # between the run becoming merged and here, the deploy is never asked for; the factory's page shows the merged
            # tickets the running commit lacks, with "Deploy" to put them live.
            self.deploy_self(done)

    def jira_conf(self, run):
        """The factory's jira settings to write back with: fresh OAuth tokens when it has an OAuth connection."""
        conf = run["f_jira"] or {}
        if conf.get("oauth"):
            return jiraconn.fresh(self.db, self.oauth_app, run["factory_id"]) or {}
        return conf

    def jira_client(self, run):
        return jira.Client(self.jira_conf(run))

    def link_jira(self, run, title, resolved=False):
        """The ticket's remote link to this run's trace; best effort, and the same globalId updates it in place."""
        rid, key = run["id"], run["issue_key"]
        try:
            c = self.jira_client(run)
            if not c.ok:
                return
            c.link(key, jira.run_url(self.cfg["hub"]["public_url"], rid), title, jira.link_global_id(run["factory_id"], key), resolved=resolved)
            text = f"Jira ticket {key} links to this run's live trace"
            if not self.db.one("SELECT 1 AS x FROM run_events WHERE run_id = %s AND kind = 'status' AND data->>'text' = %s", rid, text):
                self.db.emit(rid, "status", {"text": text})
        except Exception as e:  # noqa: BLE001  the run doesn't depend on Jira
            self.db.emit(rid, "status", {"text": f"Jira wasn't given the link ({str(e)[:200]})"})

    def say_jira(self, run, step, text):
        """A comment on the run's ticket, at most once per (run, step); the event is the mark. Never raises."""
        jira.say(self.db, lambda: self.jira_client(run), run["id"], run["issue_key"], step, text, log=log)

    def trace_url(self, run):
        return jira.run_url(self.cfg["hub"]["public_url"], run["id"])

    def mr_text(self, run, number=None):
        return jira.mr_text(number or run["pr_number"], run["repo"], self.cfg["services"]["git"].get("public_url"), run["pr_url"])

    def tell_queued(self):
        """Runs still waiting for a slot are told to their ticket once."""
        rows = self.db.q("SELECT id FROM runs r WHERE state = 'queued' AND NOT cancel_requested AND NOT EXISTS ("
                         "SELECT 1 FROM run_events e WHERE e.run_id = r.id AND e.kind = 'jira' AND e.data->>'step' = 'queued') "
                         "ORDER BY queued_at, id")
        for r in rows or []:
            try:
                run = self.load(r["id"])
                if run is not None:
                    self.say_jira(run, "queued", jira.text_queued(run["id"], run["repo"], self.trace_url(run)))
            except Exception as e:  # noqa: BLE001  one bad run doesn't stop the others
                log(f"run {r['id']}: tell_queued: {type(e).__name__}: {e}")

    def tell_jira(self, run):
        try:
            conf = self.jira_conf(run)
            c = jira.Client(conf)
            if not c.ok:
                return
            # the merge request (its page on the forge needs the factory's sign-in) and the run's trace
            mr = self.mr_text(run) if run["pr_number"] else None
            where = f"{self.cfg['hub']['public_url']}/ (run {run['id']})"
            if run["state"] == "merged":
                app = self.db.one("SELECT host FROM apps WHERE factory_id = %s AND repo = %s AND live_sha IS NOT NULL", run["factory_id"], run["repo"])
                c.comment(run["issue_key"], f"The factory merged this: {mr}, after {run['rounds']} round(s) of requested changes."
                          + (f" The app is at https://{app['host']}" if app else "") + f" Trace: {where}")
                want = conf.get("done_transition")
                went = c.transition(run["issue_key"], want)
                self.db.emit(run["id"], "status", {"text": f"{run['issue_key']} is now {went} in Jira" if went else
                             f"Jira has no move to {want or 'a done status'} from where {run['issue_key']} is; it was left there"})
            else:
                c.comment(run["issue_key"], f"The factory's run ended {run['state']}"
                          + (f": {run['error']}" if run["error"] else ".") + (f" The work is in {mr}." if mr else "") + f" Trace: {where}")
        except Exception as e:  # noqa: BLE001  the run's outcome doesn't depend on Jira hearing of it
            self.db.emit(run["id"], "status", {"text": f"Jira wasn't told ({str(e)[:200]})"})

    # ------------------------------------------------------------------ VMs
    def box_name(self, run, role):
        fid = run["factory_id"]
        if role == "reviewer":
            return f"v-{fid}-r{run['id']}"
        if run["group_key"].startswith("ticket:"):
            return f"p-{fid}-r{run['id']}"
        return f"p-{fid}-" + hashlib.sha1(run["group_key"].encode()).hexdigest()[:10]

    def ensure_box(self, run, name, role):
        a = self.cfg["agents"][role]
        b = self.sosa.box(name)
        if b is None:
            self.db.emit(run["id"], "status", {"text": f"making the {role}'s VM {name} ({a['mem']}, {a['cpus']} vcpu)"})
            shared = role == "programmer" and not run["group_key"].startswith("ticket:")
            self.sosa.create(name, a["stack"], mem=a["mem"], cpus=a["cpus"], disk=a["disk"],
                             idle=int(a.get("idle") or 0) if shared else 0, owner=run["factory_id"])
        elif not b.get("running"):
            self.db.emit(run["id"], "status", {"text": f"waking the {role}'s VM {name}"})
            self.sosa.start(name)

    def ctx(self, run, role):
        return {"forge": FORGE_IN_BOX, "repo": run["forge_path"], "base": run["base"], "branch": run["branch"],
                "pr": run["pr_number"], "role": role, "run": run["id"],
                "issue": {"key": run["issue_key"], "summary": run["summary"], "description": run["description"],
                          "url": run["issue_url"], "labels": run["labels"], "components": run["components"]}}

    def prepare(self, run, box, role):
        """The run's context, the bot's credentials and the repository at the right commit, in the box."""
        bot = (run["f_forge"] or {}).get("dev" if role == "programmer" else "rev") or {}
        if not bot.get("token") or not run["forge_path"]:
            raise Fatal(f"the factory has no repository named {run['repo']!r} on the git VM")
        self.sosa.put(box, "/srv/factory/ctx.json", json.dumps(self.ctx(run, role), indent=1), "0644", "root")
        self.sosa.put(box, "/srv/factory/token", bot["token"], "0600", "sosa")
        url = f"{FORGE_IN_BOX}/{run['forge_path']}.git"
        head = (f'if git rev-parse -q --verify "refs/remotes/origin/{run["branch"]}" >/dev/null; then git checkout -q -f -B {q(run["branch"])} '
                f'"origin/{run["branch"]}"; else git checkout -q -f -B {q(run["branch"])} "origin/{run["base"]}"; fi'
                if role == "programmer" else f'git checkout -q -f --detach "origin/{run["branch"]}"')
        script = f"""set -e
git config --global user.name {q('factory ' + role)}
git config --global user.email {q(bot['user'] + '@factory.invalid')}
git config --global credential.helper store
git config --global advice.detachedHead false
umask 077; printf 'http://%s:%s@127.0.0.1:3000\\n' {q(bot['user'])} {q(bot['token'])} > ~/.git-credentials
cd /srv/work
if [ ! -d .git ]; then
  for i in 1 2 3 4 5 6 7 8 9 10; do git clone -q {q(url)} . && break; [ $i = 10 ] && exit 1; sleep 2; done
fi
git remote set-url origin {q(url)}
git fetch -q --prune origin
git reset -q --hard
git clean -qfdx
{head}
git reset -q --hard
git clean -qfdx
"""
        self.sosa.sh(box, script, user="sosa", cwd="/srv/work", timeout=300)

    def push(self, run, box, note=""):
        """Everything in the workspace, committed and on the git VM. -> (head sha, commits ahead of the base)."""
        msg = f"{run['issue_key']}: work in progress" + (f" ({note})" if note else "")
        out = self.sosa.sh(box, f"""set -e
git add -A
git diff --cached --quiet || git commit -q -m {q(msg)}
git push -q -f origin "HEAD:refs/heads/{run['branch']}"
git fetch -q origin
echo "$(git rev-parse HEAD) $(git rev-list --count "origin/{run['base']}..HEAD")"
""", user="sosa", cwd="/srv/work", timeout=300)
        sha, n = out.strip().split()[-2:]
        return sha, int(n)

    @contextlib.contextmanager
    def checkpoints(self, run, box):
        """For as long as the block runs (a programmer's turn), the working tree goes to the run's branch every
        `limits.checkpoint_s` seconds. Over, and no checkpoint in flight, before the block's caller pushes."""
        every = int(self.cfg["limits"].get("checkpoint_s") or 0)
        if every <= 0:
            yield
            return
        rid, stop = run["id"], threading.Event()
        sh = checkpoint.script(run["branch"], run["base"], run["issue_key"])

        def loop():
            failing = False
            while not stop.wait(every):
                try:
                    out = self.sosa.sh(box, sh, user="sosa", cwd="/srv/work", timeout=240).split()
                    if out and out[-1] != "same":
                        self.db.emit(rid, "status", {"text": f"checkpoint {out[-1][:10]}: the work so far is on the branch {run['branch']}"})
                    failing = False
                except Exception as e:  # noqa: BLE001  a checkpoint missed is tried again; the turn doesn't depend on it
                    if not failing:     # said once, not every time, while it goes on failing
                        try:
                            self.db.emit(rid, "status", {"text": f"a checkpoint could not be pushed ({str(e)[:200]}); trying again in {every} s"})
                        except Exception:  # noqa: BLE001
                            pass
                    failing = True
        t = threading.Thread(target=loop, daemon=True, name=f"checkpoint-{rid}")
        t.start()
        try:
            yield
        finally:
            stop.set()
            t.join(270)

    # ------------------------------------------------------------------ a turn, into the trace
    def turn(self, run, box, text, role):
        """One turn of an agent, every event of it written to the run's trace as it comes. -> the final event.
        Text arrives a few characters at a time; it is written in pieces of up to ~0.4 s, so the trace is a few
        rows a second and a watcher is at most that far behind."""
        rid = run["id"]
        if not self.sosa.health().get("relay"):     # without it a turn only waits for a model that never answers
            raise Fatal(f"the {role} can't think: the factory's sosa daemon has no Claude key (its relay is off)")
        self.db.emit(rid, "turn", {"role": role, "phase": "start", "box": box})
        buf, last, final = [], time.time(), None

        def flush():
            if buf:
                self.db.emit(rid, "delta", {"role": role, "text": "".join(buf)})
                buf.clear()
        self.turns[rid] = box
        try:
            for ev in self.sosa.turn(box, text, who="the factory", role="owner", channel="factory"):
                t = ev.get("type")
                if t == "delta" and ev.get("text"):
                    buf.append(ev["text"])
                    if time.time() - last > 0.4 or sum(map(len, buf)) > 1200:
                        flush()
                        last = time.time()
                elif t == "tool":
                    flush()
                    self.db.emit(rid, "tool", {"role": role, "name": str(ev.get("name") or ""),
                                               "summary": str(ev.get("input_summary") or "")[:400]})
                elif t in ("done", "error"):
                    final = ev
        finally:
            self.turns.pop(rid, None)
            flush()
        if final is None:
            final = {"type": "error", "message": "the turn's stream ended without a last event"}
        cost = float(final.get("cost_usd") or 0)
        ok = final["type"] == "done"
        self.db.emit(rid, "turn", {"role": role, "phase": "end", "ok": ok, "cost_usd": cost,
                                   **({} if ok else {"error": str(final.get("message") or "")[:600]})})
        if cost:
            self.db.q("UPDATE runs SET cost_usd = cost_usd + %s WHERE id = %s", cost, rid)
        if not ok:
            if self.db.one("SELECT cancel_requested AS c FROM runs WHERE id = %s", rid)["c"]:
                raise Cancelled()
            why = str(final.get("message") or "the turn failed")
            if OURS.search(why):
                raise Fatal(f"the {role} can't think: the factory's connection to the model isn't working ({why[:300]})")
            raise sosamod.SosaError(500, f"the {role}'s turn stopped: {why[:400]}")
        return final

    def turns_so_far(self, rid, role):
        return self.db.one("SELECT count(*) AS n FROM run_events WHERE run_id = %s AND kind = 'turn' AND data->>'role' = %s "
                           "AND data->>'phase' = 'start'", rid, role)["n"]

    # ------------------------------------------------------------------ the steps
    def step_provisioning(self, run):
        self.say_jira(run, "started", jira.text_started(run["id"], run["repo"], run["branch"], self.trace_url(run)))
        box = self.box_name(run, "programmer")
        self.ensure_box(run, box, "programmer")
        self.db.q("UPDATE runs SET box = %s WHERE id = %s", box, run["id"])
        self.prepare(run, box, "programmer")
        try:
            self.sosa.new(box)              # a ticket is a conversation of its own; what the VM learned stays in its memory
        except sosamod.SosaError:
            pass
        self.db.emit(run["id"], "status", {"text": f"{run['forge_path']} is cloned in {box}, on the branch {run['branch']}"})
        self.link_jira(run, f"Software factory: run {run['id']} (live trace)")
        return "coding", {"box": box}

    def step_coding(self, run):
        rid, box = run["id"], run["box"]
        if not box or self.sosa.box(box) is None:
            return "provisioning", {}
        self.ensure_box(run, box, "programmer")
        self.sosa.put(box, "/srv/factory/ctx.json", json.dumps(self.ctx(run, "programmer"), indent=1), "0644", "root")
        ticket = (f"Jira ticket {run['issue_key']}: {run['summary']}\n\n{run['description'] or '(no description)'}\n\n"
                  f"Repository: {run['forge_path']}, in /srv/work, on the branch {run['branch']} (base: {run['base']}).")
        fb = run["feedback"]
        fb = run["feedback"]
        text = coding_prompt(run, ticket)
        if text:
            pass
        elif self.turns_so_far(rid, "programmer"):
            text = ("The factory was interrupted while you were working on this ticket; you may have been mid-change. Look at "
                    "`git status` and `git log` to see where you are, then carry on and finish. If the last commit is "
                    f"\"{checkpoint.message(run['issue_key'])}\", this VM replaced one that was lost: that commit is the work you "
                    "had not committed yet, as it stood. Check it over and keep going from it.\n\n" + ticket)
        else:
            text = ticket + "\n\nDo what the ticket asks. Commit your work on this branch, run the tests, and end with your summary."
        with self.checkpoints(run, box):
            final = self.turn(run, box, text, "programmer")
        sha, ahead = self.push(run, box)
        if ahead == 0:
            raise Fatal("the programmer made no change to the branch. Its last words: " + str(final.get("text") or "")[-400:])
        summary = str(final.get("text") or "").strip()[-6000:]
        dev = self.forge.as_(run["f_forge"]["dev"]["token"])
        pr = self.forge.pr_for(run["forge_path"], run["branch"])
        if pr is None:
            body = ((f"Jira: {run['issue_url']}\n\n" if run["issue_url"] else "") + f"**{run['issue_key']}: {run['summary']}**\n\n"
                    + (run["description"][:3000] + "\n\n" if run["description"] else "") + "---\n\n" + summary
                    + f"\n\n_Opened by the software factory, run {rid}._")
            pr = dev.open_pr(run["forge_path"], run["branch"], run["base"], f"{run['issue_key']}: {run['summary']}"[:250], body)
            self.db.emit(rid, "pr", {"number": pr["number"], "title": pr["title"], "action": "opened", "head": sha})
            mr = jira.mr_text(pr["number"], run["repo"], self.cfg["services"]["git"].get("public_url"), f"/{run['forge_path']}/pulls/{pr['number']}")
            self.say_jira(run, "opened", jira.text_opened(mr, summary))
        elif summary:
            dev.comment(run["forge_path"], pr["number"], summary)
            self.db.emit(rid, "pr", {"number": pr["number"], "action": "updated", "head": sha})
            self.say_jira(run, f"pushed:{sha[:12]}", jira.text_pushed(fb, run["rounds"], run["base"]))
        return "reviewing", {"head_sha": sha, "pr_number": pr["number"], "pr_url": f"/{run['forge_path']}/pulls/{pr['number']}",
                             "feedback": None}

    def step_reviewing(self, run):
        rid, path, n = run["id"], run["forge_path"], run["pr_number"]
        if not n:
            return "coding", {}
        vbox = run["reviewer_box"] or self.box_name(run, "reviewer")
        self.ensure_box(run, vbox, "reviewer")
        self.db.q("UPDATE runs SET reviewer_box = %s WHERE id = %s", vbox, rid)
        reviewer = run["f_forge"]["rev"]["user"]
        head = self.forge.pr(path, n)["head"]["sha"]
        verdict, review = self.forge.verdict(path, n, reviewer, head)     # there already, when this step is run again
        if verdict is None:
            self.prepare(run, vbox, "reviewer")
            again = self.turns_so_far(rid, "reviewer") > 0
            text = (f"Merge request !{n} for Jira ticket {run['issue_key']} ({run['summary']}) "
                    + ("has new commits answering your last review. Check each thing you asked for against the new diff, "
                       "run the tests, and decide again." if again else "is ready for review. Read the ticket and the diff, run the tests, and decide.")
                    + f" The repository is in /srv/work at the merge request's head ({head[:12]}); the base branch is {run['base']}.\n\n"
                      "End with exactly one verdict: `mr review approve -m ...` or `mr review request-changes -m ... --at PATH:LINE:TEXT`.")
            self.turn(run, vbox, text, "reviewer")
            verdict, review = self.forge.verdict(path, n, reviewer, head)
            if verdict is None:
                self.turn(run, vbox, "You ended without a verdict, so nothing can happen to this merge request. Give it now: "
                                     "`mr review approve -m ...` or `mr review request-changes -m ...`.", "reviewer")
                verdict, review = self.forge.verdict(path, n, reviewer, head)
            if verdict is None:
                raise Fatal(f"the reviewer gave no verdict on merge request !{n}; it is left open for a person")
        comments = [{"path": c.get("path"), "line": c.get("position") or c.get("original_position"), "body": c.get("body") or ""}
                    for c in self.forge.review_comments(path, n, review["id"])]
        self.db.emit(rid, "review", {"verdict": verdict, "body": review.get("body") or "", "comments": comments, "head": head, "by": reviewer})
        if verdict == "approved":
            return "merging", {}
        rounds = run["rounds"] + 1
        most = int(((run["f_policy"] or {}).get("review") or {}).get("rounds") or self.cfg["limits"]["review_rounds"])
        if rounds > most:
            raise Fatal(f"the reviewer still wants changes after {most} round(s); merge request !{n} is left open for a person")
        self.say_jira(run, f"review:{head[:12]}", jira.text_review(rounds, most, review.get("body")))
        return "coding", {"rounds": rounds, "feedback": {"kind": "review", "body": review.get("body") or "", "comments": comments}}

    def step_merging(self, run):
        rid, path, n = run["id"], run["forge_path"], run["pr_number"]
        pr = self.forge.pr(path, n)
        for _ in range(6):                     # the forge works out mergeability a moment after a push
            if pr.get("merged") or pr.get("mergeable"):
                break
            time.sleep(2)
            pr = self.forge.pr(path, n)
        if not pr.get("merged"):
            if not pr.get("mergeable"):
                rounds = run["rounds"] + 1
                if rounds > int(self.cfg["limits"]["review_rounds"]) + 2:
                    raise Fatal(f"merge request !{n} keeps conflicting with {run['base']}; it is left open for a person")
                self.db.emit(rid, "status", {"text": f"!{n} conflicts with {run['base']}; back to the programmer to rebase"})
                self.say_jira(run, f"conflict:{rounds}", jira.text_conflict(n, run["base"]))
                return "coding", {"rounds": rounds, "feedback": {"kind": "conflict"}}
            head = pr["head"]["sha"]
            vbox = run["reviewer_box"] or self.box_name(run, "reviewer")
            vb = self.sosa.box(vbox)
            if vb is None or not vb.get("running"):
                self.ensure_box(run, vbox, "reviewer")
                self.prepare(run, vbox, "reviewer")
            r = self.sosa.exec(vbox, ["bash", "-c", gate_script(head)], cwd="/srv/work", timeout=900, user="sosa")
            outcome, tail = gate_outcome(r.get("rc"), (r.get("stdout") or "") + (r.get("stderr") or ""))
            if outcome == "none":
                self.db.emit(rid, "status", {"text": "the repository has no test file at its root; merging on the reviewer's verdict alone"})
            elif outcome == "green":
                self.db.emit(rid, "status", {"text": f"its tests pass on {head[:12]}"})
            else:
                rounds = run["rounds"] + 1
                if rounds > int(self.cfg["limits"]["review_rounds"]) + 2:
                    raise Fatal(f"the tests still fail on merge request !{n} after {rounds - 1} round(s); it is left open for a person")
                self.db.emit(rid, "status", {"text": f"the tests fail on {head[:12]}; back to the programmer"})
                self.say_jira(run, f"tests:{head[:12]}", jira.text_tests(n))
                return "coding", {"rounds": rounds, "feedback": {"kind": "tests", "output": tail}}
            try:
                self.forge.merge(path, n, f"{run['issue_key']}: {run['summary']} (!{n})"[:250])
            except forgemod.ForgeError as e:
                if not self.forge.pr(path, n).get("merged"):
                    if e.status in (405, 409, 422):
                        raise Fatal(f"the git VM refused to merge !{n}: {e}")
                    raise
        self.db.emit(rid, "pr", {"number": n, "action": "merged"})
        self.deploy(run)
        return "merged", {}

    def deploy_self(self, run):
        """The factory's own code is deployed (selfdeploy.py puts it in place and restarts the hub), so nothing waits here.
        It is asked for from finish(), after the ticket has been told of the merge, and never raises."""
        rid, fid, repo = run["id"], run["factory_id"], run["repo"]
        url = ""
        try:
            app = self.apps and self.db.one("SELECT host, kind, auto FROM apps WHERE factory_id = %s AND repo = %s", fid, repo)
            if not app or app["kind"] != "self":
                return
            url = f"https://{app['host']}"
            if not app["auto"]:
                return self.db.emit(rid, "status", {"text": f"merged. This is the factory's own code: 'Deploy' on the factory's page puts it on {url}"})
            sha = self.apps.want_head(fid, repo)
            self.db.emit(rid, "status", {"text": f"{sha[:10]} is to be deployed to {url}: its tests on the host, then the hub restarts on it. "
                                                 "How that went is on the factory's page, and the ticket is told."})
        except Exception as e:  # noqa: BLE001  the run is merged whatever this does
            try:
                self.db.emit(rid, "status", {"text": f"the deploy to {url} wasn't started ({str(e)[:200]})"})
            except Exception as e2:  # noqa: BLE001
                log(f"run {rid}: deploy: {e2}")

    def deploy(self, run):
        """A served repository's merge is deployed (the factory's own code is not: deploy_self asks for that from finish(),
        once the ticket has been told of the merge): the deployer (apps.py) is told the base branch moved, and the
        run's trace says how that went. The run is merged whatever the deploy does; a version that won't come up
        leaves the one before it serving, and the app's row says why."""
        rid, fid, repo = run["id"], run["factory_id"], run["repo"]
        app = self.apps and self.db.one("SELECT host, kind, auto FROM apps WHERE factory_id = %s AND repo = %s", fid, repo)
        if not app:
            return
        url = f"https://{app['host']}"
        if app["kind"] == "self":       # the factory's own code is asked for from finish(), once the ticket has been told
            return
        try:
            sha = self.apps.want_head(fid, repo)
        except forgemod.ForgeError as e:
            return self.db.emit(rid, "status", {"text": f"the deploy to {url} wasn't started ({str(e)[:200]})"})
        self.db.emit(rid, "status", {"text": f"deploying {sha[:10]} to {url}"})
        until = time.time() + 240
        while time.time() < until:
            a = self.db.one("SELECT state, want_sha, live_sha, error FROM apps WHERE factory_id = %s AND repo = %s", fid, repo)
            if a["live_sha"] == sha or a["want_sha"] != sha:     # live, or a later merge's deploy has taken over
                return self.db.emit(rid, "status", {"text": f"live at {url}"})
            if a["state"] == "failed":
                return self.db.emit(rid, "status", {"text": f"the deploy failed, and the version before it is still what {url} serves: {a['error']}"})
            time.sleep(2)
        self.db.emit(rid, "status", {"text": f"the deploy is taking long; the app's state is on the factory's page ({url})"})
