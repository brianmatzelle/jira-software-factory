"""Which commit a checkout is on. Standard library only, so it imports (and is tested) anywhere."""
import subprocess


def commit_of(path, timeout=5):
    """The full sha of HEAD in the git checkout at `path`, or None if git is missing, `path` is not a checkout,
    or the command fails or times out. Never raises."""
    try:
        r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    sha = r.stdout.strip()
    return sha if r.returncode == 0 and sha else None
