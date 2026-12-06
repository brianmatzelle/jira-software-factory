"""checkpoint.py: the workspace on the git VM while a turn is still running. Pure: it only writes a shell script.

A turn can be an hour. Without this the branch is pushed when the turn ends, so a VM lost at minute 55 takes 55
minutes of work with it. With it, every `limits.checkpoint_s` seconds the hub runs `script` in the programmer's
VM: the working tree as it stands, committed and pushed to the run's branch. A VM made to replace a lost one checks
that branch out (engine.py, `prepare`), so what is lost is what was done since the last checkpoint.

What the script may and may not touch, since the agent is working in the same directory at the same moment:

- It builds the snapshot in an index of its own (GIT_INDEX_FILE), so the agent's index, its staged changes, HEAD
  and the working tree are not written. It only adds objects, and moves the branch on the remote.
- The snapshot is a commit whose parent is the agent's HEAD and whose tree is the working tree (what `git add -A`
  would take: untracked files too, ignored ones not). When nothing is uncommitted it is HEAD itself.
- It is not in the agent's history. If the turn ends normally the hub pushes the agent's own HEAD over it, so a run
  that was never interrupted has no checkpoint commits. If a new VM starts from one, it is the branch's last commit.
- Nothing new since the last checkpoint, nothing done yet at all, or a HEAD the remote's branch already is (a VM
  that has just started from a checkpoint) pushes nothing and prints `same`.
"""
import shlex

STATE = ".git/factory-checkpoint"            # "<branch> <head> <tree>" of the last one pushed from this clone
INDEX = ".git/factory-checkpoint-index"


def message(issue_key):
    return f"{issue_key}: checkpoint (uncommitted work, saved by the factory mid-turn)"


def script(branch, base, issue_key):
    """-> a bash script for the repository's directory. Prints the commit pushed, or `same`."""
    b, base_ref = shlex.quote(branch), shlex.quote(f"origin/{base}")
    return f"""set -e
export GIT_INDEX_FILE={INDEX}
head=$(git rev-parse HEAD)
git read-tree HEAD
git add -A
tree=$(git write-tree)
now={b}" $head $tree"
if [ "$now" = "$(cat {STATE} 2>/dev/null)" ]; then echo same; exit 0; fi
if [ "$tree" = "$(git rev-parse 'HEAD^{{tree}}')" ]; then
  if [ "$(git rev-list --count {base_ref}..HEAD)" = 0 ]; then echo same; exit 0; fi
  sha=$head
else
  sha=$(git commit-tree "$tree" -p "$head" -m {shlex.quote(message(issue_key))})
fi
if [ "$sha" = "$(git rev-parse -q --verify refs/remotes/origin/{b} 2>/dev/null)" ]; then echo "$now" > {STATE}; echo same; exit 0; fi
git push -q -f origin "$sha:refs/heads/"{b}
echo "$now" > {STATE}
echo "$sha"
"""
