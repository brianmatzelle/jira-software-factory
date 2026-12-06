"""share.py: a read-only link to one run, for someone without the factory's key. Pure: no network, no database.

The owner asks for a run to be shared (`POST /v1/runs/{id}/share`); the run's row gets a random token, and
`<hub>/#share=<token>` opens that run's trace, live or finished, and nothing else of the factory. The token is in
the address's fragment, which a browser does not send, so it reaches the hub only in the two reads below.
`DELETE /v1/runs/{id}/share` clears it and the link stops working.

  GET /v1/shared/{token}           the run, as `public` gives it
  GET /v1/shared/{token}/stream    its trace: the same stream as /v1/runs/{id}/stream
"""
import re
import secrets

TOKEN = re.compile(r"^shr_[A-Za-z0-9_-]{32}$")

# What the link shows of the run's row. Not the VMs' names, the route, the group or the merge request's address.
PUBLIC = ("id", "issue", "summary", "factory", "state", "attempt", "repo", "branch", "pr_number", "rounds", "error",
          "cost_usd", "queued_at", "started_at", "finished_at")


def new_token():
    return "shr_" + secrets.token_urlsafe(24)       # 24 bytes: 32 characters


def well_formed(token):
    return isinstance(token, str) and TOKEN.match(token) is not None


def public(run):
    return {k: run.get(k) for k in PUBLIC}
