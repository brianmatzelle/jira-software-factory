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

from . import intake, policy as policymod, sosa as sosamod
from .db import J, LIVE


def box_name(fid):
    return f"o-{fid}"


def state_for(db, fac, cfg):
    """What the orchestrator is shown: the factory as the database has it right now."""
    fid = fac["id"]
    repos = db.q("SELECT name, description FROM repos WHERE factory_id = %s ORDER BY name", fid)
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
            "jira": {"seen": facets, "tickets_seen": len(issues), "recent_tickets": recent},
            "policy": fac["policy"], "policy_version": fac["policy_version"],
            "runs_under_way_or_queued": live,
            "host": {"runs_at_once": cfg["capacity"]["runs"]}}


class Chat:
    def __init__(self, cfg, db, sosa):
        self.cfg, self.db, self.sosa = cfg, db, sosa
        self.busy, self.mu = set(), threading.Lock()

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
        """The policy the agent left in its box: applied when it is well formed and different, refused otherwise."""
        fid = fac["id"]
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
