"""db.py: Postgres. The schema, a small pool, and the two writes everything else is built on.

Postgres is the authority for every Issue and Run. What a VM, the forge or Jira says is an observation the hub
records here; a state is what the `runs` row says and nothing else. The hub keeps no state of its own that it
could not rebuild from these tables, so it can be killed at any line and started again.
"""
import contextlib
import queue
import threading

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb as J  # noqa: F401  (re-exported)

LIVE = ("provisioning", "coding", "reviewing", "merging")      # a run that holds a slot and has a driver
TERMINAL = ("merged", "failed", "cancelled")

SCHEMA = """
CREATE TABLE IF NOT EXISTS factories (
  id             text PRIMARY KEY,
  name           text NOT NULL,
  token_hash     text NOT NULL UNIQUE,          -- sha256 of the owner's bearer token
  webhook_secret text NOT NULL,                 -- HMAC key Jira signs this factory's webhooks with
  forge          jsonb NOT NULL DEFAULT '{}',   -- its org on the git VM and its two bot accounts
  jira           jsonb NOT NULL DEFAULT '{}',   -- optional {site, email, token, done_transition} for writing back
  policy         jsonb NOT NULL,
  policy_version int  NOT NULL DEFAULT 1,
  created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS policy_versions (
  factory_id text REFERENCES factories ON DELETE CASCADE,
  version    int,
  policy     jsonb NOT NULL,
  author     text NOT NULL,                     -- 'owner' (the API) or 'orchestrator' (the agent)
  at         timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (factory_id, version)
);
CREATE TABLE IF NOT EXISTS repos (
  factory_id  text REFERENCES factories ON DELETE CASCADE,
  name        text,
  forge_path  text NOT NULL,                    -- org/name on the git VM
  description text NOT NULL DEFAULT '',
  base        text NOT NULL DEFAULT 'main',
  created_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (factory_id, name)
);
-- Every webhook that passed its signature, once. The unique key is what makes a repeated delivery a no-op.
CREATE TABLE IF NOT EXISTS deliveries (
  id          bigserial PRIMARY KEY,
  factory_id  text REFERENCES factories ON DELETE CASCADE,
  source      text NOT NULL,
  dedupe_key  text NOT NULL,
  event       text,
  outcome     text NOT NULL,                    -- run_created | cancel_requested | recorded | unrouted (the orchestrator is asked) | ignored
  detail      text,
  body        jsonb,
  received_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (factory_id, source, dedupe_key)
);
CREATE TABLE IF NOT EXISTS issues (
  id          bigserial PRIMARY KEY,
  factory_id  text REFERENCES factories ON DELETE CASCADE,
  key         text NOT NULL,
  jira_id     text,
  project     text,
  type        text,
  summary     text NOT NULL DEFAULT '',
  description text NOT NULL DEFAULT '',
  labels      jsonb NOT NULL DEFAULT '[]',
  components  jsonb NOT NULL DEFAULT '[]',
  status      text,                             -- Jira's status, as last seen
  url         text,
  seen_at     bigint NOT NULL DEFAULT 0,        -- Jira's timestamp of the newest event applied: older ones don't overwrite
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (factory_id, key)
);
CREATE TABLE IF NOT EXISTS runs (
  id               bigserial PRIMARY KEY,
  factory_id       text REFERENCES factories ON DELETE CASCADE,
  issue_id         bigint REFERENCES issues ON DELETE CASCADE,
  attempt          int  NOT NULL,
  state            text NOT NULL DEFAULT 'queued',   -- queued | provisioning | coding | reviewing | merging | merged | failed | cancelled
  trigger          text NOT NULL,                    -- jira | api | reroute | orchestrator (it assigned the ticket)
  repo             text NOT NULL,
  route            text,
  group_key        text NOT NULL,                    -- runs with the same key share a programmer VM, one at a time
  branch           text NOT NULL,
  box              text,                             -- the programmer's VM
  reviewer_box     text,
  pr_number        int,
  pr_url           text,
  head_sha         text,
  rounds           int  NOT NULL DEFAULT 0,          -- request-changes rounds so far
  feedback         jsonb,                            -- what the programmer's next turn must answer
  step_tries       int  NOT NULL DEFAULT 0,
  cancel_requested boolean NOT NULL DEFAULT false,
  error            text,
  cost_usd         numeric NOT NULL DEFAULT 0,
  last_seq         bigint NOT NULL DEFAULT 0,        -- the newest event's seq: the counter events are numbered from
  lease_owner      text,                             -- the hub process driving it
  lease_expires    timestamptz,
  queued_at        timestamptz NOT NULL DEFAULT now(),
  started_at       timestamptz,
  finished_at      timestamptz,
  UNIQUE (issue_id, attempt)
);
-- An Issue has at most one run that isn't over. Two deliveries that both mean "start" make one run.
CREATE UNIQUE INDEX IF NOT EXISTS runs_one_live ON runs (issue_id) WHERE state NOT IN ('merged', 'failed', 'cancelled');
CREATE INDEX IF NOT EXISTS runs_queue ON runs (queued_at, id) WHERE state = 'queued';
CREATE INDEX IF NOT EXISTS runs_factory ON runs (factory_id, id DESC);
-- A run's trace: every lifecycle change and everything its agents wrote, in order. Append-only.
CREATE TABLE IF NOT EXISTS run_events (
  run_id bigint REFERENCES runs ON DELETE CASCADE,
  seq    bigint,
  at     timestamptz NOT NULL DEFAULT now(),
  kind   text NOT NULL,                              -- state | status | turn | delta | tool | pr | review | error
  data   jsonb NOT NULL DEFAULT '{}',
  PRIMARY KEY (run_id, seq)
);
-- A repository that is served. want_sha is the commit that should be live, live_sha the one that is; the deployer
-- (apps.py) works on the difference, under a lease like a run's.
CREATE TABLE IF NOT EXISTS apps (
  factory_id    text REFERENCES factories ON DELETE CASCADE,
  repo          text,
  host          text NOT NULL UNIQUE,              -- <repo>-<factory>.<apps.domain>
  box           text NOT NULL,                     -- its VM
  upstream      text,                              -- the VM's port on this host: where the hub passes requests
  want_sha      text,
  live_sha      text,
  state         text NOT NULL DEFAULT 'pending',   -- pending | deploying | live | failed (the live version still serves)
  error         text,
  tries         int  NOT NULL DEFAULT 0,
  dns           text,                              -- 'ok', or what cloudflared said
  dns_tries     int  NOT NULL DEFAULT 0,
  lease_owner   text,
  lease_expires timestamptz,
  created_at    timestamptz NOT NULL DEFAULT now(),
  deployed_at   timestamptz,
  PRIMARY KEY (factory_id, repo)
);
CREATE TABLE IF NOT EXISTS chat (
  factory_id text REFERENCES factories ON DELETE CASCADE,
  seq        bigserial,
  at         timestamptz NOT NULL DEFAULT now(),
  role       text NOT NULL,                          -- you | orchestrator | system
  body       jsonb NOT NULL,
  PRIMARY KEY (factory_id, seq)
);
-- A ticket no route fits is the orchestrator's to place (chat.py, `dispatch`). wanted: it is to be asked; asking: a
-- hub is asking now; assigned: it named a repository and a run was made; held: it could not, dispatch_note says why.
ALTER TABLE issues ADD COLUMN IF NOT EXISTS dispatch      text;
ALTER TABLE issues ADD COLUMN IF NOT EXISTS dispatch_note text;
ALTER TABLE issues ADD COLUMN IF NOT EXISTS dispatch_at   timestamptz;
-- One app may be the hub itself (kind 'self': selfdeploy.py deploys it, onto the host). auto: a merge sets want_sha;
-- off, the owner asks for each deploy.
ALTER TABLE apps ADD COLUMN IF NOT EXISTS kind text    NOT NULL DEFAULT 'vm';
ALTER TABLE apps ADD COLUMN IF NOT EXISTS auto boolean NOT NULL DEFAULT true;
-- A run its owner shared (share.py): whoever has the token may read this run's row and trace, and nothing else.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS share_token text;
CREATE UNIQUE INDEX IF NOT EXISTS runs_share ON runs (share_token) WHERE share_token IS NOT NULL;
-- A browser's way back into a factory after signing in with Jira: a token (stored as its sha256) good until expires_at.
CREATE TABLE IF NOT EXISTS sessions (
  token_hash text PRIMARY KEY,
  factory_id text REFERENCES factories ON DELETE CASCADE,
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_expires ON sessions (expires_at);
"""


class DB:
    """A handful of connections, each in autocommit. `q` runs one statement; inside `with db.tx():` every `q` on
    this thread is in one transaction on one connection."""

    def __init__(self, dsn, size=8):
        self.dsn = dsn
        self.pool = queue.LifoQueue()
        self.size, self.made, self.mu = size, 0, threading.Lock()
        self.local = threading.local()

    def connect(self):
        return psycopg.connect(self.dsn, autocommit=True, row_factory=dict_row, connect_timeout=10)

    @contextlib.contextmanager
    def cx(self):
        held = getattr(self.local, "cx", None)
        if held is not None:                # inside tx(): the transaction's connection
            yield held
            return
        try:
            c = self.pool.get_nowait()
        except queue.Empty:
            with self.mu:
                grow = self.made < self.size
                if grow:
                    self.made += 1
            if grow:
                try:
                    c = self.connect()
                except Exception:
                    with self.mu:
                        self.made -= 1
                    raise
            else:
                c = self.pool.get()
        ok = False
        try:
            yield c
            ok = True
        except (psycopg.OperationalError, psycopg.InterfaceError):
            raise                           # the connection is gone: it is not put back
        except Exception:
            ok = not c.closed
            raise
        finally:
            if ok and not c.closed:
                self.pool.put(c)
            else:
                with contextlib.suppress(Exception):
                    c.close()
                with self.mu:
                    self.made -= 1

    def q(self, sql, *args):
        with self.cx() as c:
            cur = c.execute(sql, args or None)
            return cur.fetchall() if cur.description else []

    def one(self, sql, *args):
        rows = self.q(sql, *args)
        return rows[0] if rows else None

    @contextlib.contextmanager
    def tx(self):
        if getattr(self.local, "cx", None) is not None:
            yield
            return
        with self.cx() as c:
            self.local.cx = c
            try:
                with c.transaction():
                    yield
            finally:
                self.local.cx = None

    def migrate(self):
        with self.cx() as c:
            c.execute(SCHEMA)

    # -- the two writes everything is built on
    def emit(self, run_id, kind, data=None):
        """One more event on a run's trace. The seq comes from the run's own counter under its row lock, so events
        are gapless and ordered whoever writes them; subscribers are told at commit."""
        with self.tx():
            row = self.one("UPDATE runs SET last_seq = last_seq + 1 WHERE id = %s RETURNING last_seq, factory_id", run_id)
            if row is None:
                return None
            self.q("INSERT INTO run_events (run_id, seq, kind, data) VALUES (%s, %s, %s, %s)", run_id, row["last_seq"], kind, J(data or {}))
            self.q("SELECT pg_notify('run_events', %s)", str(run_id))
            if kind == "state":
                self.q("SELECT pg_notify('board', %s)", row["factory_id"])
        return row["last_seq"]

    def move(self, run_id, to, frm=None, owner=None, **cols):
        """A run's state changes, and its trace says so, in one transaction. `frm` and `owner` fence the write:
        a hub that lost the run's lease, or a step that raced a cancel, changes nothing and gets False."""
        sets, args = ["state = %s"], [to]
        if to in TERMINAL:
            sets += ["finished_at = now()", "lease_owner = NULL", "lease_expires = NULL"]
        for k, v in cols.items():
            sets.append(f"{k} = %s")
            args.append(J(v) if isinstance(v, (dict, list)) else v)
        where, wargs = ["id = %s"], [run_id]
        if frm is not None:
            where.append("state = ANY(%s)")
            wargs.append(list(frm) if isinstance(frm, (list, tuple)) else [frm])
        if owner is not None:
            where.append("lease_owner = %s")
            wargs.append(owner)
        with self.tx():
            row = self.one(f"UPDATE runs SET {', '.join(sets)} WHERE {' AND '.join(where)} RETURNING id", *args, *wargs)
            if row is None:
                return False
            data = {"state": to}
            if cols.get("error"):
                data["error"] = cols["error"]
            self.emit(run_id, "state", data)
        return True
