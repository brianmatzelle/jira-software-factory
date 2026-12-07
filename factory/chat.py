"""chat.py: a factory's orchestrator: its owner talks to it and the routing policy changes, and the factory hands
it the tickets no route fits.

The orchestrator is an agent in a VM of its own (the fac-orchestrator stack) with no network. Before each turn
the hub writes the factory's state into the box: its repositories, what Jira has sent (projects, components,
labels, recent tickets), the tickets waiting for it, and the policy in force. What it leaves behind is the policy
file and a list of requests (new repositories, a repository for a waiting ticket). When the turn ends the hub
reads both back, checks them with the code the API uses, and applies them or says why not.

Two things start a turn. The owner says something (`say`). Or a ticket moved to the trigger status and no route
fits it (`dispatch`): intake marked the Issue's row, and the hub asks the orchestrator where it goes, in the same
conversation, so the owner reads what was decided and why. A ticket a route fits never waits for a model.
"""
import json
import threading
import time

from . import apps as appsmod, intake, policy as policymod, sosa as sosamod
from .db import J, LIVE


def box_name(fid):
    return f"o-{fid}"


ASK_AT_ONCE = 10        # tickets handed to the orchestrator in one turn; the rest are asked about in the next
NOT_SET_UP = ("[From the factory, not the owner.] This factory has not been set up: no policy has been put in force, so every ticket is held "
              "and nothing runs. Before anything else, find out from the owner which tickets should start work (which projects, labels or types, "
              "and at which status), which repository each kind goes to (make one if there is none), and anything about how they want the work "
              "done. Then put a policy in force with `policy set`: that is what starts the factory, and tickets held until now start if a route "
              "fits them. Do not put a policy in force until the owner has said what they want.")
DISPATCH = ("""[From the factory, not the owner.] {n} ticket(s) moved to the trigger status and no route fits: {keys}. """
            """They are under `waiting_for_you` in `policy state`, with their descriptions. The factory's repositories as they are """
            """now (they may have changed since you last looked): {repos}. Place each one now: """
            """`policy assign KEY REPO --why "..."` starts its run when this turn ends; `policy hold KEY --why "..."` """
            """when no repository is right for it. Nobody is here to answer a question, so decide. Then say in a line """
            """or two per ticket what you did and why: the owner reads this later.""")


def state_for(db, fac, cfg, asking=None):
    """What the orchestrator is shown: the factory as the database has it right now. `asking` are the Issue rows
    this turn is about, when the factory started it."""
    fid = fac["id"]
    repos = db.q("SELECT p.name, p.description, 'https://' || a.host AS served_at, a.state AS deploy_state FROM repos p "
                 "LEFT JOIN apps a ON a.factory_id = p.factory_id AND a.repo = p.name WHERE p.factory_id = %s ORDER BY p.name", fid)
    serves = bool((cfg.get("apps") or {}).get("domain"))
    issues = db.q("SELECT key, project, type, summary, labels, components, status FROM issues WHERE factory_id = %s ORDER BY updated_at DESC LIMIT 400", fid)
    facets = {"projects": {}, "components": {}, "labels": {}, "types": {}, "statuses": {}}
    for i in issues:
        for k, vals in (("projects", [i["project"]]), ("components", i["components"]), ("labels", i["labels"]),
                        ("types", [i["type"]]), ("statuses", [i["status"]])):
            for v in vals or []:
                if v:
                    facets[k][v] = facets[k].get(v, 0) + 1
    recent = []
    for i in issues[:40]:
        placed = policymod.route(fac["policy"], i)
        recent.append({"key": i["key"], "project": i["project"], "type": i["type"], "summary": i["summary"], "labels": i["labels"],
                       "components": i["components"], "status": i["status"],
                       "would_go_to": placed["repo"] if placed else "unrouted",
                       "would_start_a_run": policymod.triggers(fac["policy"], i)})
    live = db.q("SELECT r.id, i.key, r.repo, r.state, r.group_key, r.box FROM runs r JOIN issues i ON i.id = r.issue_id "
                "WHERE r.factory_id = %s AND r.state = ANY(%s) ORDER BY r.id", fid, list(LIVE) + ["queued"])
    waiting = [{"key": i["key"], "project": i["project"], "type": i["type"], "summary": i["summary"],
                "description": (i["description"] or "")[:3000], "labels": i["labels"], "components": i["components"]}
               for i in (asking if asking is not None else intake.waiting(db, fac, held=True))[:ASK_AT_ONCE]]
    return {"factory": {"id": fid, "name": fac["name"]}, "repos": repos, "waiting_for_you": waiting,
            "templates": [{"name": t["name"], "description": t["description"], "served": t["app"]}
                          for t in appsmod.templates().values() if serves or not t["app"]],
            "jira": {"seen": facets, "tickets_seen": len(issues), "recent_tickets": recent},
            "policy": fac["policy"], "policy_version": fac["policy_version"], "set_up": policymod.set_up(fac["policy_version"]),
            "runs_under_way_or_queued": live,
            "host": {"runs_at_once": cfg["capacity"]["runs"]}}


class Chat:
    def __init__(self, cfg, db, sosa, make_repo=None):
        self.cfg, self.db, self.sosa, self.make_repo = cfg, db, sosa, make_repo
        self.busy, self.mu = set(), threading.Lock()
        self.poked = threading.Event()
        self.current = set()         # orchestrator VMs known to hold this hub's version of the stack's tools

    def ensure_box(self, fid, send=lambda ev: None):
        """The factory's orchestrator VM, running. Made on first use; woken when asleep."""
        name, a = box_name(fid), self.cfg["agents"]["orchestrator"]
        b = self.sosa.box(name)
        if b is None:
            send({"type": "status", "text": "making your orchestrator's VM (a few seconds, once)"})
            self.sosa.create(name, a["stack"], mem=a["mem"], cpus=a["cpus"], disk=a["disk"], idle=int(a.get("idle") or 0), owner=fid)
        elif not b.get("running"):
            send({"type": "status", "text": "waking your orchestrator"})
            self.sosa.start(name)
        if b is not None and name not in self.current:     # a VM made before the stack last changed still has its old tools
            self.sosa.push(name)
        self.current.add(name)
        return name

    def warm(self, fid):
        """Right after a factory is made: its orchestrator's VM, so the first thing said to it isn't a wait."""
        with self.mu:
            if fid in self.busy:
                return
            self.busy.add(fid)
        try:
            self.ensure_box(fid)
        except Exception as e:  # noqa: BLE001  the first message makes it instead
            print(f"factory {fid}: its orchestrator's VM wasn't made ahead ({e})", flush=True)
        finally:
            with self.mu:
                self.busy.discard(fid)

    def lines(self, fid, after=0):
        return self.db.q("SELECT seq, at, role, body FROM chat WHERE factory_id = %s AND seq > %s ORDER BY seq LIMIT 500", fid, after)

    def add(self, fid, role, body, send=None):
        row = self.db.one("INSERT INTO chat (factory_id, role, body) VALUES (%s, %s, %s) RETURNING seq, at, role, body", fid, role, J(body))
        if send:
            send({"type": "line", "line": row})
        return row

    def say(self, fac, text, send):
        """One message from the owner: a turn to the orchestrator, streamed through `send`, then what it left."""
        fid = fac["id"]
        with self.mu:
            if fid in self.busy:
                return send({"type": "error", "message": "the orchestrator is still answering"})
            self.busy.add(fid)
        try:
            self.add(fid, "you", {"text": text}, send)
            self.turn(fac, text if policymod.set_up(fac["policy_version"]) else NOT_SET_UP + "\n\n" + text, "the owner", send)
        except sosamod.SosaError as e:
            send({"type": "error", "message": str(e)})
            self.add(fid, "system", {"text": f"The orchestrator couldn't be reached ({e}). Nothing changed."}, send)
        finally:
            with self.mu:
                self.busy.discard(fid)
            send({"type": "end"})
            self.poke()                           # a ticket that arrived while it was answering is asked about now

    def turn(self, fac, text, who, send, asking=None):
        """A turn in the factory's conversation, and then what the agent left in its box. -> the Issue ids it
        placed or set aside (of `asking`). The caller holds the factory's place in `busy`."""
        fid = fac["id"]
        name = self.ensure_box(fid, send)
        state = state_for(self.db, fac, self.cfg, asking)
        self.sosa.put(name, "/srv/factory/state.json", json.dumps(state, indent=1, default=str), "0644", "sosa")
        self.sosa.put(name, "/srv/factory/policy.json", json.dumps(fac["policy"], indent=2), "0644", "sosa")
        self.sosa.put(name, "/srv/factory/requests.json", "[]", "0644", "sosa")
        send({"type": "status", "text": ""})
        parts, final = [], None
        for ev in self.sosa.turn(name, text, who=who, role="owner", channel="chat"):
            t = ev.get("type")
            if t == "delta" and ev.get("text"):
                if parts and "text" in parts[-1]:
                    parts[-1]["text"] += ev["text"]
                else:
                    parts.append({"text": ev["text"]})
            elif t == "tool" and len(parts) < 200:
                parts.append({"tool": str(ev.get("name") or ""), "step": str(ev.get("input_summary") or "")[:300]})
            if t in ("done", "error"):
                final = ev
            if t != "facts":
                send(ev)
        reply = "\n\n".join(p["text"].strip() for p in parts if p.get("text", "").strip()) or str((final or {}).get("text") or "").strip()
        failed = final is None or final.get("type") == "error"
        body = {"text": reply, "parts": parts}
        if failed:
            body["error"] = str((final or {}).get("message") or "the turn ended without an answer")[:400]
        self.add(fid, "orchestrator", body, send)
        return self.after(fac, name, send, state["waiting_for_you"])

    # -- tickets no route fits: the factory asks
    def start(self):
        threading.Thread(target=self.dispatch_forever, daemon=True, name="dispatch").start()

    def poke(self):
        self.poked.set()

    def dispatch_forever(self):
        """Every factory with a ticket waiting for its orchestrator is asked, one factory after another. Woken by
        intake's mark; otherwise it looks every half minute, which is also how a ticket marked while the hub was
        down, or while the orchestrator was answering its owner, is found."""
        while True:
            try:
                for f in self.db.q("SELECT DISTINCT factory_id AS id FROM issues i WHERE i.dispatch IN ('wanted', 'asking') "
                                   "OR (i.dispatch IS NULL AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.issue_id = i.id))"):
                    self.dispatch(f["id"])
            except Exception as e:  # noqa: BLE001  the database or the daemon is away; the rows wait
                print(f"dispatch: {type(e).__name__}: {e}", flush=True)
            self.poked.wait(30)
            self.poked.clear()

    def dispatch(self, fid):
        """Ask this factory's orchestrator where its waiting tickets go, and start what it places. -> how many
        tickets it was asked about."""
        with self.mu:
            if fid in self.busy:
                return 0
            self.busy.add(fid)
        mine = []
        try:
            fac = self.db.one("SELECT * FROM factories WHERE id = %s", fid)
            issues = intake.waiting(self.db, fac)[:ASK_AT_ONCE] if fac else []
            if not issues:
                return 0
            # the mark is the fence between hubs: only the one that moves a row to `asking` asks about it
            took = {r["id"] for r in self.db.q("UPDATE issues SET dispatch = 'asking', dispatch_at = now() WHERE id = ANY(%s) AND "
                                                "(dispatch IS DISTINCT FROM 'asking' OR dispatch_at < now() - interval '15 minutes') RETURNING id",
                                                [i["id"] for i in issues])}
            issues = [i for i in issues if i["id"] in took]
            if not issues:
                return 0
            mine = [i["id"] for i in issues]
            send = lambda ev: None  # noqa: E731  nobody is listening; the conversation's rows are what is read
            keys = ", ".join(i["key"] for i in issues)
            print(f"factory {fid}: asking the orchestrator where {keys} go{'es' if len(issues) == 1 else ''}", flush=True)
            if any(i["dispatch_at"] is None for i in issues):      # said once, not again at each try after a failed one
                self.add(fid, "system", {"text": (f"{keys} moved to {fac['policy']['trigger']['status']} and no route fits "
                                                  f"{'it' if len(issues) == 1 else 'them'}. The orchestrator is asked where "
                                                  f"{'it goes' if len(issues) == 1 else 'they go'}."), "dispatch": [i["key"] for i in issues]})
            self.db.q("SELECT pg_notify('board', %s)", fid)
            repos = "; ".join(f"{r['name']} ({r['description'] or 'no description'})" for r in self.db.q(
                "SELECT name, description FROM repos WHERE factory_id = %s ORDER BY name", fid)) or "none"
            done = self.turn(fac, DISPATCH.format(keys=keys, n=len(issues), repos=repos), "the factory", send, issues)
            left = [i for i in issues if i["id"] not in done]
            if left:
                self.db.q("UPDATE issues SET dispatch = 'held', dispatch_note = %s, dispatch_at = now() WHERE id = ANY(%s) AND dispatch = 'asking'",
                          "the orchestrator answered without placing it", [i["id"] for i in left])
                self.add(fid, "system", {"text": f"The orchestrator didn't place {', '.join(i['key'] for i in left)}. Tell it where "
                                                 "to send it, or give it a route; then it starts."})
            mine = []
            return len(issues)
        except sosamod.SosaError as e:
            print(f"factory {fid}: the orchestrator couldn't be asked ({e}); again in two minutes", flush=True)
            return 0
        finally:
            if mine:                              # the turn didn't happen or didn't end: the tickets are asked about again later
                try:
                    self.db.q("UPDATE issues SET dispatch = 'wanted', dispatch_at = now() WHERE id = ANY(%s) AND dispatch = 'asking'", mine)
                except Exception as e:  # noqa: BLE001  they come back by themselves when `asking` is fifteen minutes old
                    print(f"factory {fid}: dispatch marks not put back ({e})", flush=True)
            with self.mu:
                self.busy.discard(fid)
            try:
                self.db.q("SELECT pg_notify('board', %s)", fid)
            except Exception:  # noqa: BLE001
                pass

    def after(self, fac, name, send, waiting=()):
        """What the agent left in its box. First the repositories it asked for, made by the same code the API uses
        (so the same checks and limits); then the policy: applied when it is well formed and different, refused
        otherwise (a route to a repository that could not be made is refused with it), and tickets that now have
        a route start; last the tickets it placed by hand, of those it was shown as `waiting`. -> the ids of the
        Issues it placed or set aside."""
        fid = fac["id"]
        try:
            asked = json.loads(self.sosa.sh(name, "cat /srv/factory/requests.json 2>/dev/null || echo '[]'", user="sosa", timeout=20))
        except (sosamod.SosaError, ValueError):
            asked = []
        asked = [r for r in (asked if isinstance(asked, list) else []) if isinstance(r, dict)]
        for r in [r for r in asked if r.get("name")][:5]:
            if not self.make_repo:
                continue
            try:
                made = self.make_repo(fac, {"name": r.get("name"), "description": r.get("description"), "template": r.get("template")})
                self.add(fid, "system", {"text": f"Repository {made['name']} was made" + (f" from the {made['template']} template" if made["template"] else "")
                                                 + (f". It is being deployed to {made['url']} (a minute the first time), and every merge will be." if made["url"] else ".")}, send)
            except Exception as e:  # noqa: BLE001  refused (a name taken, a limit) or the git VM is away: said, and the turn goes on
                self.add(fid, "system", {"text": f"The repository {str(r.get('name'))[:60]!r} wasn't made: {getattr(e, 'message', None) or e}"}, send)
        fac = self.apply_policy(fac, name, send)
        return self.place(fac, [r for r in asked if r.get("assign") or r.get("hold")], waiting, send)

    def apply_policy(self, fac, name, send):
        """-> the factory row as it is after the policy the agent left: the new one, or the same."""
        fid = fac["id"]
        try:
            got = json.loads(self.sosa.sh(name, "cat /srv/factory/policy.json", user="sosa", timeout=20))
        except (sosamod.SosaError, ValueError) as e:
            self.add(fid, "system", {"text": f"The policy file in the orchestrator's VM couldn't be read ({e}); the policy didn't change."}, send)
            return fac
        repos = [r["name"] for r in self.db.q("SELECT name FROM repos WHERE factory_id = %s", fid)]
        clean, problems = policymod.validate(got, repos)
        if problems:
            self.add(fid, "system", {"text": "The orchestrator wrote a policy the hub refused, so the policy didn't change:\n"
                                             + "\n".join(" - " + p for p in problems)}, send)
            return fac
        if clean == fac["policy"]:
            return fac
        new = intake.set_policy(self.db, fid, clean, "orchestrator")
        started = intake.reroute(self.db, new)
        self.add(fid, "policy", {"version": new["policy_version"], "policy": clean,
                                 "started": started, "text": f"Policy version {new['policy_version']} is in force."
                                 + (f" {len(started)} waiting ticket(s) now have a route and were queued." if started else "")}, send)
        return new

    def place(self, fac, asked, waiting, send):
        """Each waiting ticket the agent named: a run in the repository it chose, or set aside with its reason."""
        fid, done, said = fac["id"], set(), []
        shown = {str(w["key"]).upper() for w in waiting}
        repos = {r["name"] for r in self.db.q("SELECT name FROM repos WHERE factory_id = %s", fid)}
        for r in asked[:2 * ASK_AT_ONCE]:
            key, why = str(r.get("assign") or r.get("hold") or "").strip().upper(), str(r.get("why") or "").strip()[:400]
            issue = self.db.one("SELECT * FROM issues WHERE factory_id = %s AND upper(key) = %s", fid, key) if key in shown else None
            if issue is None:
                said.append(f"{key[:40] or 'A ticket'} isn't one that is waiting to be placed, so nothing was done with it.")
                continue
            if r.get("hold"):
                self.db.q("UPDATE issues SET dispatch = 'held', dispatch_note = %s, dispatch_at = now() WHERE id = %s", why or "no reason given", issue["id"])
                done.add(issue["id"])
                said.append(f"{issue['key']} is set aside: {why or 'no reason given'}. Tell the orchestrator where it goes and it starts.")
                continue
            repo = str(r.get("repo") or "")
            if repo not in repos:
                said.append(f"{issue['key']} was sent to {repo[:60]!r}, which isn't a repository of this factory, so it still waits.")
                continue
            if policymod.route(fac["policy"], issue) is None:        # one the new policy routes was started by it already
                placed = policymod.assigned(fac["policy"], repo)
                rid = intake.create_run(self.db, fac, issue, placed, "orchestrator")
                self.db.q("UPDATE issues SET dispatch = 'assigned', dispatch_note = %s, dispatch_at = now() WHERE id = %s", why or None, issue["id"])
                if rid:
                    self.db.emit(rid, "status", {"text": f"placed in {repo} by the orchestrator" + (f": {why}" if why else "")})
                    kept = {"repo": f"its programmer is {repo}'s own VM, kept between tickets", "route": "a VM of its own",
                            "ticket": "a VM of its own"}[placed["grouping"]]
                    said.append(f"{issue['key']} goes to {repo}: run {rid} is queued ({kept})." + (f" Why: {why}" if why else ""))
                    print(f"factory {fid}: the orchestrator placed {issue['key']} in {repo} (run {rid})", flush=True)
            done.add(issue["id"])
        if said:
            self.add(fid, "system", {"text": "\n".join(said)}, send)
        return done
