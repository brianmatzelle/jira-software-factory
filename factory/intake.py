"""intake.py: a webhook becomes rows. Everything here is one transaction and no network.

The webhook handler does three things and nothing slow: check the signature, write down the delivery, and decide
what it means for the Issue and its Run (a ticket no route fits is marked for the orchestrator, who is asked later). Starting a VM, cloning, thinking: all of that happens later, from the
rows, by the scheduler. So the answer to Jira takes milliseconds, and a hub that dies right after answering has
lost nothing: the run is a `queued` row.

Two layers make a repeated delivery harmless:
  1. deliveries (factory, source, dedupe_key) is unique: the same delivery again inserts nothing and is answered
     200 with what the first one did.
  2. runs has at most one row per Issue that isn't over (a partial unique index): two different deliveries that
     both mean "start" still make one run.
And events arriving out of order don't move an Issue backwards: each carries Jira's timestamp, and one older than
what the Issue already shows changes nothing.
"""
import json
import re
import time

from . import jira, jiraconn, policy as policymod
from .db import J, TERMINAL

NOT_SET_UP = "this factory hasn't been told how to handle tickets yet: tell its orchestrator, then this starts"


def branch_for(key):
    return "factory/" + re.sub(r"[^a-z0-9._-]+", "-", key.lower()).strip("-")


def handle(db, fac, headers, raw, app=None):
    """-> (HTTP status, body). `headers` has lower-case names. `fac` is the factory row the URL named."""
    verdict, why = jiraconn.admit(fac["jira"], fac["webhook_secret"], headers, raw, app, time.time())
    if verdict == "refuse":
        return 401, {"ok": False, "error": "signature", "message": why}
    try:
        payload = json.loads(raw)
    except ValueError:
        return 400, {"ok": False, "error": "bad_json", "message": "the body isn't JSON"}
    key = jira.dedupe_key(headers, raw)
    ev = jira.parse(payload)
    with db.tx():
        row = db.one("INSERT INTO deliveries (factory_id, source, dedupe_key, event, outcome, body) VALUES (%s, 'jira', %s, %s, 'received', %s) "
                     "ON CONFLICT (factory_id, source, dedupe_key) DO NOTHING RETURNING id",
                     fac["id"], key, (payload.get("webhookEvent") if isinstance(payload, dict) else None), J(jira.slim(payload)))
        if row is None:
            first = db.one("SELECT outcome, detail FROM deliveries WHERE factory_id = %s AND source = 'jira' AND dedupe_key = %s", fac["id"], key)
            return 200, {"ok": True, "duplicate": True, **(first or {})}
        if verdict == "ignore":
            outcome, detail, extra = "ignored", why, {}
        else:
            outcome, detail, extra = ("ignored", "no issue in the payload", {}) if ev is None else apply(db, fac, ev)
        db.q("UPDATE deliveries SET outcome = %s, detail = %s WHERE id = %s", outcome, detail, row["id"])
    return 200, {"ok": True, "duplicate": False, "outcome": outcome, "detail": detail, **extra}


def apply(db, fac, ev):
    """What one Jira event means. -> (outcome, detail, extra). Inside the caller's transaction."""
    i = ev["issue"]
    row = db.one(
        "INSERT INTO issues (factory_id, key, jira_id, project, type, summary, description, labels, components, status, url, seen_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (factory_id, key) DO UPDATE SET jira_id = EXCLUDED.jira_id, project = EXCLUDED.project, type = EXCLUDED.type, "
        "summary = EXCLUDED.summary, description = EXCLUDED.description, labels = EXCLUDED.labels, components = EXCLUDED.components, "
        "status = EXCLUDED.status, url = COALESCE(EXCLUDED.url, issues.url), seen_at = EXCLUDED.seen_at, updated_at = now() "
        "WHERE issues.seen_at <= EXCLUDED.seen_at RETURNING *",
        fac["id"], i["key"], i["jira_id"], i["project"], i["type"], i["summary"], i["description"], J(i["labels"]),
        J(i["components"]), i["status"], i["url"], ev["at"])
    if row is None:
        return "ignored", "older than what this issue already shows", {"issue": i["key"]}
    db.q("SELECT pg_notify('board', %s)", fac["id"])
    pol = fac["policy"]
    moved_to = ev.get("status_to")
    if moved_to and policymod.triggers(pol, row):
        placed = policymod.route(pol, row)
        if placed is None:
            if not policymod.set_up(fac["policy_version"]):
                if not hold_unset(db, row["id"]):
                    return "recorded", "this issue already has a run under way", {"issue": i["key"]}
                return "held", NOT_SET_UP, {"issue": i["key"]}
            if not want_dispatch(db, row["id"]):
                return "recorded", "this issue already has a run under way", {"issue": i["key"]}
            return "unrouted", "no route fits this ticket; the orchestrator is asked where it goes", {"issue": i["key"]}
        rid = create_run(db, fac, row, placed, "jira")
        if rid is None:
            return "recorded", "this issue already has a run under way", {"issue": i["key"]}
        return "run_created", f"run {rid} queued for {placed['repo']}", {"issue": i["key"], "run": rid}
    if moved_to and policymod.cancels(pol, moved_to):
        rid = request_cancel(db, fac["id"], issue_id=row["id"], why=f"the ticket moved to {moved_to}")
        if rid:
            return "cancel_requested", f"run {rid}", {"issue": i["key"], "run": rid}
    return "recorded", None, {"issue": i["key"]}


def create_run(db, fac, issue, placed, trigger):
    """A queued run for this Issue, unless it has one that isn't over. -> its id or None."""
    with db.tx():
        attempt = db.one("SELECT COALESCE(MAX(attempt), 0) + 1 AS n FROM runs WHERE issue_id = %s", issue["id"])["n"]
        row = db.one(
            "INSERT INTO runs (factory_id, issue_id, attempt, trigger, repo, route, group_key, branch) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (issue_id) WHERE state NOT IN ('merged', 'failed', 'cancelled') DO NOTHING RETURNING id",
            fac["id"], issue["id"], attempt, trigger, placed["repo"], placed.get("route"),
            policymod.group_key(placed, issue["key"], attempt), branch_for(issue["key"]))
        if row is None:
            return None
        db.q("UPDATE issues SET dispatch = 'assigned', dispatch_at = now() WHERE id = %s AND dispatch IS NOT NULL", issue["id"])
        db.emit(row["id"], "state", {"state": "queued", "repo": placed["repo"], "route": placed.get("route"),
                                     "grouping": placed["grouping"], "trigger": trigger})
        db.q("SELECT pg_notify('queue', '')")
    return row["id"]


def request_cancel(db, factory_id, run_id=None, issue_id=None, why="asked through the API"):
    """Cancellation is a flag on the run's row. A queued run is over at once; a run under way is stopped by
    whichever hub is driving it, which is told now and would also see the flag at its next step. -> the run id."""
    with db.tx():
        cond, arg = ("id = %s", run_id) if run_id else ("issue_id = %s", issue_id)
        run = db.one(f"UPDATE runs SET cancel_requested = true WHERE {cond} AND factory_id = %s AND state <> ALL(%s) "
                     "AND NOT cancel_requested RETURNING id, state", arg, factory_id, list(TERMINAL))
        if run is None:
            return None
        db.emit(run["id"], "status", {"text": f"cancellation requested: {why}"})
        if run["state"] == "queued":
            db.move(run["id"], "cancelled", frm="queued")
        else:
            db.q("SELECT pg_notify('run_ctl', %s)", str(run["id"]))
    return run["id"]


def want_dispatch(db, issue_id):
    """This ticket is the orchestrator's to place: a row says so, and whichever hub hears it asks (chat.py). Not
    while it has a run that isn't over. -> whether it is now waiting to be asked."""
    row = db.one("UPDATE issues i SET dispatch = 'wanted', dispatch_note = NULL, dispatch_at = NULL WHERE i.id = %s "
                 "AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.issue_id = i.id AND r.state <> ALL(%s)) RETURNING i.factory_id",
                 issue_id, list(TERMINAL))
    if row is None:
        return False
    db.q("SELECT pg_notify('dispatch', %s)", row["factory_id"])
    return True


def hold_unset(db, issue_id):
    """A factory that hasn't been set up holds the ticket: no run, and the orchestrator is not asked. Not while it
    has a run that isn't over. -> whether it is now held."""
    row = db.one("UPDATE issues i SET dispatch = 'held', dispatch_note = %s, dispatch_at = now() WHERE i.id = %s "
                 "AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.issue_id = i.id AND r.state <> ALL(%s)) RETURNING i.factory_id",
                 NOT_SET_UP, issue_id, list(TERMINAL))
    if row is None:
        return False
    db.q("SELECT pg_notify('board', %s)", row["factory_id"])
    return True


def waiting(db, fac, held=False):
    """The tickets of this factory the orchestrator should be asked about now: in the trigger status and approved,
    no route fits, no run under way, and either marked (wanted; or asking for so long that the hub asking is gone;
    after a failed try, not for two minutes) or from before there was a mark and never run. With `held`, also
    every ticket it has yet to place, whatever the mark: what its owner may tell it about."""
    if not held and not policymod.set_up(fac["policy_version"]):
        return []
    rows = db.q("SELECT i.* FROM issues i WHERE i.factory_id = %s AND ("
                "(i.dispatch = 'wanted' AND (i.dispatch_at IS NULL OR i.dispatch_at < now() - interval '2 minutes')) "
                "OR (i.dispatch = 'asking' AND i.dispatch_at < now() - interval '15 minutes') "
                "OR (%s AND i.dispatch IN ('wanted', 'asking', 'held')) "
                "OR (i.dispatch IS NULL AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.issue_id = i.id))) "
                "AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.issue_id = i.id AND r.state <> ALL(%s)) ORDER BY i.id",
                fac["id"], bool(held), list(TERMINAL))
    return [i for i in rows if policymod.triggers(fac["policy"], i) and policymod.route(fac["policy"], i) is None]


def reroute(db, fac):
    """After a policy change: tickets that are waiting (in the trigger status, approved, and never run or left
    with the orchestrator) and now have somewhere to go are queued. -> the run ids."""
    made = []
    for issue in db.q("SELECT i.* FROM issues i WHERE i.factory_id = %s AND (i.dispatch IN ('wanted', 'asking', 'held') "
                      "OR NOT EXISTS (SELECT 1 FROM runs r WHERE r.issue_id = i.id)) ORDER BY i.id", fac["id"]):
        if policymod.triggers(fac["policy"], issue):
            placed = policymod.route(fac["policy"], issue)
            if placed:
                rid = create_run(db, fac, issue, placed, "reroute")
                if rid:
                    made.append(rid)
    return made


def set_policy(db, fac_id, pol, author):
    """A new version of a factory's policy, kept beside every one before it. -> the factory row as it now is."""
    with db.tx():
        fac = db.one("UPDATE factories SET policy = %s, policy_version = policy_version + 1 WHERE id = %s RETURNING *", J(pol), fac_id)
        db.q("INSERT INTO policy_versions (factory_id, version, policy, author) VALUES (%s, %s, %s, %s)",
             fac_id, fac["policy_version"], J(pol), author)
        db.q("SELECT pg_notify('board', %s)", fac_id)
    return fac
