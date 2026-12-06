"""factory: the command.

    factory up [--rebake STACK|all]     make the host match factory.yaml: stacks, images, the db and git VMs, the schema
    factory status                      the daemon and every VM
    factory serve                       the hub (factory-hub.service runs this)
    factory invite [--set PASSWORD]     the sign-up password: what a person types at /join to make a factory and get its key
    factory self FACTORY [--name NAME] [--manual]
                                        this checkout becomes a repository of that factory, and this hub its served app:
                                        a merge to main is tested and deployed here, the hub restarted, and put back if
                                        it isn't healthy. --manual: a merge waits for 'Deploy' on the factory's page.
    factory self-deploy                 the deployer for that (factory-selfdeploy.service runs this)
    factory emit URL SECRET KEY [--status S] [--summary T] [--description T] [--project P] [--labels a,b]
                 [--components a,b] [--from S] [--twice] [--id ID]
                                        send a signed Jira webhook, shaped as Jira Cloud sends them, to URL.
                                        --twice sends the same delivery again, as a retry would.
"""
import argparse
import sys


def main(argv=None):
    ap = argparse.ArgumentParser(prog="factory", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    u = sub.add_parser("up")
    u.add_argument("--rebake", action="append", default=[])
    sub.add_parser("help")
    sub.add_parser("status")
    sub.add_parser("serve")
    iv = sub.add_parser("invite")
    iv.add_argument("--set", dest="set_to")
    sf = sub.add_parser("self")
    sf.add_argument("factory")
    sf.add_argument("--name", default="software-factory")
    sf.add_argument("--manual", action="store_true")
    sub.add_parser("self-deploy")
    e = sub.add_parser("emit")
    e.add_argument("url")
    e.add_argument("secret")
    e.add_argument("key")
    e.add_argument("--status", default="In Progress")
    e.add_argument("--from", dest="frm", default="To Do")
    e.add_argument("--summary", default="A ticket from the emitter")
    e.add_argument("--description", default="")
    e.add_argument("--project")
    e.add_argument("--type", default="Task")
    e.add_argument("--labels", default="")
    e.add_argument("--components", default="")
    e.add_argument("--twice", action="store_true")
    e.add_argument("--id")
    a = ap.parse_args(argv)
    if a.cmd in (None, "help"):
        print(__doc__.strip())
        return 0
    if a.cmd == "emit":
        from . import jira
        return jira.emit(a)
    from . import config  # needs PyYAML, which help doesn't
    cfg = config.load()
    if a.cmd == "up":
        from . import up
        return up.up(cfg, rebake=a.rebake)
    if a.cmd == "status":
        from . import up
        return up.status(cfg)
    if a.cmd == "invite":
        if a.set_to:
            if len(a.set_to) < 8:
                print("factory: a password of at least 8 characters", file=sys.stderr)
                return 2
            config.write_secret(cfg, "invite", a.set_to)
            print(f"set; give people {cfg['hub']['public_url']}/join and the password")
            return 0
        print(config.read_secret(cfg, "invite") or "(none yet: factory up makes one)")
        return 0
    if a.cmd == "self":
        from . import selfdeploy
        return selfdeploy.adopt(cfg, a.factory, a.name, not a.manual)
    if a.cmd == "self-deploy":
        from . import selfdeploy
        return selfdeploy.serve(cfg)
    if a.cmd == "serve":
        from . import hub
        return hub.serve(cfg)


if __name__ == "__main__":
    sys.exit(main() or 0)
