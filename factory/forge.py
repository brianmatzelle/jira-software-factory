"""forge.py: the git VM's API (Forgejo). Stdlib only.

The forge is the authority for code: what is on a branch, whether a merge request is open, what the reviewer's
verdict on its head commit is, whether it merged. The hub reads those from here every time it needs them and
never from its own memory of what an agent said it did.
"""
import base64
import json
import secrets
import urllib.error
import urllib.parse
import urllib.request


class ForgeError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Forge:
    def __init__(self, url, token=None):
        self.url, self.token = url.rstrip("/"), token

    def as_(self, token):
        return Forge(self.url, token)

    def call(self, method, path, body=None, basic=None, raw=False, binary=False, timeout=60):
        data = None if body is None else json.dumps(body).encode()
        h = {"Content-Type": "application/json", "Accept": "application/json"}
        if basic:
            h["Authorization"] = "Basic " + base64.b64encode(f"{basic[0]}:{basic[1]}".encode()).decode()
        elif self.token:
            h["Authorization"] = f"token {self.token}"
        req = urllib.request.Request(self.url + "/api/v1" + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                got = r.read()
        except urllib.error.HTTPError as e:
            raise ForgeError(e.code, f"forge {method} {path}: {e.code} {e.read().decode(errors='replace')[:300]}")
        except OSError as e:
            raise ForgeError(503, f"the git VM didn't answer {method} {path} ({e})")
        if binary:
            return got
        if raw:
            return got.decode(errors="replace")
        return json.loads(got) if got else {}

    def healthy(self):
        try:
            urllib.request.urlopen(self.url + "/api/healthz", timeout=5).read()
            return True
        except OSError:
            return False

    # -- a factory's corner of the forge (the admin's token)
    def make_org(self, org):
        try:
            self.call("POST", "/orgs", {"username": org, "visibility": "private"})
        except ForgeError as e:
            if e.status not in (409, 422):
                raise

    def make_bot(self, name):
        """A user with a token of its own -> the token. The password is thrown away: the token is how it signs in."""
        pw = secrets.token_urlsafe(24)
        self.call("POST", "/admin/users", {"username": name, "email": f"{name}@factory.invalid", "password": pw,
                                           "must_change_password": False})
        got = self.call("POST", f"/users/{name}/tokens", {"name": "factory", "scopes": ["write:repository", "write:issue", "read:user"]},
                        basic=(name, pw))
        return got["sha1"]

    def make_viewer(self, org, name):
        """A person's sign-in for the forge's pages: read-only on everything in the org -> its password."""
        pw = secrets.token_urlsafe(12)
        try:
            self.call("POST", "/admin/users", {"username": name, "email": f"{name}@factory.invalid", "password": pw, "must_change_password": False})
        except ForgeError as e:
            if e.status not in (409, 422):
                raise
            self.call("PATCH", f"/admin/users/{name}", {"login_name": name, "source_id": 0, "password": pw, "must_change_password": False})
        teams = self.call("GET", f"/orgs/{org}/teams")
        team = next((t for t in teams if t["name"] == "viewers"), None) or self.call("POST", f"/orgs/{org}/teams", {
            "name": "viewers", "permission": "read", "includes_all_repositories": True,
            "units": ["repo.code", "repo.pulls", "repo.issues"]})
        self.call("PUT", f"/teams/{team['id']}/members/{name}")
        return pw

    def account(self, name=None, uid=None):
        """An account as it is now -> {"id", "login"}, or None when there is none. By id it is found whatever a person
        has renamed it to; by name the forge follows the redirect a rename leaves behind (which doesn't last forever)."""
        try:
            if uid:
                got = self.call("GET", f"/users/search?uid={int(uid)}").get("data") or []
                u = next((x for x in got if x.get("id") == int(uid)), None)
            else:
                u = self.call("GET", f"/users/{urllib.parse.quote(name)}")
        except ForgeError as e:
            if e.status != 404:
                raise
            u = None
        return {"id": u["id"], "login": u["login"]} if u else None

    def make_repo(self, org, name, description="", writers=()):
        r = self.call("POST", f"/orgs/{org}/repos", {"name": name, "description": description, "private": True,
                                                    "auto_init": True, "default_branch": "main"})
        for u in writers:
            self.call("PUT", f"/repos/{org}/{name}/collaborators/{u}", {"permission": "write"})
        return r

    def migrate_repo(self, org, name, clone_addr, description="", writers=()):
        r = self.call("POST", "/repos/migrate", {"clone_addr": clone_addr, "repo_owner": org, "repo_name": name,
                                                 "description": description, "private": True, "service": "git"}, timeout=600)
        for u in writers:
            self.call("PUT", f"/repos/{org}/{name}/collaborators/{u}", {"permission": "write"})
        return r

    def protect(self, path, base, merger, pushers=()):
        """Nobody pushes to the base branch (but `pushers`, when given), and only the factory's own account merges into it."""
        body = {"rule_name": base, "branch_name": base, "enable_push": bool(pushers), "enable_merge_whitelist": True,
                "merge_whitelist_usernames": [merger], "required_approvals": 1, "block_on_rejected_reviews": True}
        if pushers:
            body.update(enable_push_whitelist=True, push_whitelist_usernames=list(pushers))
        try:
            self.call("POST", f"/repos/{path}/branch_protections", body)
        except ForgeError as e:
            if e.status not in (403, 409, 422):
                raise

    def commit_files(self, path, branch, files, message):
        """Several files in one commit on a branch that exists. files: {path: text}."""
        ops = []
        for fp, text in files.items():
            op = "create"
            try:
                cur = self.call("GET", f"/repos/{path}/contents/{urllib.parse.quote(fp)}?ref={branch}")
                op = "update"
            except ForgeError as e:
                if e.status != 404:
                    raise
                cur = None
            o = {"operation": op, "path": fp, "content": base64.b64encode(text.encode()).decode()}
            if cur:
                o["sha"] = cur["sha"]
            ops.append(o)
        return self.call("POST", f"/repos/{path}/contents", {"branch": branch, "message": message, "files": ops})

    def head(self, path, branch):
        """The commit a branch is at."""
        return self.call("GET", f"/repos/{path}/branches/{urllib.parse.quote(branch, safe='')}")["commit"]["id"]

    def commits_between(self, path, base_sha, head):
        """The commits on head that base_sha doesn't have, oldest first: [{"sha", "message"}]."""
        d = self.call("GET", f"/repos/{path}/compare/{base_sha}...{urllib.parse.quote(head, safe='')}")
        return [{"sha": c["sha"], "message": (c.get("commit") or {}).get("message", "")} for c in reversed(d.get("commits") or [])]

    def archive(self, path, sha):
        """The repository at a commit, as .tar.gz bytes (one top directory)."""
        return self.call("GET", f"/repos/{path}/archive/{sha}.tar.gz", binary=True, timeout=120)

    # -- merge requests
    def pr_for(self, path, branch):
        for p in self.call("GET", f"/repos/{path}/pulls?state=all&limit=50"):
            if p["head"]["ref"] == branch and (p["state"] == "open" or p.get("merged")):
                return p
        return None

    def open_pr(self, path, branch, base, title, body):
        return self.call("POST", f"/repos/{path}/pulls", {"head": branch, "base": base, "title": title, "body": body})

    def pr(self, path, n):
        return self.call("GET", f"/repos/{path}/pulls/{n}")

    def comment(self, path, n, body):
        return self.call("POST", f"/repos/{path}/issues/{n}/comments", {"body": body})

    def reviews(self, path, n):
        return self.call("GET", f"/repos/{path}/pulls/{n}/reviews")

    def review_comments(self, path, n, review_id):
        return self.call("GET", f"/repos/{path}/pulls/{n}/reviews/{review_id}/comments")

    def verdict(self, path, n, reviewer, head_sha):
        """The reviewer's newest verdict on this exact commit: ("approved" | "changes", review) or (None, None).
        A verdict on an older commit is not a verdict on this one."""
        best = None
        for rv in self.reviews(path, n):
            if rv.get("user", {}).get("login") != reviewer or rv.get("state") not in ("APPROVED", "REQUEST_CHANGES"):
                continue
            if rv.get("commit_id") and head_sha and rv["commit_id"] != head_sha:
                continue
            if rv.get("dismissed") or rv.get("stale"):
                continue
            if best is None or rv["id"] > best["id"]:
                best = rv
        if best is None:
            return None, None
        return ("approved" if best["state"] == "APPROVED" else "changes"), best

    def merge(self, path, n, title):
        return self.call("POST", f"/repos/{path}/pulls/{n}/merge",
                         {"Do": "squash", "MergeTitleField": title, "delete_branch_after_merge": True}, timeout=120)
