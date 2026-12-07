# Software Factory

Jira tickets in, merged changes out. An approved ticket moves to *In Progress*; a programmer agent in its own VM
does it on a branch; a reviewer agent in another VM reviews the merge request and either approves or requests
changes; the programmer answers until the reviewer approves; the factory then runs the repository's `./test` (an executable `test` at its root) on the approved commit in the reviewer's VM, and merges only when it passes (a red run goes back to the programmer, and through review again); a repository with no `test` file is merged on the reviewer's verdict alone.

This repository is a working answer to the design prompt, not a diagram of one. It runs on one machine
(`factory.starting.cc`), and every claim below marked **verified** was exercised there.

## The four steps, in short

Each row is a section below, with its tables, its failure cases and what was verified.

| Step | Where it runs | The answer | How failures are handled |
| --- | --- | --- | --- |
| [1. Receive the event](#1-receive-the-event) | The hub (one Python process) behind a Cloudflare tunnel; Postgres | Jira's HMAC over the raw body, checked per factory. One transaction: the delivery, the Issue, a queued Run. Then 200; nothing slow happens in the request. | A repeat hits a unique key and is answered from the first. No 2xx, and Jira retries. |
| [2. API and data model](#2-api-and-data-model) | The hub; Postgres | Nine tables. Postgres is the authority for Issues and Runs, the git host for code. Cancellation is a flag on the Run's row. | One live Run per Issue is a partial unique index, so a race cannot make two. |
| [3. Compute](#3-compute) | sosad: one cloud-hypervisor microVM per agent, no network interface | VMs come from a baked image in seconds. Runs past capacity wait as `queued` rows; a scheduler claims the oldest under a lock. | A hub leases each Run it drives; a dead hub's Runs are adopted and their step run again. A dead VM is made again from the Run's branch. |
| [4. Streaming and persistence](#4-streaming-and-persistence) | The hub; Postgres; the git VM | Every event is a row with a gapless `seq` before any client sees it. The stream is that table read forward (SSE, `Last-Event-ID`). The workspace is a branch, pushed every two minutes during a turn and when it ends. | Reconnect, replay and a hub restart are the same read. A VM lost mid-turn costs the work since the last checkpoint. |

## At 300 engineers

What runs here is one host. This is what each part becomes for the organization in the prompt. **None of this
column is built**; the first row is what the code was written for, the rest are substitutions.

| Part | Running here | At 300 engineers |
| --- | --- | --- |
| Intake, API, scheduler | One hub process | Several hubs behind a load balancer. The leases, the locked claim of the queue and `LISTEN/NOTIFY` are already what that needs. |
| State | One Postgres VM; a disk snapshot is the backup | A managed Postgres with a standby and point-in-time recovery. |
| Agent VMs | One sosad on one host, 3 Runs at once | A pool of hosts that can nest virtualization; sosa's front door already spreads VMs over hosts. The queue stays in Postgres. |
| Code | A Forgejo VM | The organization's own git host. [`factory/forge.py`](factory/forge.py) and the agents' `mr` tool are what talk to it. |
| Secrets | Plain columns in Postgres | A secrets manager. |
| Connecting Jira | A webhook URL and secret, pasted | An Atlassian OAuth app: one click to approve it, with the webhook registered by the hub. Pasting still works. |

What does not hold yet is in [Limits](#limits-said-plainly).

```
 Jira Cloud ──webhook (HMAC)──► cloudflared tunnel ──► hub (one Python process, 127.0.0.1:8800)
                                                        │   intake: verify, dedupe, upsert Issue, queue Run   (one transaction)
 browser ◄── SSE, resumable by seq ─────────────────────┤   scheduler: capacity, leases, adoption of orphaned runs
                                                        │   run driver: provision → code → review → merge
                                                        │   orchestrator chat: plain words → routing policy
                                   ┌────────────────────┼─────────────────────────────┐
                                   ▼                    ▼                             ▼
                          db VM: PostgreSQL 16   git VM: Forgejo            sosad: one cloud-hypervisor microVM per agent
                          Issues, Runs, the      the remote, merge          programmer (per ticket or per repo),
                          trace, the queue       requests, reviews,         reviewer (per run), orchestrator (per factory).
                                                 branch protection          No network interface: vsock only.
```

Every box in that picture is a VM declared in [`factory.yaml`](factory.yaml), made by `bin/factory up`.
The VMs are sosa boxes: cloud-hypervisor microVMs with no NIC, reached over vsock, with the
model key held by a relay on the host and an egress proxy that allows only the hosts a stack names.

## Vocabulary

| Term | Here |
| --- | --- |
| **Issue** | A row in `issues`: the Jira ticket as last seen, per factory. |
| **Run** | A row in `runs`: one attempt at an Issue. An Issue has at most one Run that isn't over. |
| **Agent Instance** | A microVM. The programmer's is per ticket or per repository, as the factory's policy says; the reviewer's is per Run. |
| **Factory** | A tenant: its own webhook URL and secret, its own org and bot accounts on the git VM, its own routing policy. |

---

## 1. Receive the event

**Where:** `POST /hooks/jira/{factory}` on the hub ([`factory/hub.py`](factory/hub.py), [`factory/intake.py`](factory/intake.py),
[`factory/jira.py`](factory/jira.py)), behind a dedicated Cloudflare tunnel.

- **Authenticate.** Jira Cloud signs each delivery with the webhook's secret: `X-Hub-Signature: sha256=<HMAC of the
  raw body>`. The hub recomputes it over the bytes it received, with that factory's secret, and compares in constant
  time. No signature, wrong secret or a changed body is a 401 and nothing is written. The factory id in the URL only
  selects which secret; it grants nothing.
- **Validate.** The body must be JSON under 2 MB. Only the fields the factory uses are read, by name; the payload as
  it came is kept on the delivery row.
- **Accept.** One transaction, no network calls: insert the delivery, upsert the Issue, and if the ticket just moved
  to the trigger status and is approved (carries the policy's labels), insert a `queued` Run when a route fits it,
  or mark it for the orchestrator to place when none does. Then 200. Starting a VM, cloning and thinking all happen later, from the rows. Jira is answered in milliseconds and a
  hub that dies right after answering has lost nothing.
- **Repeated delivery** is harmless at two levels:
  1. `deliveries (factory, source, dedupe_key)` is unique. The key is Jira's `X-Atlassian-Webhook-Identifier`
     (the same on every retry), or the body's hash without it. A repeat inserts nothing and is answered 200 with
     what the first one did.
  2. `runs` has a partial unique index: one Run per Issue that isn't over. Two *different* deliveries that both
     mean "start" still make one Run.
- **Out of order.** Each event carries Jira's timestamp; one older than what the Issue already shows changes nothing.
- **The reverse transition.** A ticket moved back to a status in the policy's `cancel_statuses` requests
  cancellation of its Run.

| If this fails | Then |
| --- | --- |
| Tunnel or hub is down | Jira gets no 2xx and retries. Missed beyond its retries: the ticket shows no Run; "Run again" (`POST /v1/issues/{key}/runs`) or re-transitioning starts one. |
| Postgres is down | The handler answers 503; Jira retries. Nothing half-written: it is one transaction. |
| Hub dies after commit, before answering | Jira retries; level 1 answers the retry from the first delivery's row. |

**Verified:** a wrong secret is refused (401); the same delivery twice reports `duplicate: true` and one Run; a
second, different delivery for the same ticket reports "already has a run under way"; a ticket with no route is
recorded as `unrouted` and is handed to the orchestrator to place (section 3).

## 2. API and data model

**Postgres is the authority** for every Issue and Run. What a VM, the forge or Jira says is an observation the hub
writes down. The hub holds no state it could not rebuild from the tables. **The forge is the authority for code**:
what is on a branch, whether a merge request is open, what the reviewer's verdict on its head commit is. The hub
reads those when it needs them, never from what an agent said it did.

Tables ([`factory/db.py`](factory/db.py)):

| Table | Holds | Key constraint |
| --- | --- | --- |
| `factories` | tenant, token hash, webhook secret, forge org and bots, policy | |
| `policy_versions` | every policy a factory has had, and who wrote it | `(factory_id, version)` |
| `repos` | a factory's repositories on the git VM | `(factory_id, name)` |
| `deliveries` | every webhook that passed its signature, and what it did; the payload is kept reduced to the fields the hub uses, with nothing about people | `UNIQUE (factory_id, source, dedupe_key)` |
| `issues` | the ticket as last seen | `UNIQUE (factory_id, key)`; `seen_at` guards against stale events |
| `runs` | state, repo, branch, VMs, merge request, rounds, cancel flag, lease, cost | `UNIQUE (issue_id) WHERE state NOT IN (terminal)` |
| `run_events` | the Run's trace, append-only | `PRIMARY KEY (run_id, seq)`, seq gapless per run |
| `apps` | a served app: its address, the commit wanted and the commit live, state, lease | `PRIMARY KEY (factory_id, repo)`; `host` unique |
| `chat` | the conversation with the orchestrator | |

Run states: `queued → provisioning → coding ⇄ reviewing → merging → merged`, or `failed` / `cancelled` from any.
A state change and the trace event that records it are one transaction, fenced by the expected previous state and
the lease owner (`DB.move`), so a hub that lost a Run cannot move it.

**Security notes: signing in with Jira.** The factory keeps the Atlassian account id of the person who connected the site (`jira.oauth.account_id`; `GET /v1/factory` only says `jira.oauth.owner`). A sign-in by that account makes a session token (`fcs_...`, 30 days, only its sha256 stored in `sessions`) that can do everything the key can; it never changes or reveals the key. Sessions end with "Close factory" (`DELETE /v1/session`) or when they expire; expired rows are swept in the hub's upkeep loop. Sign-in does not count toward the sign-up limits.

API (all under `Authorization: Bearer <factory token>` except the webhook, sign-up, `GET /oauth/jira/start` (sign up with Jira), `POST /v1/welcome`, `DELETE /v1/session` (with a session token), a shared run, `GET /oauth/jira/callback` (Atlassian's return), `GET /privacy` and `GET /health` (`{ok, commit, jira_signup, ...}`; `jira_signup` is whether the host has the Jira app's credentials):

| | |
| --- | --- |
| `POST /v1/factories {name, invite}` | make a factory (`invite` is the sign-up password) → `{id, token, webhook_url, webhook_secret}`; `/join` is the page for it |
| `GET /oauth/jira/start`, `POST /v1/welcome {code}` | continue with Jira: the first sends the browser to Atlassian and, after the consent, the hub makes and connects a factory, or, when the site's factory was connected by this same Atlassian account, signs in to it (someone else: 403; connected before sign-in existed: 409, open it with its key and press "Turn on sign-in with Jira"); either way the browser goes to `/#welcome=<code>`; the second trades that one-time code (once, five minutes) for `{ok, token, name, kind}`, `kind` being `key` (a new factory's key, shown once) or `session` |
| `DELETE /v1/session` | forget the session token the request was made with (nothing under the key) |
| `GET /v1/factory` | the factory as its page shows it: repositories, templates, policy, Jira connection, capacity |
| `PUT /v1/factory/jira {site, email, token, done_transition?}` | connect Jira for writing back (checked against the site), or disconnect; with only `done_transition` it sets where merged tickets go (`""` clears it) |
| `POST /v1/factory/jira/oauth`, `DELETE /v1/factory/jira/oauth` | start the OAuth connection (→ `{ok, url}`, the Atlassian page to send the browser to), or remove it |
| `POST /v1/repos {name, description, template?, import_url?, demo?}` | a repository on the git VM: from a template (the page always names one), imported, the demo library, or empty |
| `GET /v1/apps`, `POST /v1/apps/{repo}/deploy` | served apps and their state; deploy the base branch's head again (202) |
| `GET/PUT /v1/policy` | the routing policy by hand |
| `GET /v1/chat`, `POST /v1/chat {text}` | the conversation with the orchestrator; say something (NDJSON stream) |
| `GET /v1/issues`, `GET /v1/issues/{key}` | Issues with their Runs |
| `POST /v1/issues/{key}/runs` | a new Run (retry): 201, or 409 if one is under way |
| `GET /v1/runs/{id}` | state, queue position and what it is waiting for, VM, merge request, cost |
| `GET /v1/runs/{id}/events?after=N` | the trace, paged |
| `GET /v1/runs/{id}/stream` | the trace, live (SSE, resumable) |
| `POST /v1/runs/{id}/cancel` | 202: sets `cancel_requested` |
| `POST /v1/runs/{id}/share`, `DELETE` | a read-only link to this run → `{token, url}`; take it back |
| `GET /v1/shared/{token}`, `.../stream` | no factory token: the shared run and its trace, live (SSE, resumable) |
| `GET /v1/stream` | the factory's board, live (SSE): what the page redraws from |
| `GET /v1/deliveries` | the last 50 webhooks and what each did |

**Cancellation** is a flag on the Run's row. A queued Run is cancelled at once. For a Run under way, Postgres
`NOTIFY` tells the hub driving it, which stops the agent's turn in the VM; the driver also checks the flag before
every step, so a missed notification only delays it. Either way the work so far is pushed to the branch first.

## 3. Compute

**Declared, not scripted.** [`factory.yaml`](factory.yaml) names the orchestrator, two long-lived service VMs
(`db`, `git`), three kinds of agent VM and the app VM with their sizes, and the capacity. `bin/factory up` renders
the six stacks in [`stacks/`](stacks/), bakes an image for each (about 80 s, once), creates the service VMs, makes
the database role and schema, and makes the hub's account on the forge. It is idempotent.

**Isolation.** An Agent Instance is a cloud-hypervisor microVM with no network interface. Its only openings are
vsock sockets to the host: turns in, the model through a relay that holds the key, and an egress proxy that allows
only what the stack lists. For the programmer and the reviewer that list is one entry: the git VM's port. A small
forwarder in the box ([`stacks/_common/tools/fwd`](stacks/_common/tools/fwd)) makes that `127.0.0.1:3000`. Root in the
box gets exactly the box; the Claude key and the forge's admin token are never in it. Each factory has its own org
and two bot accounts on the forge, so one tenant's agents cannot read another's code.

**Start and stop.** The hub asks sosad for a box from the stack's baked image (a few seconds), writes the Run's
context and the bot's credentials into it, clones the repository and checks out the Run's branch. When a Run ends
the reviewer's VM is deleted, and the programmer's too when it was per ticket. A per-repository VM stays, keeps
what the agent learned about the repository, and sleeps after its idle time. A sweep deletes VMs of finished Runs
that a crashed hub left behind.

**More Issues than VMs.** `capacity.runs` Runs are under way at once. The rest stay `queued` in Postgres. The
scheduler claims the oldest queued Run whose group has nothing under way, one at a time under an advisory lock
(`FOR UPDATE SKIP LOCKED`), whenever a slot frees. Nothing is queued in memory. `GET /v1/runs/{id}` shows a queued
Run's position and what it is waiting for (a free slot, or the Run that has its repository's VM).

**Routing and allocation, in plain words.** Each factory has an orchestrator agent in a VM of its own. The owner
says "an agent per repo, please"; the hub writes the factory's state into the box (its repositories, the projects,
components and labels Jira has sent, recent tickets); the agent writes a small declarative policy with a `policy`
tool that runs the hub's own validator ([`factory/policy.py`](factory/policy.py)); when the turn ends the hub reads
the policy back, validates it again, versions it and applies it, and queues any tickets that were waiting for a
route. `grouping` decides allocation: `repo` (the default: one long-lived programmer VM per repository, its tickets
one after another), `route`, or `ticket` (a fresh VM per Run, in parallel).

**A ticket no route fits is the orchestrator's to place.** (A factory that has never had a policy put in force is not set up: it holds every ticket, marked `held`, and does not ask the orchestrator; the first policy starts it, and the held tickets a route fits then start.) A ticket a route fits starts at once and no model is
asked. One that fits none is not left waiting for a label: intake marks the Issue's row (`issues.dispatch =
'wanted'`, still one transaction and no network), and the hub then starts a turn with the factory's orchestrator
in the same conversation its owner uses ([`factory/chat.py`](factory/chat.py), `dispatch`): the ticket's title and
description beside the repositories. The agent answers with `policy assign KEY REPO --why ...` (a Run is queued in
that repository, on the programmer the grouping gives it) or `policy hold KEY --why ...` (set aside, and the owner
is told why), and may add a route so the next such ticket starts without it. The mark is the fence between hubs
(`asking`, taken by one `UPDATE`), a turn that fails is tried again two minutes later, and what was decided is a
line in the conversation and the first line of the Run's trace.

**Retries and recovery.** Every step is written to be run again from the top: it looks at what is already true
(the VM exists, the branch is pushed, the merge request is open, a verdict on this commit is in) and does the rest.
A step that fails for a reason that may pass (a VM, the forge) is retried with backoff, `limits.step_retries`
times. A hub renews a lease on each Run it drives; a hub that dies stops renewing, and after `limits.lease_s` any
hub adopts the Run and runs its current step again. A new Run for the same Issue starts from the branch the last
one pushed.

| If this fails | Then |
| --- | --- |
| Hub process | Runs keep their rows; the restarted hub adopts them after the lease lapses. An agent's turn already under way in a VM keeps going; the adopted step sends a "you were interrupted, carry on" turn in the same conversation. |
| An agent VM | sosad restarts it (three times in ten minutes); the step retries. The work is on the VM's disk and, at each checkpoint and after each turn, on the branch. A VM that is gone is made again from the branch: what is lost is the work since the last checkpoint (section 4). |
| sosad | Boxes that were up come back when it restarts; steps retry meanwhile. |
| git VM | Steps that touch it retry; a Run fails after its retries with the forge's error, and can be run again. |
| db VM | The hub can do nothing and says so (503). Runs resume from their rows when it is back. It is the one component with no stand-in here: see Limits. |
| The model (key, credit) | The Run fails at once with that reason rather than waiting on a turn that cannot answer. |
| The reviewer never approves | After `review.rounds` the Run fails and the merge request stays open for a person. |

**Verified:** `bin/factory up` from nothing; a Run queued behind another on the same per-repository VM; the hub
killed with SIGKILL while a VM was being made, the Run adopted 60 s later and continued on the VM that had been
made; a Run failing immediately with a clear reason when there is no model key.

## 4. Streaming and persistence

**A link on the ticket.** When a run starts, and again when it ends, the hub puts a remote issue link on the Jira
ticket to `<hub>/#run=<id>`, the factory's page with that run selected and streaming. It is one link per ticket
(Jira's `globalId` is `factory=<id>&issue=<key>`), updated in place, so it points at the newest run. Opening it needs
the factory's key in that browser; the page asks for it and then lands on the run.

**Comments on the ticket.** With write-back on, the ticket also hears from the factory as the run goes: a comment when
the run is queued (only if it has to wait for a slot) or starts, when the merge request is opened, at each round of
review (and each push answering it), on a merge conflict, and when the run ends. Each is posted at most once per run
(a step run again after a failure, or a run picked up by a restarted hub, does not repeat it), and a comment that
fails is tried once and not retried. Text an agent wrote is quoted in a no-format block so Jira's markup leaves it
alone. Each comment is a `jira` line in the run's trace.

**A link for someone without the key.** "Share" on a run gives `<hub>/#share=<token>`: that run's trace, live or
finished, read-only, and nothing else of the factory ([`factory/share.py`](factory/share.py)). The token is a
random column on the Run's row, "Stop sharing" clears it, and the link's two reads (`GET /v1/shared/{token}` and
its `/stream`) are the same code as the owner's.

**One path.** The hub reads an agent's turn from sosad as it happens (`facts`, `delta`, `tool`, `done`) and writes
each event to `run_events` with the Run's next `seq`, taken from a counter on the Run's row under its lock, so the
trace is gapless and ordered. Text arrives a few characters at a time and is written in pieces of up to 0.4 s. The
same transaction does `NOTIFY run_events`.

**Low latency, reconnect, replay.** `GET /v1/runs/{id}/stream` is the trace table read forward: it sends every
event past the seq the client has, then waits for the notification and reads again. Each SSE event's `id` is its
seq, and `Last-Event-ID` resumes after it. So a reconnect, a second watcher, a hub restart and opening yesterday's
Run are the same read, with nothing lost and nothing repeated. If the listener connection is down, streams still
wake every 15 s and read, so the cost is latency, not correctness. The web client reads the stream with `fetch`, so
the token is a header and not in a URL.

**Durable traces.** The trace is in Postgres before any client sees it. sosad also keeps each box's own transcript.

**Durable workspace.** The workspace is a git branch on the git VM. After every turn the hub commits whatever is in
the working tree and pushes it; when a Run fails or is cancelled it does so once more before the VM goes.

**Checkpoints inside a turn.** A turn can run for an hour, and a VM can die at minute 55. So while the programmer's
turn runs, every `limits.checkpoint_s` seconds (120 unless set) the hub snapshots the working tree in the VM and
pushes it to the Run's branch ([`factory/checkpoint.py`](factory/checkpoint.py)): a commit whose parent is the
agent's HEAD and whose tree is the working tree, built in an index of its own so the agent's index, HEAD and files
are not written while it works. A VM made in place of a lost one checks that branch out, and the agent is told the
last commit is its uncommitted work as it stood. A turn that ends normally pushes the agent's own HEAD over the
checkpoint, so a Run that was never interrupted has none in its history. What a lost VM costs is the work since
the last checkpoint, not the turn. The
merge request, the reviewer's comments and verdicts, and the merge live on the forge.

**The pull request.** The hub opens it as the factory's programmer bot once the branch has a commit, with the
ticket and the agent's summary as its body. The reviewer comments and gives its verdict with the `mr` tool in its
box ([`stacks/_common/tools/mr`](stacks/_common/tools/mr)), which posts to the forge as the reviewer bot. The hub
takes the verdict from the forge, for the head commit only. The base branch is protected on the forge itself: no
pushes, one approval required, and only the factory's own account may merge.

**Verified:** replay from `Last-Event-ID` returns exactly the later events and then `end`; a direct push to `main`
from an agent's VM is refused by the forge; a merge without an approval is refused by the forge; request-changes
with an inline comment, then approve, then merge, through the `mr` tool and the hub's own forge client; a
programmer's token cannot submit a verdict.

**Verified:** a merged run shared from the page; with no key, its link returned the run and replayed all 32
events of its trace, then `end`; `Last-Event-ID` three back returned three; the link's token was refused (401) as
a factory's key, for the board, the factory and a cancel; a well-formed token that was never given out is a 404.

**Verified, a VM killed mid-turn** (KAN-15, a soak test that runs for four minutes; run 64): two minutes into the
programmer's turn, with the script written, the soak running and nothing committed, the hub pushed a checkpoint
to the branch. The programmer's VM was then deleted. The turn failed ("the mind closed the connection mid-turn"),
the run went back to `provisioning`, a new VM was made and cloned the branch about 25 s after the kill, and the
agent, told it had been interrupted, found `tools/soak.py` in the checkpoint commit, did not write it again, ran
the soak in full and finished. The reviewer approved and it merged: $0.10, eight minutes, of which the lost VM
cost the two already spent on the soak.

**Verified with real agents** (ticket TK-10, "slugify should strip accents", on the demo repository):

- The programmer read the repository, made the change with tests, and the hub opened merge request !2 (about 15 s).
- The reviewer, in its own VM, ran the tests and **requested changes**: the branch had committed `.pyc` files.
- The programmer was sent the review, removed them, added a `.gitignore`, and answered on the merge request.
- That run then failed on a bug in the hub (the reviewer's working tree wasn't reset before its second checkout).
  With the fix deployed, "Run again" made a second Run that **started from the branch the first had pushed**, the
  reviewer approved, and the hub merged. About 40 s and $0.06 for the second Run; $0.14 for the first.
- **From a real Jira Cloud site:** a webhook registered in Jira's settings; ticket KAN-4 created there (recorded,
  signature accepted), the orchestrator told "make it an agent per repo, please" with five repositories (it wrote
  one route per repository and per-repo grouping), the ticket moved to In Progress in Jira, and the run went
  code → changes requested (tabs and newlines weren't treated as word breaks) → fix → approved → merged, $0.16.
- The orchestrator, told "make it an agent per repo, please", read the factory's state, changed the grouping to
  `repo`, and the hub applied it as a new policy version.

---

## Beyond the prompt

Two things here are not among the four steps, and are written up in [docs/beyond-the-prompt.md](docs/beyond-the-prompt.md):

- **New projects, served.** Tell the orchestrator "start a guestbook web app": it makes a repository from a template,
  and every merge is deployed to a VM at an address of its own.
- **The factory builds itself.** This repository is one of a factory's own: a ticket against it is coded, reviewed
  and merged like any other, and the merge becomes the hub (the deploy is asked for once the ticket has been told of the merge, so the restart cannot cut that off), with a health check and a rollback. After the restart the deployer checks that `/health` says ok and names the new commit, that `/` and every script and stylesheet it refers to load, that `/privacy` answers and that `/v1/apps` answers JSON without a 5xx; any miss puts the old commit back. Each ticket in a deploy is told on Jira whether it went live or failed (and why).

## Limits, said plainly

- **A new factory does nothing with tickets** until its owner has told the orchestrator how to handle them (sign-up with Jira included).
- **One host, one hub.** The leases, the advisory-locked claim and `LISTEN/NOTIFY` are what several hubs need, and
  were written for that, but one hub is what runs. The db VM is a single Postgres with no replica; a snapshot of its
  disk is the backup. sosa's front door already spreads boxes over several hosts, which is how this grows past one
  machine for 300 engineers.
- **No nested virtualization here.** This host's CPU cannot nest, so the VMs are siblings under one sosad and the
  hub is a host process. On a host that can (sosa's EC2 layout), the same `factory.yaml` describes an orchestrator
  VM with the others inside it.
- **Jira is connected with one approval on Atlassian's page** (the "Connect Jira" button), when the hub has been
  given the OAuth app. The connection is one person's grant: the factory acts in Jira as that person, sees the
  projects they see, and loses the connection if they remove the app's access. The hub registers the webhook itself
  for the projects that person can see and renews it (Atlassian expires it after 30 days). Atlassian allows one webhook URL per person for an app's REST registrations ("Only a single URL per user is allowed to be registered via REST API"), so one person's grant can send webhooks to one factory only. Pasting a webhook URL and
  secret into Jira, with an API token, still works and is the way to have a service account act for the factory; a
  factory connected through OAuth ignores a pasted webhook's deliveries so no event is applied twice. Writing back to tickets (a comment, a transition) is on when a factory
  gives an API token in the page (checked against Jira when saved), and is otherwise skipped. The token is a
  person's, or a service account's (scopes `read:jira-work`, `write:jira-work`, `read:jira-user`), so the factory
  writes under its own name; a service account's goes through `api.atlassian.com` by the site's cloud id. A merged ticket
  moves to the status the factory names, or with none named to the site's done status. Both the comment and the
  move have been exercised against a real site.
  The progress comments (queued or started, merge request opened, each review round, a conflict) are posted at most once
  each, and one that fails is not retried: a run never waits on Jira.
- **A checkpoint saves files, not the agent's conversation.** The VM made in place of a lost one has the ticket and
  the branch, and not what the agent had worked out, so it reads its own work before going on. Only the
  programmer's turns are checkpointed; a reviewer's turn that is lost is run again.
- **The hub polls the forge** after each step instead of taking its webhooks, so a person's review on a merge
  request is not yet an input to a Run.
- **The forge's pages are public behind its sign-in** (`services.git.public_url`, a second hostname on the same
  tunnel). Each factory gets a read-only account for them, shown on its page; registration is off and nothing is
  visible without signing in. That account's password is one more plain column.
- **Secrets at rest** (webhook secrets, the forge bots' tokens, a Jira API token, the OAuth access and refresh tokens) are plain columns in the db VM; the OAuth app's client secret is in the hub's home.
- **Agents have no package registry.** The programmer's egress is the git VM only; a repository whose build fetches
  dependencies needs its registry named in the stack.
- **Served apps are public and share a parent domain** with the factory. Anyone with the address can use one,
  and it runs code an agent wrote, in a VM with no network and 1 GB. Cookies an app sets with a `Domain` are
  narrowed to its own name, but script in an app's page can still set a cookie for the parent domain, so a real
  deployment gives apps a domain of their own (`apps.domain`). The proxy carries no WebSockets and wants a
  content-length. A factory may have five apps; there is no way yet to delete one. Bring-your-own-domain is not
  written.
- **A shared run's link is its only check.** Whoever has it reads that run's trace, which is whatever the agents
  wrote and ran. The token is one more plain column, the two reads are not rate-limited, and a stream already open
  when sharing stops runs to its end.
- **Sign-up at `/join` is behind one shared password**, since every factory spends the host's model key. Signing up
  with Jira (`/oauth/jira/start`) is open to anyone with a Jira site, one factory per site, at most 3 an hour from
  one address and 20 a day on the host (counted in memory: a restart of the hub forgets them). There are no
  per-person accounts: a factory's key is its only credential, shown once.

## Run it

```sh
deploy/setup.sh                 # once: the factory's sosa home, the hub's venv, the user units
# put a Claude API key in ~/.sosa-factory/anthropic-key (mode 600); systemctl --user restart sosad-factory
bin/factory up                  # stacks, images, the db and git VMs, the schema, the invite code
systemctl --user enable --now factory-hub cloudflared-factory
```

Then give someone `/join` and the password (`bin/factory invite`, or `bin/factory invite --set ...`): they name a
factory and get its key, and its orchestrator VM is made at once. In the factory: add a repository from a template,
connect Jira, and tell the orchestrator how to route. Either press "Connect Jira", or paste the webhook URL and secret into Jira (Settings → System → WebHooks, issue created and updated).

For the button, the hub needs the app: an OAuth 2.0 integration made at developer.atlassian.com/console with the classic Jira
scopes `read:jira-work`, `write:jira-work`, `manage:jira-webhook` and `read:me` (the User identity API: who approved, so that person can sign in again), its callback URL set to `<public_url>/oauth/jira/callback`,
and its client id and secret in the hub's home as `jira-oauth.json` (`{"client_id": ..., "client_secret": ...}`, mode 600). Without
that file the hub runs as before and the page shows only the pasted way.

`bin/factory status` lists the factory's VMs and whether each is running. Without a Jira site,
`bin/factory emit URL SECRET KEY --summary ... [--twice]` sends a webhook shaped and signed as Jira Cloud's.

```sh
# the signature, the payload, the policy, Jira transitions, forge accounts, app names, templates, cookies
python3 -m unittest discover -s tests -v      # the app tests are skipped where PyYAML isn't installed
```

## Layout

```
factory.yaml            the topology
factory/                the hub: hub.py (HTTP), intake.py, engine.py (scheduler and steps), chat.py (orchestrator),
                        apps.py (served apps), selfdeploy.py (the hub's own code), share.py (a run's read-only link), checkpoint.py (the workspace saved mid-turn), policy.py, db.py, forge.py, jira.py, sosa.py, config.py, up.py, cli.py
stacks/                 what goes in each kind of VM: postgres, forge, programmer, reviewer, orchestrator, app
                        (_common/tools: fwd and mr, shared by the programmer and the reviewer)
templates/              what a new repository can start from: python-web, static-site
web/                    the page: connect Jira, repositories, the orchestrator, tickets, a Run live
units/, deploy/         systemd user units and the one-time setup
demo/seed/              a small library a repository can start as (`POST /v1/repos {demo: true}`; not on the page)
docs/                   beyond-the-prompt.md: served apps, and the factory building itself
tests/                  unit tests: no VM, database or network needed
```

## License

MIT. See [LICENSE](LICENSE).
