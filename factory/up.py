"""up.py: make the host match factory.yaml. Idempotent: every step looks first and does only what is missing.

    1. the stacks: rendered from stacks/ with the yaml's addresses, and given to the factory's sosad
    2. the images: one bake per stack that has none (minutes each, once)
    3. the service VMs, in the yaml's order: created, started, their app live, on the host port the yaml names
    4. the database VM: a role and a database for the hub, the DSN kept in the hub's home; the schema
    5. the git VM: an administrator account for the hub, its token kept in the hub's home
"""
import json
import os
import secrets
import shutil
import sys
import time

from . import config, sosa

STACK_DIRS = {"fac-postgres": "postgres", "fac-forge": "forge", "fac-programmer": "programmer",
              "fac-reviewer": "reviewer", "fac-orchestrator": "orchestrator", "fac-app": "app"}
USES_FORGE = ("fac-programmer", "fac-reviewer")


def say(msg):
    print(msg, flush=True)


def render_stacks(cfg):
    """stacks/<dir> -> <hub home>/stacks/<name>, with the yaml's addresses in place of @PLACEHOLDERS@."""
    src, out = os.path.join(config.REPO, "stacks"), config.home_file(cfg, "stacks")
    subs = {"@FORGE_UPSTREAM@": f"127.0.0.1:{cfg['services']['git']['host_port']}",
            "@FORGE_ROOT_URL@": forge_root(cfg),
            "@FORGEJO_VERSION@": str(cfg.get("forgejo_version") or "15.0.12")}
    paths = {}
    for name, d in STACK_DIRS.items():
        dst = os.path.join(out, name)
        shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(os.path.join(src, d), dst)
        os.makedirs(os.path.join(dst, "tools"), exist_ok=True)
        if name in USES_FORGE:
            for t in os.listdir(os.path.join(src, "_common", "tools")):
                shutil.copy(os.path.join(src, "_common", "tools", t), os.path.join(dst, "tools", t))
        if name == "fac-orchestrator":
            shutil.copy(os.path.join(config.REPO, "factory", "policy.py"), os.path.join(dst, "tools", "policylib.py"))
        for root, _, files in os.walk(dst):
            for fn in files:
                p = os.path.join(root, fn)
                if fn in ("stack.toml", "bake.sh"):
                    text = open(p).read()
                    for k, v in subs.items():
                        text = text.replace(k, v)
                    open(p, "w").write(text)
                if fn in ("bake.sh", "facts.sh") or os.path.basename(root) == "tools":
                    os.chmod(p, 0o755)
        paths[name] = dst
    return paths


def bake(d, name):
    say(f"baking {name} (once; a few minutes)")
    done = None
    for ev in d.bake(name):
        if "line" in ev:
            say("   " + str(ev["line"]))
        if "done" in ev or "error" in ev:
            done = ev
    if not done or done.get("error") or not done.get("done"):
        raise SystemExit(f"the bake of {name} failed: {done}")


def ensure_service(cfg, d, key):
    s = cfg["services"][key]
    b = d.box(s["box"])
    if b is None:
        say(f"{s['box']}: creating ({s['stack']}, {s['mem']}, {s['cpus']} vcpu, {s['disk']})")
        b = d.create(s["box"], s["stack"], mem=s["mem"], cpus=s["cpus"], disk=s["disk"], idle=0, owner="")
    elif not b.get("running"):
        say(f"{s['box']}: starting")
        b = d.start(s["box"])
    want = f"http://127.0.0.1:{s['host_port']}"
    got = (b.get("preview") or {}).get(str(s["port"]))
    if got != want:
        raise SystemExit(f"{s['box']}: its port {s['port']} is at {got} on the host, and factory.yaml says {want}. "
                         f"Set services.{key}.host_port to match, or delete the box and run up again.")
    app = b.get("app") or {}
    if not (app.get("live") or {}).get("healthy") and not app.get("healthy"):
        say(f"{s['box']}: loading its app")
        r = d.exec(s["box"], ["/opt/sosa/bin/sosa-app", "load"], timeout=300)
        if r.get("rc") != 0:
            raise SystemExit(f"{s['box']}: the app didn't start: {(r.get('stdout') or r.get('stderr') or '')[-500:]}")
    say(f"{s['box']}: up, {want} -> {s['port']} in the VM")


def ensure_database(cfg, d):
    from . import db as dbmod
    s = cfg["services"]["db"]
    dsn = config.read_secret(cfg, "dsn")
    if not dsn:
        pw = secrets.token_urlsafe(24)
        sql = (f"DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'factory') THEN CREATE ROLE factory LOGIN; END IF; END $$;\n"
               f"ALTER ROLE factory PASSWORD '{pw}';\n"
               f"SELECT 'CREATE DATABASE factory OWNER factory' WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'factory') \\gexec\n")
        d.sh(s["box"], "/opt/sosa/stack/tools/sql", user="sosa", stdin=sql, timeout=60)
        dsn = f"host=127.0.0.1 port={s['host_port']} dbname=factory user=factory password={pw}"
        config.write_secret(cfg, "dsn", dsn)
        say("database: role and database made; the DSN is in the hub's home")
    database = dbmod.DB(dsn, size=1)
    for i in range(20):
        try:
            database.migrate()
            break
        except Exception as e:  # noqa: BLE001  the VM's proxy may not be listening for a second after the load
            if i == 19:
                raise SystemExit(f"database: the schema couldn't be applied: {e}")
            time.sleep(1)
    say("database: schema in place")


def forge_root(cfg):
    return (cfg["services"]["git"].get("public_url") or "http://127.0.0.1:3000").rstrip("/") + "/"


def ensure_root_url(cfg, d):
    """The forge's ROOT_URL is the address people see its pages at. A box's settings are its own, so a change in
    the yaml is put in place here, and the box restarted once. Agents still reach it at 127.0.0.1:3000 in their VMs."""
    box, want = cfg["services"]["git"]["box"], forge_root(cfg)
    have = d.sh(box, "sed -n 's/^ROOT_URL = //p' /srv/forge/app.ini", user="sosa", timeout=30).strip()
    if have == want:
        return
    d.sh(box, f"sed -i 's|^ROOT_URL = .*|ROOT_URL = {want}|' /srv/forge/app.ini", user="sosa", timeout=30)
    d.stop(box); d.start(box)
    say(f"git: its pages are now at {want}")


def ensure_forge(cfg, d):
    s = cfg["services"]["git"]
    ensure_root_url(cfg, d)
    if config.read_secret(cfg, "forge.json"):
        return say("git: the hub's account is already there")
    fj = "/opt/sosa/stack/tools/fj"
    out = d.sh(s["box"], f"{fj} admin user list 2>/dev/null | awk 'NR>1 {{print $2}}'", user="sosa", timeout=60)
    if "factory" not in out.split():
        d.sh(s["box"], f"{fj} admin user create --admin --username factory --email factory@factory.invalid --random-password >/dev/null",
             user="sosa", timeout=60)
    tok = d.sh(s["box"], f"{fj} admin user generate-access-token --username factory --token-name hub-{secrets.token_hex(3)} --scopes all --raw",
               user="sosa", timeout=60).strip().splitlines()[-1].strip()
    config.write_secret(cfg, "forge.json", json.dumps({"admin": "factory", "token": tok}))
    say("git: the hub's administrator account made; its token is in the hub's home")


def up(cfg, rebake=()):
    d = sosa.Daemon(cfg["sosa"]["home"])
    h = d.health()
    say(f"sosad: answering at {d.sock} (relay {'on' if h.get('relay') else 'OFF: no Claude key yet, agents cannot think'})")
    for name, path in render_stacks(cfg).items():
        d.add_stack(path)
    have = {(i.get("stack") or i.get("name")) for i in (d.images().get("images") or [])}
    for name in STACK_DIRS:
        if name not in have or name in rebake or "all" in rebake:
            bake(d, name)
    for key in cfg["services"]:
        ensure_service(cfg, d, key)
    ensure_database(cfg, d)
    ensure_forge(cfg, d)
    if not config.read_secret(cfg, "invite"):
        config.write_secret(cfg, "invite", secrets.token_urlsafe(9))
    say(f"invite code (to make a factory): {config.read_secret(cfg, 'invite')}")
    say("up.")


def status(cfg):
    d = sosa.Daemon(cfg["sosa"]["home"])
    try:
        h = d.health()
    except sosa.SosaError as e:
        return say(f"sosad: {e}")
    say(f"sosad: up, relay {'on' if h.get('relay') else 'off'}")
    for b in d.boxes().get("boxes") or []:
        say(f"  {b.get('name'):<28} {b.get('stack'):<18} {'running' if b.get('running') else ('asleep' if b.get('asleep') else 'stopped')}")


if __name__ == "__main__":
    sys.exit(up(config.load()))
