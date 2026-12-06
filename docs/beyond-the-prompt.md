# Beyond the prompt

Neither of these is one of the prompt's four steps; the [README](../README.md) answers those. They are what the factory grew into while it was being used: it serves what it builds, and it builds itself.

## Beyond the prompt: new projects, served

Not one of the four steps; it is what makes the loop visible from outside. Tell the orchestrator "start a
guestbook web app" and a ticket later there is a page at an address of its own.

- **New repositories from templates.** The orchestrator has a second thing it can ask for besides the policy:
  `policy new-repo NAME --template T`. As with the policy, the agent only writes a request in its VM; when its
  turn ends the hub makes the repository with the code the API uses (`POST /v1/repos {template}`), so the same
  checks and limits apply, and then applies the policy, which may route to it. `templates/` holds what a
  repository can start from: `python-web` and `static-site`.
- **A template is a contract.** `sh run` listens on `$PORT`, `GET /healthz` answers 200, `sh test` passes, and
  nothing comes from the network (Python's standard library only). It is written in the repository's README, so
  the programmer and the reviewer read it like any other convention of the repository.
- **Served apps are rows the hub converges on** (`apps.py`), the way runs are. An app has `want_sha` and
  `live_sha`. A merge sets `want_sha` to the base branch's head; the deployer, under a lease, fetches that commit
  from the git VM as an archive, unpacks it in the app's VM, and has the VM's keeper start it beside the live
  version and swap only when `/healthz` answers. A version that will not start leaves the one before it serving
  and the row `failed` with the reason. `$DATA_DIR` in the VM survives deploys.
- **The app's VM** (`fac-app`) has no network and no credential: the hub hands it code, it never fetches any.
- **Its address** is `https://<repo>-<factory>.<apps.domain>`: one DNS record per app, made by the hub with
  `cloudflared` and pointed at the factory's tunnel, never overwriting a record that exists. The hub passes a
  request for that name to the VM's port; nothing of the hub's own is served under an app's name.
- **In the trace.** The run's last lines are `deploying 139dee6f27 to https://...` and `live at https://...`, and
  the Jira comment carries the address.

Why not Terraform: there is no cloud API under this, only VMs behind a local socket, and Postgres already holds
the desired state. A second tool would have kept a second copy of it.

**Verified:** asked in the chat for a guestbook; the orchestrator made the repository from `python-web` and a route
for Jira project `GB` in one turn, and the starting page was live 30 s later. Ticket GB-1 (form, `POST /sign`,
entries newest first, kept in `DATA_DIR`): coded, approved, merged and live at its address 100 s after the
webhook, $0.19. Signed through the public address; the entry was still there after another deploy. A commit
whose `run` exits was asked for directly: the row went `failed` with the keeper's reason, the address kept
answering 200 from the version before, and "Deploy again" brought it back to `live`. The reviewer VM's first
turn in that run failed once on a fresh VM (`Permission denied: /usr/local/bin/claude`) and passed on the step's
retry. The repository list's new markup on the factory page has not been looked at in a browser.

## The factory builds itself

This repository can be one of a factory's own. `bin/factory self FACTORY` pushes the host's checkout to the git VM
as `software-factory`, protects `main` like any other (the hub's own account may also push, for a fix made by
hand), and makes it the one served app of kind `self`, at the hub's own address. From then a ticket routed to it
is coded, reviewed and merged like any other, and the merge becomes the hub. `/health` names the commit the hub
runs, which is how to see that a deploy took. The factory's page lists the merged tickets waiting for a deploy, each linked to its ticket and merge request.

- **Not by the hub.** An app's merge goes into a VM with nothing in it. This one becomes a host process that holds
  the DSN and the forge's admin token, and it restarts the thing that would report on it. So a second process
  does it ([`factory/selfdeploy.py`](../factory/selfdeploy.py), `factory-selfdeploy.service`), from the same row
  (`want_sha`, `live_sha`).
- **Before the checkout moves:** only a fast-forward of a clean checkout is taken; the commit's unit tests and an
  import of the hub are run in a worktree with the hub's Python; runs under way get up to five minutes to finish.
- **After:** `factory up` when `stacks/` or `factory.yaml` changed, the hub restarted, and `/health` must say ok
  three times. A hub that keeps crashing (three systemd restarts) is given up on at once, not after 90 seconds, and
  the row's reason carries the last line the hub logged; a hub that starts but is not healthy still gets 90
  seconds. If not, the checkout goes back to the commit before, the hub is restarted on that, and the row is
  `failed` with the reason. "Deploy again" on the page tries again.
- **`--manual`** makes a merge wait for "Deploy main" on the factory's page. Without it, an agent's change that
  another agent approved runs on the host with no person having read it: the tests and the health check catch a
  hub that won't start, not one that starts and does the wrong thing.
- The deployed commit is pushed to the checkout's `self.mirror` remote, so the copy outside the factory follows.
- **Not undone by a rollback:** schema changes (they only add), and whatever a bad commit did while it ran.
  `units/` are installed by `deploy/setup.sh`, not by a deploy. The agents' VMs have no database, so a programmer
  can run the unit tests but not the hub.
