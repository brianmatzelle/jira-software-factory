"""config.py: factory.yaml, read once. Paths are expanded; nothing else is inferred."""
import os

import yaml

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def expand(p):
    return os.path.abspath(os.path.expanduser(p))


def load(path=None):
    path = path or os.environ.get("FACTORY_CONFIG") or os.path.join(REPO, "factory.yaml")
    with open(path) as f:
        c = yaml.safe_load(f)
    c["hub"]["home"] = expand(c["hub"]["home"])
    c["sosa"]["home"] = expand(c["sosa"]["home"])
    c.setdefault("capacity", {}).setdefault("runs", 3)
    lim = c.setdefault("limits", {})
    lim.setdefault("review_rounds", 3)
    lim.setdefault("step_retries", 2)
    lim.setdefault("lease_s", 60)
    lim.setdefault("checkpoint_s", 120)             # how often a programmer's turn is checkpointed to its branch; 0 for never
    os.makedirs(c["hub"]["home"], mode=0o700, exist_ok=True)
    return c


def home_file(cfg, name):
    return os.path.join(cfg["hub"]["home"], name)


def read_secret(cfg, name, default=None):
    try:
        with open(home_file(cfg, name)) as f:
            return f.read().strip()
    except OSError:
        return default


def write_secret(cfg, name, text):
    p = home_file(cfg, name)
    fd = os.open(p + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text.strip() + "\n")
    os.replace(p + ".tmp", p)


def forge_url(cfg):
    return f"http://127.0.0.1:{cfg['services']['git']['host_port']}"
