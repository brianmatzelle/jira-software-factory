"""policy.py: a factory's routing policy: which tickets start runs, which repository each goes to, and how
programmer VMs are allocated. Stdlib only: the same file ships in the orchestrator's stack (tools/policylib.py),
so the agent that writes a policy checks it with the code that will enforce it.

The policy is data. The orchestrator agent writes it from what its owner says; the hub validates it, versions it
and evaluates it on every webhook. A ticket a route fits starts at once, with no model asked; one that no route
fits is handed to the orchestrator to place (chat.py, `dispatch`).

    {"trigger": {"status": "In Progress", "labels": []},
     "cancel_statuses": ["To Do", "Backlog"],
     "grouping": "ticket" | "repo" | "route",
     "routes": [{"name", "match": {"projects", "components", "labels", "types", "summary"}, "repo", "grouping"?}],
     "default_repo": null | "name",
     "review": {"rounds": 3}}
"""
import re

GROUPINGS = ("ticket", "repo", "route")
MATCH_LISTS = ("projects", "components", "labels", "types")
DEFAULT = {"trigger": {"status": "In Progress", "labels": []}, "cancel_statuses": ["To Do", "Backlog"],
           "grouping": "repo", "routes": [], "default_repo": None, "review": {"rounds": 3}}


def set_up(policy_version):
    """A factory is set up from the first time a policy is put in force: version 1 is the default it starts with."""
    return policy_version is not None and policy_version > 1


def _strs(v, what, problems, most=50):
    if v is None:
        return []
    if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v) or len(v) > most:
        problems.append(f"{what} must be a list of up to {most} non-empty strings")
        return []
    return [x.strip() for x in v]


def validate(p, repos):
    """(the policy with only what is known, in a fixed shape; a list of what is wrong with it). `repos` are the
    names of the factory's repositories: a route to one that isn't there is refused."""
    problems = []
    if not isinstance(p, dict):
        return None, ["a policy is a JSON object"]
    unknown = set(p) - set(DEFAULT)
    if unknown:
        problems.append("unknown keys: " + ", ".join(sorted(unknown)))
    trig = p.get("trigger") or {}
    if not isinstance(trig, dict):
        problems.append("trigger must be an object")
        trig = {}
    status = trig.get("status", DEFAULT["trigger"]["status"])
    if not isinstance(status, str) or not status.strip():
        problems.append("trigger.status must be the name of a Jira status")
        status = DEFAULT["trigger"]["status"]
    clean = {"trigger": {"status": status.strip(), "labels": _strs(trig.get("labels"), "trigger.labels", problems)},
             "cancel_statuses": _strs(p.get("cancel_statuses", DEFAULT["cancel_statuses"]), "cancel_statuses", problems)}
    g = p.get("grouping", DEFAULT["grouping"])
    if g not in GROUPINGS:
        problems.append(f"grouping must be one of {', '.join(GROUPINGS)}")
        g = DEFAULT["grouping"]
    clean["grouping"] = g
    routes, names = [], set()
    raw = p.get("routes") or []
    if not isinstance(raw, list) or len(raw) > 200:
        problems.append("routes must be a list (of at most 200)")
        raw = []
    for i, r in enumerate(raw):
        where = f"routes[{i}]"
        if not isinstance(r, dict):
            problems.append(f"{where} must be an object")
            continue
        name = r.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}", name or ""):
            problems.append(f"{where}.name must be a short name (letters, digits, space, . _ -)")
            continue
        if name in names:
            problems.append(f"{where}: two routes are named {name!r}")
        names.add(name)
        repo = r.get("repo")
        if repo not in repos:
            problems.append(f"{where} ({name}): no repository named {repo!r} (there are: {', '.join(sorted(repos)) or 'none yet'})")
        m = r.get("match") or {}
        if not isinstance(m, dict) or set(m) - set(MATCH_LISTS) - {"summary"}:
            problems.append(f"{where} ({name}): match takes {', '.join(MATCH_LISTS)}, summary")
            m = {}
        cm = {k: _strs(m.get(k), f"{where}.match.{k}", problems) for k in MATCH_LISTS if m.get(k)}
        if m.get("summary"):
            try:
                re.compile(m["summary"])
                cm["summary"] = m["summary"]
            except (re.error, TypeError):
                problems.append(f"{where} ({name}): match.summary is not a regular expression")
        route = {"name": name, "match": cm, "repo": repo}
        if r.get("grouping") is not None:
            if r["grouping"] not in GROUPINGS:
                problems.append(f"{where} ({name}): grouping must be one of {', '.join(GROUPINGS)}")
            else:
                route["grouping"] = r["grouping"]
        routes.append(route)
    clean["routes"] = routes
    d = p.get("default_repo")
    if d is not None and d not in repos:
        problems.append(f"default_repo: no repository named {d!r}")
    clean["default_repo"] = d
    rounds = (p.get("review") or {}).get("rounds", 3) if isinstance(p.get("review") or {}, dict) else None
    if not isinstance(rounds, int) or isinstance(rounds, bool) or not 1 <= rounds <= 10:
        problems.append("review.rounds must be a number from 1 to 10")
        rounds = 3
    clean["review"] = {"rounds": rounds}
    return clean, problems


def _lower(xs):
    return {str(x).lower() for x in xs or []}


def fits(match, issue):
    """Every key given must fit; a list fits when the ticket has any one of its values. Case is ignored."""
    for key, field in (("projects", [issue.get("project")]), ("components", issue.get("components")),
                       ("labels", issue.get("labels")), ("types", [issue.get("type")])):
        if match.get(key) and not (_lower(match[key]) & _lower(field)):
            return False
    if match.get("summary") and not re.search(match["summary"], issue.get("summary") or "", re.I):
        return False
    return True


def route(p, issue):
    """-> {"repo", "route", "grouping"} for this ticket, or None when no route fits and there is no default."""
    for r in p.get("routes") or []:
        if fits(r.get("match") or {}, issue):
            return {"repo": r["repo"], "route": r["name"], "grouping": r.get("grouping") or p.get("grouping") or "ticket"}
    if p.get("default_repo"):
        return {"repo": p["default_repo"], "route": None, "grouping": p.get("grouping") or "ticket"}
    return None


def triggers(p, issue):
    """Is this ticket, as it stands, one the factory should be working on: in the trigger status and approved."""
    t = p.get("trigger") or {}
    if (issue.get("status") or "").lower() != (t.get("status") or "").lower():
        return False
    return _lower(t.get("labels")) <= _lower(issue.get("labels"))


def assigned(p, repo):
    """-> {"repo", "route", "grouping"} for a ticket the orchestrator placed by hand: no route, the policy's grouping."""
    return {"repo": repo, "route": None, "grouping": p.get("grouping") or DEFAULT["grouping"]}


def cancels(p, status):
    return (status or "").lower() in _lower(p.get("cancel_statuses"))


def group_key(placed, issue_key, attempt):
    """Runs with the same key share one programmer VM and run one after another on it."""
    g = placed["grouping"]
    if g == "repo":
        return f"repo:{placed['repo']}"
    if g == "route" and placed.get("route"):
        return f"route:{placed['route']}"
    return f"ticket:{issue_key}:{attempt}"
