"""chat.py: a factory's owner talks to its orchestrator, and the routing policy changes.

The orchestrator is an agent in a VM of its own (the fac-orchestrator stack) with no network. Before each turn
the hub writes the factory's state into the box: its repositories, what Jira has sent (projects, components,
labels, recent tickets), and the policy in force. The agent's only output that matters is the policy file. When
the turn ends the hub reads that file back, checks it with the same code the agent's `policy` tool used, and
either applies it as a new version or refuses it and says why. Tickets that were waiting for a route then start.

The model writes configuration. It is never asked anything when a ticket arrives.
"""
import json
import threading

from . import apps as appsmod, intake, policy as policymod, sosa as sosamod
from .db import J, LIVE


def box_name(fid):
    return f"o-{fid}"


def state_for(db, fac, cfg):
    """What the orchestrator is shown: the factory as the database has it right now."""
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
    return {"factory": {"id": fid, "name": fac["name"]}, "repos": repos,
            "templates": [{"name": t["name"], "description": t["description"], "served": t["app"]}
                          for t in appsmod.templates().values() if serves or not t["app"]],
            "jira": {"seen": facets, "tickets_seen": len(issues), "recent_tickets": recent},
            "policy": fac["policy"], "policy_version": fac["policy_version"],
            "runs_under_way_or_queued": live,
            "host": {"runs_at_once": cfg["capacity"]["runs"]}}


class Chat:
    def __init__(self, cfg, db, sosa, make_repo=None):
        self.cfg, self.db, self.sosa, self.make_repo = cfg, db, sosa, make_repo
        self.busy, self.mu = set(), threading.Lock()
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
        """One message from the owner: a turn to the orchestrator, streamed through `send`, then the policy it left."""
        fid = fac["id"]
        with self.mu:
            if fid in self.busy:
                return send({"type": "error", "message": "the orchestrator is still answering"})
            self.busy.add(fid)
        try:
            self.add(fid, "you", {"text": text}, send)
            name = self.ensure_box(fid, send)
            state = state_for(self.db, fac, self.cfg)
            self.sosa.put(name, "/srv/factory/state.json", json.dumps(state, indent=1, default=str), "0644", "sosa")
            self.sosa.put(name, "/srv/factory/policy.json", json.dumps(fac["policy"], indent=2), "0644", "sosa")
            self.sosa.put(name, "/srv/factory/requests.json", "[]", "0644", "sosa")
            send({"type": "status", "text": ""})
            parts, final = [], None
            for ev in self.sosa.turn(name, text, who="the owner", role="owner", channel="chat"):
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
            self.after(fac, name, send)
        except sosamod.SosaError as e:
            send({"type": "error", "message": str(e)})
            self.add(fid, "system", {"text": f"The orchestrator couldn't be reached ({e}). Nothing changed."}, send)
        finally:
            with self.mu:
                self.busy.discard(fid)
            send({"type": "end"})

    def after(self, fac, name, send):
        """What the agent left in its box. First the repositories it asked for, made by the same code the API uses
        (so the same checks and limits); then the policy: applied when it is well formed and different, refused
        otherwise. A route to a repository that could not be made is refused with it."""
        fid = fac["id"]
        try:
            asked = json.loads(self.sosa.sh(name, "cat /srv/factory/requests.json 2>/dev/null || echo '[]'", user="sosa", timeout=20))
        except (sosamod.SosaError, ValueError):
            asked = []
        for r in (asked if isinstance(asked, list) else [])[:5]:
            if not isinstance(r, dict) or not self.make_repo:
                continue
            try:
                made = self.make_repo(fac, {"name": r.get("name"), "description": r.get("description"), "template": r.get("template")})
                self.add(fid, "system", {"text": f"Repository {made['name']} was made" + (f" from the {made['template']} template" if made["template"] else "")
                                                 + (f". It is being deployed to {made['url']} (a minute the first time), and every merge will be." if made["url"] else ".")}, send)
            except Exception as e:  # noqa: BLE001  refused (a name taken, a limit) or the git VM is away: said, and the turn goes on
                self.add(fid, "system", {"text": f"The repository {str(r.get('name'))[:60]!r} wasn't made: {getattr(e, 'message', None) or e}"}, send)
        try:
            got = json.loads(self.sosa.sh(name, "cat /srv/factory/policy.json", user="sosa", timeout=20))
        except (sosamod.SosaError, ValueError) as e:
            return self.add(fid, "system", {"text": f"The policy file in the orchestrator's VM couldn't be read ({e}); nothing changed."}, send)
        repos = [r["name"] for r in self.db.q("SELECT name FROM repos WHERE factory_id = %s", fid)]
        clean, problems = policymod.validate(got, repos)
        if problems:
            return self.add(fid, "system", {"text": "The orchestrator wrote a policy the hub refused, so nothing changed:\n"
                                                    + "\n".join(" - " + p for p in problems)}, send)
        if clean == fac["policy"]:
            return None
        new = intake.set_policy(self.db, fid, clean, "orchestrator")
        started = intake.reroute(self.db, new)
        self.add(fid, "policy", {"version": new["policy_version"], "policy": clean,
                                 "started": started, "text": f"Policy version {new['policy_version']} is in force."
                                 + (f" {len(started)} waiting ticket(s) now have a route and were queued." if started else "")}, send)
