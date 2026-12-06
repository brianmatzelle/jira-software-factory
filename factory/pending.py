"""pending.py: which merged tickets are on a base branch but not yet in what the hub runs. Pure: no network, no database."""


def pending(commits, runs):
    """commits: [{"sha", "message"}] oldest first. runs: rows of merged runs {"key", "run", "pr_number", "pr_url", "issue_url"}.
    A commit belongs to a run when its first line starts with the run's issue key and a colon; of several runs of one
    ticket the newest (highest run id) is taken."""
    best = {}
    for r in runs:
        if r["key"] not in best or (r.get("run") or 0) > (best[r["key"]].get("run") or 0):
            best[r["key"]] = r
    tickets, others = [], 0
    for c in commits:
        first = (c.get("message") or "").split("\n", 1)[0]
        key = first.split(":", 1)[0] if ":" in first else None
        r = best.get(key) if key else None
        if r is None:
            others += 1
            continue
        tickets.append({"key": r["key"], "run": r["run"], "pr_number": r["pr_number"], "pr_url": r["pr_url"],
                        "issue_url": r["issue_url"], "sha": c["sha"]})
    return {"tickets": tickets, "others": others}
