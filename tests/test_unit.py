"""The parts with no VM and no database under them: the webhook's signature and shape, and the routing policy.

    python3 -m unittest discover -s tests -v
"""
import base64
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "factory"))
import gitinfo  # noqa: E402
import jira  # noqa: E402
import jiraconn  # noqa: E402
import jiraoauth as jo  # noqa: E402
import policy  # noqa: E402
import welcome  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
try:
    from factory import apps  # noqa: E402  needs PyYAML (the hub's venv has it)
except ImportError:
    apps = None


class Signature(unittest.TestCase):
    def sig(self, secret, raw):
        return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()

    def test_good(self):
        self.assertTrue(jira.verify("s3cret", b'{"a":1}', self.sig("s3cret", b'{"a":1}')))

    def test_wrong_secret_body_or_shape(self):
        raw = b'{"a":1}'
        self.assertFalse(jira.verify("other", raw, self.sig("s3cret", raw)))
        self.assertFalse(jira.verify("s3cret", b'{"a":2}', self.sig("s3cret", raw)))
        for bad in (None, "", "sha256", "sha1=" + "0" * 40, "sha256=zz"):
            self.assertFalse(jira.verify("s3cret", raw, bad))

    def test_dedupe_key_is_jiras_id_else_the_bytes(self):
        self.assertEqual(jira.dedupe_key({"x-atlassian-webhook-identifier": "abc"}, b"x"), "abc")
        self.assertEqual(jira.dedupe_key({}, b"x"), jira.dedupe_key({}, b"x"))
        self.assertNotEqual(jira.dedupe_key({}, b"x"), jira.dedupe_key({}, b"y"))


class Parse(unittest.TestCase):
    def test_emitted_payload_round_trips(self):
        p = jira.payload_for("PAY-7", "In Progress", "To Do", "Refunds fail", "Fix it", labels=["factory"], components=["api"])
        ev = jira.parse(json.loads(json.dumps(p)))
        self.assertEqual((ev["issue"]["key"], ev["issue"]["project"], ev["status_to"], ev["status_from"]), ("PAY-7", "PAY", "In Progress", "To Do"))
        self.assertEqual((ev["issue"]["labels"], ev["issue"]["components"], ev["issue"]["status"]), (["factory"], ["api"], "In Progress"))
        self.assertTrue(ev["issue"]["url"].endswith("/browse/PAY-7"))

    def _ev(self, snapshot, items=None):
        p = {"webhookEvent": "jira:issue_updated", "issue": {"key": "A-1", "fields": {"status": {"name": snapshot}}}}
        if items is not None:
            p["changelog"] = {"items": items}
        return jira.parse(p)

    def test_changelog_beats_a_stale_snapshot(self):
        ev = self._ev("To Do", [{"field": "status", "fieldId": "status", "fromString": "To Do", "toString": "In Progress"}])
        self.assertEqual((ev["issue"]["status"], ev["status_to"], ev["status_from"]), ("In Progress", "In Progress", "To Do"))

    def test_created_event_capital_status(self):
        ev = self._ev("To Do", [{"field": "Status", "fieldId": "status", "toString": "To Do"}])
        self.assertEqual((ev["issue"]["status"], ev["status_to"]), ("To Do", "To Do"))

    def test_status_found_without_field_id(self):
        ev = self._ev("To Do", [{"field": "Status", "fromString": "To Do", "toString": "In Progress"}])
        self.assertEqual((ev["issue"]["status"], ev["status_to"]), ("In Progress", "In Progress"))

    def test_no_changelog_uses_snapshot(self):
        ev = self._ev("Done")
        self.assertEqual((ev["issue"]["status"], ev["status_to"]), ("Done", None))

    def test_other_fields_only_uses_snapshot(self):
        ev = self._ev("Done", [{"field": "summary", "fieldId": "summary", "fromString": "a", "toString": "b"}])
        self.assertEqual((ev["issue"]["status"], ev["status_to"]), ("Done", None))

    def test_no_issue(self):
        self.assertIsNone(jira.parse({"webhookEvent": "project_created"}))
        self.assertIsNone(jira.parse([]))

    def test_description_as_a_document(self):
        adf = {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "one"}]},
                                          {"type": "paragraph", "content": [{"type": "text", "text": "two"}]}]}
        ev = jira.parse({"issue": {"key": "A-1", "fields": {"description": adf}}})
        self.assertEqual(ev["issue"]["description"], "one\ntwo")


class Policy(unittest.TestCase):
    REPOS = ["payments-api", "web"]
    P = {"trigger": {"status": "In Progress", "labels": ["factory"]}, "grouping": "repo",
         "routes": [{"name": "payments", "match": {"projects": ["PAY"], "components": ["api"]}, "repo": "payments-api"},
                    {"name": "web", "match": {"labels": ["frontend"]}, "repo": "web", "grouping": "ticket"}]}

    def issue(self, **kw):
        return {"key": "PAY-1", "project": "PAY", "type": "Bug", "summary": "s", "labels": ["factory"], "components": ["api"],
                "status": "In Progress", **kw}

    def test_valid_and_normalized(self):
        clean, problems = policy.validate(self.P, self.REPOS)
        self.assertEqual(problems, [])
        self.assertEqual(clean["review"], {"rounds": 3})
        self.assertEqual(policy.validate(clean, self.REPOS), (clean, []))      # a fixed point: what is stored validates to itself

    def test_refusals(self):
        for bad, needle in (({"grouping": "herd"}, "grouping"), ({"routes": [{"name": "a", "repo": "nope"}]}, "no repository"),
                            ({"surprise": 1}, "unknown keys"), ({"default_repo": "nope"}, "default_repo"),
                            ({"review": {"rounds": 0}}, "rounds"), ({"routes": [{"name": "a", "repo": "web", "match": {"summary": "("}}]}, "regular"),
                            ({"routes": [{"name": "a", "repo": "web"}, {"name": "a", "repo": "web"}]}, "two routes")):
            _, problems = policy.validate(bad, self.REPOS)
            self.assertTrue(any(needle in p for p in problems), (bad, problems))
        self.assertEqual(policy.validate("x", self.REPOS)[0], None)

    def test_first_route_that_fits_wins(self):
        p, _ = policy.validate(self.P, self.REPOS)
        self.assertEqual(policy.route(p, self.issue()), {"repo": "payments-api", "route": "payments", "grouping": "repo"})
        self.assertEqual(policy.route(p, self.issue(components=["db"], labels=["Frontend"]))["repo"], "web")      # case is ignored
        self.assertIsNone(policy.route(p, self.issue(project="OPS", components=[])))
        p["default_repo"] = "web"
        self.assertEqual(policy.route(p, self.issue(project="OPS", components=[]))["repo"], "web")

    def test_trigger_needs_the_status_and_every_label(self):
        p, _ = policy.validate(self.P, self.REPOS)
        self.assertTrue(policy.triggers(p, self.issue(status="in progress")))
        self.assertFalse(policy.triggers(p, self.issue(status="To Do")))
        self.assertFalse(policy.triggers(p, self.issue(labels=[])))

    def test_a_programmer_per_repository_unless_told_otherwise(self):
        clean, problems = policy.validate({}, self.REPOS)
        self.assertEqual((problems, clean["grouping"], policy.DEFAULT["grouping"]), ([], "repo", "repo"))
        # a ticket the orchestrator placed by hand: no route, the policy's grouping, so the repository's own VM
        placed = policy.assigned(clean, "web")
        self.assertEqual(placed, {"repo": "web", "route": None, "grouping": "repo"})
        self.assertEqual(policy.group_key(placed, "A-1", 1), policy.group_key(policy.assigned(clean, "web"), "A-2", 1))
        self.assertNotEqual(policy.group_key(placed, "A-1", 1), policy.group_key(policy.assigned(clean, "payments-api"), "A-1", 1))
        by_route = policy.assigned({**clean, "grouping": "route"}, "web")     # no route to share: a VM of its own
        self.assertEqual(policy.group_key(by_route, "A-1", 1), "ticket:A-1:1")

    def test_grouping_decides_who_shares_a_vm(self):
        repo = {"repo": "web", "route": "web", "grouping": "repo"}
        self.assertEqual(policy.group_key(repo, "A-1", 1), policy.group_key(repo, "A-2", 1))
        ticket = {**repo, "grouping": "ticket"}
        self.assertNotEqual(policy.group_key(ticket, "A-1", 1), policy.group_key(ticket, "A-2", 1))
        self.assertNotEqual(policy.group_key(ticket, "A-1", 1), policy.group_key(ticket, "A-1", 2))


class Placing(unittest.TestCase):
    """The orchestrator's own tool, as it runs in its VM: a waiting ticket is sent to a repository or set aside."""

    def setUp(self):
        import importlib.machinery
        import importlib.util
        import tempfile
        self.dir = tempfile.mkdtemp()
        sys.modules["policylib"] = policy                      # in the VM the stack ships policy.py under this name
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "stacks", "orchestrator", "tools", "policy")
        loader = importlib.machinery.SourceFileLoader("policy_tool", path)
        self.tool = importlib.util.module_from_spec(importlib.util.spec_from_loader("policy_tool", loader))
        loader.exec_module(self.tool)
        self.tool.STATE, self.tool.POLICY, self.tool.ASKED = (os.path.join(self.dir, n) for n in ("state.json", "policy.json", "requests.json"))
        with open(self.tool.STATE, "w") as f:
            json.dump({"repos": [{"name": "demo-notes"}, {"name": "demo-tasks"}], "templates": [{"name": "python-web"}],
                       "waiting_for_you": [{"key": "KAN-7", "summary": "notes #1: add a note"}, {"key": "KAN-8", "summary": "?"}]}, f)

    def run_tool(self, *argv):
        import contextlib
        import io
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                self.tool.place(argv[0], list(argv[1:])) if argv[0] in ("assign", "hold") else self.tool.new_repo(list(argv[1:]))
        except SystemExit as e:
            return str(e.code)
        return out.getvalue()

    def asked(self):
        if not os.path.exists(self.tool.ASKED):
            return []
        with open(self.tool.ASKED) as f:
            return json.load(f)

    def test_assign_and_hold(self):
        self.assertIn("goes to demo-notes", self.run_tool("assign", "kan-7", "demo-notes", "--why", "its title says notes"))
        self.assertEqual(self.asked(), [{"assign": "KAN-7", "repo": "demo-notes", "why": "its title says notes"}])
        self.assertIn("set aside", self.run_tool("hold", "KAN-8", "--why", "no repository is about this"))
        self.run_tool("assign", "KAN-7", "demo-tasks")          # said again: the last word counts, once
        self.assertEqual(self.asked(), [{"hold": "KAN-8", "why": "no repository is about this"},
                                        {"assign": "KAN-7", "repo": "demo-tasks", "why": ""}])

    def test_refusals(self):
        self.assertIn("isn't waiting", self.run_tool("assign", "KAN-99", "demo-notes"))
        self.assertIn("no repository named", self.run_tool("assign", "KAN-7", "nope"))
        self.assertIn("say why", self.run_tool("hold", "KAN-7"))
        self.assertEqual(self.asked(), [])

    def test_a_new_repository_in_the_same_turn(self):
        self.run_tool("assign", "KAN-7", "demo-notes")
        self.assertIn("asked for", self.run_tool("new-repo", "demo-weather", "--template", "python-web"))
        self.assertIn("goes to demo-weather", self.run_tool("assign", "KAN-8", "demo-weather"))
        self.assertEqual([r.get("name") or r.get("assign") for r in self.asked()], ["KAN-7", "demo-weather", "KAN-8"])


class Transition(unittest.TestCase):
    TS = [{"id": "11", "name": "Start", "to": {"name": "In Progress", "statusCategory": {"key": "indeterminate"}}},
          {"id": "21", "name": "Reject", "to": {"name": "Won't do", "statusCategory": {"key": "done"}}},
          {"id": "31", "name": "Finish", "to": {"name": "Done", "statusCategory": {"key": "done"}}}]

    def test_named_by_status_or_by_transition(self):
        self.assertEqual(jira.pick_transition(self.TS, "done")["id"], "31")
        self.assertEqual(jira.pick_transition(self.TS, "Reject")["id"], "21")
        self.assertIsNone(jira.pick_transition(self.TS, "Shipped"))

    def test_unnamed_goes_to_the_done_status(self):
        self.assertEqual(jira.pick_transition(self.TS)["id"], "31")
        self.assertEqual(jira.pick_transition(self.TS[:2])["id"], "21")
        self.assertIsNone(jira.pick_transition(self.TS[:1]))


class WhereJiraIsCalled(unittest.TestCase):
    def test_a_persons_token_at_the_site_a_service_accounts_through_the_gateway(self):
        site = {"site": "https://x.atlassian.net/", "email": "a@b.c", "token": "t"}
        self.assertEqual(jira.Client(site).base, "https://x.atlassian.net")
        self.assertEqual(jira.Client({**site, "cloud_id": "abc"}).base, "https://api.atlassian.com/ex/jira/abc")


class Account(unittest.TestCase):
    """A renamed forge account is still found: by its id, or by the old name's redirect."""

    def forge(self, answers):
        from factory import forge as forgemod
        f = forgemod.Forge("http://forge.invalid", "t")
        def call(method, path, *a, **k):
            got = answers.get(path)
            if got is None:
                raise forgemod.ForgeError(404, "not found")
            return got
        f.call = call
        return f

    def test_by_id(self):
        f = self.forge({"/users/search?uid=11": {"data": [{"id": 11, "login": "cowboy"}]}, "/users/search?uid=12": {"data": []}})
        self.assertEqual(f.account(uid=11), {"id": 11, "login": "cowboy"})
        self.assertIsNone(f.account(uid=12))

    def test_by_name(self):
        f = self.forge({"/users/f1-view": {"id": 11, "login": "cowboy"}})
        self.assertEqual(f.account(name="f1-view"), {"id": 11, "login": "cowboy"})
        self.assertIsNone(f.account(name="gone"))


class Pending(unittest.TestCase):
    RUNS = [{"key": "KAN-10", "run": 3, "pr_number": 3, "pr_url": "/o/r/pulls/3", "issue_url": "http://j/KAN-10"},
            {"key": "KAN-1", "run": 1, "pr_number": 1, "pr_url": "/o/r/pulls/1", "issue_url": None},
            {"key": "KAN-11", "run": 4, "pr_number": 4, "pr_url": "/o/r/pulls/4", "issue_url": None}]

    def pending(self, msgs, runs=None):
        from factory.pending import pending
        return pending([{"sha": f"s{i}", "message": m} for i, m in enumerate(msgs)], self.RUNS if runs is None else runs)

    def test_two_tickets_and_one_by_hand(self):
        p = self.pending(["KAN-10: a (!3)\n", "fix by hand\n", "KAN-11: b (!4)\n"])
        self.assertEqual([t["key"] for t in p["tickets"]], ["KAN-10", "KAN-11"])
        self.assertEqual(p["tickets"][0]["sha"], "s0")
        self.assertEqual(p["others"], 1)

    def test_a_cut_title_still_matches(self):
        self.assertEqual(self.pending(["KAN-11: " + "x" * 240])["tickets"][0]["key"], "KAN-11")

    def test_keys_do_not_match_by_prefix(self):
        p = self.pending(["KAN-10: a\n"], [self.RUNS[1]])
        self.assertEqual((p["tickets"], p["others"]), ([], 1))
        p = self.pending(["KAN-1: a\n"], [self.RUNS[0]])
        self.assertEqual((p["tickets"], p["others"]), ([], 1))

    def test_newest_run_of_a_ticket(self):
        runs = [{**self.RUNS[0], "run": 2, "pr_number": 2}, self.RUNS[0]]
        self.assertEqual(self.pending(["KAN-10: a\n"], runs)["tickets"][0]["pr_number"], 3)

    def test_nothing(self):
        self.assertEqual(self.pending([]), {"tickets": [], "others": 0})

    def test_commits_between_is_oldest_first(self):
        from factory import forge as forgemod
        f = forgemod.Forge("http://forge.invalid", "t")
        seen = []
        def call(method, path, *a, **k):
            seen.append(path)
            return {"total_commits": 2, "commits": [{"sha": "b", "commit": {"message": "KAN-2: y\n"}}, {"sha": "a", "commit": {"message": "KAN-1: x\n"}}]}
        f.call = call
        self.assertEqual(f.commits_between("o/r", "live", "main"), [{"sha": "a", "message": "KAN-1: x\n"}, {"sha": "b", "message": "KAN-2: y\n"}])
        self.assertEqual(seen, ["/repos/o/r/compare/live...main"])


@unittest.skipIf(apps is None, "PyYAML isn't installed here")
class Apps(unittest.TestCase):
    def test_an_address_is_one_label_and_unique_per_repository(self):
        self.assertEqual(apps.host_for("weather", "f12345678", "example.com"), "weather-f12345678.example.com")
        a, b = apps.host_for("a.b", "f12345678", "example.com"), apps.host_for("a-b", "f12345678", "example.com")
        self.assertNotEqual(a, b)
        for h in (a, b, apps.host_for("x" * 40, "f12345678", "example.com")):
            label = h.split(".")[0]
            self.assertRegex(label, r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
        self.assertLessEqual(len(apps.box_for("x" * 40, "f12345678")), 32)

    def test_templates_keep_the_contract(self):
        ts = apps.templates()
        self.assertTrue({"python-web", "static-site"} <= set(ts))
        for t in ts.values():
            if t["app"]:
                self.assertIn("run", t["files"])
                self.assertIn("test", t["files"])
                self.assertIn("healthz", "".join(t["files"].values()))
            self.assertNotIn("template.json", t["files"])
        self.assertIn("# guestbook", apps.fill(ts["python-web"]["files"]["README.md"], "guestbook", "Sign it."))

    def test_an_apps_cookie_is_for_its_own_name(self):
        self.assertEqual(apps.strip_cookie_domain("sid=1; Path=/; Domain=example.com; HttpOnly"), "sid=1; Path=/; HttpOnly")
        self.assertEqual(apps.strip_cookie_domain("sid=1"), "sid=1")


@unittest.skipIf(apps is None, "PyYAML isn't installed here")
class SelfDeploy(unittest.TestCase):
    def test_only_stacks_and_the_topology_mean_factory_up(self):
        from factory import selfdeploy
        self.assertTrue(selfdeploy.needs_up(["README.md", "stacks/programmer/brief.md"]))
        self.assertTrue(selfdeploy.needs_up(["factory.yaml"]))
        self.assertFalse(selfdeploy.needs_up(["factory/hub.py", "web/app.js", "tests/stacks/x", "docs/factory.yaml"]))

    def test_the_forge_token_is_in_gits_environment_not_its_arguments(self):
        from factory import selfdeploy
        env = selfdeploy.git_env("factory", "t0ken")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "http.extraHeader")
        self.assertEqual(base64.b64decode(env["GIT_CONFIG_VALUE_0"].split()[-1]).decode(), "factory:t0ken")

    def test_a_pusher_is_named_only_when_asked_for(self):
        from factory import forge as fg
        sent = []
        f = fg.Forge("http://forge.invalid", "t")
        f.call = lambda method, path, body=None, **k: sent.append(body) or {}
        f.protect("o/r", "main", "factory")
        f.protect("o/r", "main", "factory", pushers=("factory",))
        self.assertFalse(sent[0]["enable_push"])
        self.assertNotIn("push_whitelist_usernames", sent[0])
        self.assertEqual(sent[1]["push_whitelist_usernames"], ["factory"])
        self.assertEqual(sent[1]["merge_whitelist_usernames"], ["factory"])


    def test_crash_looping_is_three_restarts_above_the_baseline(self):
        from factory.selfdeploy import crash_looping
        self.assertTrue(crash_looping(0, 3))
        self.assertFalse(crash_looping(0, 2))
        self.assertTrue(crash_looping(5, 8))
        self.assertFalse(crash_looping(None, 9))
        self.assertFalse(crash_looping(0, None))

    def test_last_words_skip_systemds_own_lines(self):
        from factory.selfdeploy import last_words
        u = "factory-hub.service"
        text = ("Traceback (most recent call last):\n  File \"x.py\", line 1, in <module>\nRuntimeError: boom\n\n"
                f"{u}: Main process exited, code=exited, status=1/FAILURE\n{u}: Failed with result 'exit-code'.\n"
                f"{u}: Scheduled restart job, restart counter is at 4.\nStopped factory hub.\nStarted factory hub.\n")
        self.assertEqual(last_words(text, u), "RuntimeError: boom")
        self.assertEqual(last_words("x" * 300 + "\n", u), "x" * 200)
        self.assertIsNone(last_words("", u))
        self.assertIsNone(last_words(None, u))
        self.assertIsNone(last_words(f"{u}: Failed.\nStarted factory hub.\n", u))

    def test_restarts_is_an_integer_or_none_and_never_raises(self):
        from unittest import mock
        from factory import selfdeploy
        me = selfdeploy.Self.__new__(selfdeploy.Self)
        ok = lambda out, rc=0: mock.Mock(stdout=out, returncode=rc)  # noqa: E731
        for out, want in ((ok("4\n"), 4), (ok("x\n"), None), (ok("", 1), None)):
            with mock.patch("subprocess.run", return_value=out):
                self.assertEqual(me.restarts(), want)
        with mock.patch("subprocess.run", side_effect=FileNotFoundError):
            self.assertIsNone(me.restarts())


class Help(unittest.TestCase):
    def test_help_prints_usage_and_exits_zero(self):
        import contextlib
        import io
        from factory import cli
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(["help"])
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue().strip(), cli.__doc__.strip())
        out2 = io.StringIO()
        with contextlib.redirect_stdout(out2):
            cli.main([])
        self.assertEqual(out.getvalue(), out2.getvalue())


class RemoteLinkTests(unittest.TestCase):
    def test_body(self):
        b = jira.remote_link("https://h/#run=5", "T", "factory=f&issue=K-1")
        self.assertEqual(b["globalId"], "factory=f&issue=K-1")
        self.assertEqual(b["object"]["url"], "https://h/#run=5")
        self.assertEqual(b["object"]["title"], "T")
        self.assertIs(b["object"]["status"]["resolved"], False)
        self.assertNotIn("summary", b["object"])
        self.assertEqual(b["application"]["type"], "cc.starting.factory")
        self.assertEqual(b["relationship"], "built by")

    def test_summary_and_resolved(self):
        b = jira.remote_link("u", "t", "g", summary="s", resolved=True)
        self.assertEqual(b["object"]["summary"], "s")
        self.assertIs(b["object"]["status"]["resolved"], True)

    def test_run_url_and_global_id(self):
        self.assertEqual(jira.run_url("https://hub.example/", 12), "https://hub.example/#run=12")
        self.assertEqual(jira.link_global_id("f68ed0ae1", "KAN-9"), "factory=f68ed0ae1&issue=KAN-9")


class CommitOf(unittest.TestCase):
    def test_not_a_checkout(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(gitinfo.commit_of(d))

    def test_missing_directory(self):
        self.assertIsNone(gitinfo.commit_of("/nonexistent/nowhere"))

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_checkout(self):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["git", "init", "-q", d], check=True)
            subprocess.run(["git", "-C", d, "-c", "user.name=t", "-c", "user.email=t@example.com",
                            "commit", "-q", "--allow-empty", "-m", "one"], check=True)
            want = subprocess.run(["git", "-C", d, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            self.assertEqual(gitinfo.commit_of(d), want)
            self.assertEqual(len(want), 40)


class Share(unittest.TestCase):
    def test_a_token_is_long_random_and_well_formed(self):
        from factory import share
        a, b = share.new_token(), share.new_token()
        self.assertNotEqual(a, b)
        self.assertTrue(share.well_formed(a) and len(a) == 36)

    def test_what_is_not_a_token_never_reaches_the_database(self):
        from factory import share
        for bad in (None, "", 7, "shr_", "shr_" + "a" * 31, "shr_" + "a" * 33, "fct_" + "a" * 32, "shr_" + "a" * 31 + "'", "shr_" + "a" * 31 + "/"):
            self.assertFalse(share.well_formed(bad), bad)

    def test_the_link_shows_the_run_and_not_the_factorys_insides(self):
        from factory import share
        row = {"id": 62, "issue": "KAN-13", "summary": "s", "factory": "Starting", "state": "merged", "attempt": 1, "repo": "r", "branch": "b",
               "pr_number": 6, "rounds": 1, "error": None, "cost_usd": 0.2, "queued_at": 1, "started_at": 2, "finished_at": 3,
               "box": "vm-1", "reviewer_box": "vm-2", "pr_url": "/f/r/pulls/6", "share_token": "shr_x", "factory_id": "f1", "group_key": "repo:r"}
        out = share.public(row)
        self.assertEqual(set(out), set(share.PUBLIC))
        for hidden in ("box", "reviewer_box", "pr_url", "share_token", "factory_id", "group_key"):
            self.assertNotIn(hidden, out)
        self.assertEqual((out["issue"], out["state"], out["factory"]), ("KAN-13", "merged", "Starting"))


class Checkpoint(unittest.TestCase):
    """The script, run with git as it would be in the programmer's VM: a clone, its remote, an agent mid-change."""

    def git(self, *a, cwd=None):
        return subprocess.run(["git", *a], cwd=cwd or self.work, check=True, capture_output=True, text=True).stdout.strip()

    def checkpoint(self, cwd=None):
        from factory import checkpoint
        r = subprocess.run(["bash", "-c", checkpoint.script("factory/kan-1", "main", "KAN-1")], cwd=cwd or self.work, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip().split()[-1]

    def write(self, name, text):
        with open(os.path.join(self.work, name), "w") as f:
            f.write(text)

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.origin, self.work = os.path.join(self.d, "origin.git"), os.path.join(self.d, "work")
        os.environ.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
        self.git("init", "-q", "--bare", "-b", "main", self.origin, cwd=self.d)
        self.git("clone", "-q", self.origin, self.work, cwd=self.d)
        self.write("a.txt", "one\n")
        self.write(".gitignore", "*.pyc\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "start")
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")
        self.git("fetch", "-q", "origin")
        self.git("checkout", "-q", "-B", "factory/kan-1", "origin/main")

    def remote(self):
        out = self.git("ls-remote", self.origin, "refs/heads/factory/kan-1", cwd=self.d)
        return out.split()[0] if out else None

    def test_nothing_done_yet_pushes_nothing(self):
        self.assertEqual(self.checkpoint(), "same")
        self.assertIsNone(self.remote())

    def test_uncommitted_work_reaches_the_remote_and_the_agents_git_state_is_untouched(self):
        self.write("a.txt", "one\ntwo\n")                 # changed, not staged
        self.write("b.txt", "new\n")                        # untracked
        self.write("c.txt", "staged\n")
        self.git("add", "c.txt")                            # staged by the agent
        self.write("junk.pyc", "x")                         # ignored
        head, status = self.git("rev-parse", "HEAD"), self.git("status", "--porcelain")
        sha = self.checkpoint()
        self.assertEqual(self.remote(), sha)
        self.assertEqual((self.git("rev-parse", "HEAD"), self.git("status", "--porcelain")), (head, status))
        self.assertEqual(self.git("rev-parse", sha + "^"), head)
        self.assertEqual(sorted(self.git("ls-tree", "-r", "--name-only", sha).split()), [".gitignore", "a.txt", "b.txt", "c.txt"])
        self.assertEqual(self.git("show", sha + ":a.txt"), "one\ntwo")
        self.assertIn("KAN-1: checkpoint", self.git("log", "-1", "--format=%s", sha))

    def test_a_vm_made_in_place_of_a_lost_one_starts_from_the_checkpoint(self):
        self.write("a.txt", "one\ntwo\n")
        self.git("commit", "-q", "-am", "the agent's own commit")
        self.write("b.txt", "half done\n")
        sha = self.checkpoint()
        fresh = os.path.join(self.d, "fresh")              # what engine.prepare does in a new VM
        self.git("clone", "-q", self.origin, fresh, cwd=self.d)
        self.git("checkout", "-q", "-f", "-B", "factory/kan-1", "origin/factory/kan-1", cwd=fresh)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=fresh), sha)
        with open(os.path.join(fresh, "b.txt")) as f:
            self.assertEqual(f.read(), "half done\n")
        self.assertEqual(self.git("log", "--format=%s", "origin/main..HEAD", cwd=fresh).split("\n")[1], "the agent's own commit")
        self.assertEqual(self.checkpoint(cwd=fresh), "same")       # the new VM has nothing to say until there is new work
        with open(os.path.join(fresh, "b.txt"), "w") as f:
            f.write("carried on\n")
        self.assertEqual(self.git("rev-parse", self.checkpoint(cwd=fresh) + "^", cwd=fresh), sha)

    def test_nothing_new_since_the_last_one_pushes_nothing_and_new_work_does(self):
        self.write("b.txt", "1\n")
        first = self.checkpoint()
        self.assertEqual(self.checkpoint(), "same")
        self.write("b.txt", "2\n")
        second = self.checkpoint()
        self.assertNotIn(second, ("same", first))
        self.assertEqual(self.remote(), second)
        self.assertEqual(self.git("rev-parse", second + "^"), self.git("rev-parse", "HEAD"))   # not stacked on the first

    def test_committed_work_with_a_clean_tree_is_pushed_as_it_is(self):
        self.write("a.txt", "one\ntwo\n")
        self.git("commit", "-q", "-am", "done")
        self.assertEqual(self.checkpoint(), self.git("rev-parse", "HEAD"))
        self.assertEqual(self.remote(), self.git("rev-parse", "HEAD"))

    def test_the_turns_own_push_replaces_the_checkpoint(self):
        self.write("b.txt", "wip\n")
        ck = self.checkpoint()
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "KAN-1: work in progress")      # engine.push, when the turn ends
        self.git("push", "-q", "-f", "origin", "HEAD:refs/heads/factory/kan-1")
        self.assertEqual(self.remote(), self.git("rev-parse", "HEAD"))
        self.assertNotIn(ck, self.git("rev-list", "HEAD").split())


APP = {"client_id": "cid-123", "client_secret": "s3cret/with+odd=chars"}


def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def jwt(secret=APP["client_secret"], alg="HS256", iss="cid-123", exp=2000, ctx=True, parts=3):
    claims = {"sub": "712020:x", "iss": iss, "exp": exp, "iat": exp - 900, "jti": "j"}
    if ctx:
        claims["context"] = {"cloudId": "cloud-1", "resourceType": "site"}
    h = b64u(json.dumps({"typ": "JWT", "alg": alg}).encode())
    c = b64u(json.dumps(claims).encode())
    sig = b64u(hmac.new(secret.encode(), f"{h}.{c}".encode(), hashlib.sha256).digest())
    return ".".join([h, c, sig][:parts])


class JiraOAuth(unittest.TestCase):
    def test_authorize_url(self):
        from urllib.parse import urlsplit, parse_qs
        u = jo.authorize_url("cid", "https://x.example/cb?a=b", "st.ate")
        self.assertTrue(u.startswith(jo.AUTHORIZE + "?"))
        self.assertIn("scope=read%3Ajira-work%20write%3Ajira-work", u)
        self.assertNotIn("+", u)
        q = {k: v[0] for k, v in parse_qs(urlsplit(u).query).items()}
        self.assertEqual(q, {"audience": "api.atlassian.com", "client_id": "cid", "scope": jo.SCOPES,
                             "redirect_uri": "https://x.example/cb?a=b", "state": "st.ate",
                             "response_type": "code", "prompt": "consent"})

    def test_state(self):
        s = jo.make_state("k", "fac-1", 1000)
        self.assertRegex(s, r"^[A-Za-z0-9_.-]+$")
        self.assertEqual(jo.read_state("k", s, 1000), "fac-1")
        self.assertEqual(jo.read_state("k", s, 1600), "fac-1")
        self.assertIsNone(jo.read_state("k", s, 1601))
        self.assertIsNone(jo.read_state("other", s, 1000))
        p, sig = s.split(".")
        self.assertIsNone(jo.read_state("k", p + "." + sig[:-2] + ("AA" if sig[-2:] != "AA" else "BB"), 1000))
        forged = b64u(json.dumps({"f": "fac-2", "e": 9999, "n": "x"}).encode())
        self.assertIsNone(jo.read_state("k", forged + "." + sig, 1000))
        for junk in ["", "x", "a.b", "a.b.c", None, 5, "....", "é.é"]:
            self.assertIsNone(jo.read_state("k", junk, 1000))
        self.assertNotEqual(s, jo.make_state("k", "fac-1", 1000))

    def test_exchange_refresh_tokens(self):
        seen = []
        ans = {"access_token": "A", "expires_in": 3600, "refresh_token": "R2", "scope": "x", "token_type": "Bearer"}
        call = lambda *a, **k: seen.append((a, k)) or ans  # noqa: E731
        self.assertIs(jo.exchange(APP, "code1", "https://x/cb", call=call), ans)
        self.assertEqual(seen[0][0], ("POST", jo.TOKEN, {"grant_type": "authorization_code", "client_id": "cid-123",
                                                          "client_secret": APP["client_secret"], "code": "code1", "redirect_uri": "https://x/cb"}))
        jo.refresh(APP, "R1", call=call)
        self.assertEqual(seen[1][0], ("POST", jo.TOKEN, {"grant_type": "refresh_token", "client_id": "cid-123",
                                                          "client_secret": APP["client_secret"], "refresh_token": "R1"}))
        self.assertEqual(jo.tokens(ans, 100), {"access_token": "A", "refresh_token": "R2", "expires_at": 3700})

    def test_resources(self):
        seen = []
        jo.resources("T", call=lambda *a, **k: seen.append((a, k)) or [])
        self.assertEqual(seen[0], (("GET", jo.RESOURCES), {"token": "T"}))

    def test_verify_delivery(self):
        v = lambda t, **k: jo.verify_delivery(APP, t, 2000, **k)  # noqa: E731
        self.assertEqual(v("Bearer " + jwt())["context"]["cloudId"], "cloud-1")
        self.assertIsNotNone(v("Bearer " + jwt(exp=1941)))
        self.assertIsNone(v("Bearer " + jwt(secret="nope")))
        self.assertIsNone(v("Bearer " + jwt(alg="none")))
        self.assertIsNone(v("Bearer " + jwt(alg="HS512")))
        self.assertIsNone(v("Bearer " + jwt(iss="other")))
        self.assertIsNone(v("Bearer " + jwt(exp=1939)))
        self.assertIsNone(v("Bearer " + jwt(ctx=False)))
        self.assertIsNone(v("Bearer " + jwt(parts=2)))
        self.assertIsNone(v("Basic " + jwt()))
        self.assertIsNone(v(jwt()))
        self.assertIsNone(v(None))
        self.assertIsNone(v("Bearer a.b.c"))

    def test_jql_for(self):
        self.assertEqual(jo.jql_for(["KAN", "OPS"]), "project in (KAN, OPS)")
        self.assertEqual(jo.jql_for(["KAN", 'X"Y', "a b"]), "project in (KAN)")
        self.assertIsNone(jo.jql_for([]))
        self.assertIsNone(jo.jql_for(['X"']))

    def test_register(self):
        seen = []

        def call(*a, **k):
            seen.append((a, k))
            return {"webhookRegistrationResult": [{"createdWebhookId": 7}]}
        self.assertEqual(jo.register("B", "T", "https://h/hook", "project in (KAN)", call=call), 7)
        self.assertEqual(seen[0][0], ("POST", "B/rest/api/3/webhook", {"url": "https://h/hook", "webhooks": [
            {"events": jo.EVENTS, "jqlFilter": "project in (KAN)"}]}))
        bad = lambda *a, **k: {"webhookRegistrationResult": [{"errors": ["nope"]}]}  # noqa: E731
        with self.assertRaises(jo.OAuthError) as e:
            jo.register("B", "T", "u", "j", call=bad)
        self.assertIn("nope", str(e.exception))

    def test_projects_pages(self):
        pages = [{"values": [{"key": "OPS"}], "isLast": False}, {"values": [{"key": "KAN"}], "isLast": True}]
        urls = []
        got = jo.projects("B", "T", call=lambda m, u, body=None, token=None: urls.append(u) or pages[len(urls) - 1])
        self.assertEqual(got, ["KAN", "OPS"])
        self.assertTrue(urls[1].endswith("maxResults=100&startAt=1"))

    def test_extend_unregister(self):
        seen = []
        self.assertEqual(jo.extend("B", "T", [1], call=lambda *a, **k: seen.append(a) or {"expirationDate": "2027-01-05T19:18:36.510-0500"}), 1799194716)
        jo.unregister("B", "T", [1], call=lambda *a, **k: seen.append(a))
        self.assertEqual(seen, [("PUT", "B/rest/api/3/webhook/refresh", {"webhookIds": [1]}),
                                ("DELETE", "B/rest/api/3/webhook", {"webhookIds": [1]})])

    def test_when(self):
        self.assertEqual(jo.when("2027-01-05T19:18:36.510-0500"), 1799194716)
        self.assertIsNone(jo.when("yesterday"))
        self.assertIsNone(jo.when(None))

    def test_client_oauth(self):
        c = jira.Client({"site": "https://s.atlassian.net", "email": "e", "token": "t",
                         "oauth": {"cloud_id": "cl", "access_token": "AT"}})
        self.assertEqual((c.base, c.auth, c.ok), (jira.GATEWAY + "cl", "Bearer AT", True))
        c = jira.Client({"oauth": {"cloud_id": "cl", "access_token": "AT"}})
        self.assertTrue(c.ok)
        c = jira.Client({"site": "https://s.atlassian.net", "email": "e", "token": "t", "oauth": {"cloud_id": "cl"}})
        self.assertTrue(c.auth.startswith("Basic "))
        self.assertEqual(c.base, "https://s.atlassian.net")
        c = jira.Client({"site": "https://s.atlassian.net/", "email": "e", "token": "t"})
        self.assertEqual((c.base, c.ok), ("https://s.atlassian.net", True))
        self.assertEqual(c.auth, "Basic " + base64.b64encode(b"e:t").decode())


class FakeDB:
    """One factory row in memory; the SQL is matched by its shape."""

    def __init__(self, j):
        self.row = json.dumps(j)
        self.writes = 0

    def tx(self):
        import contextlib
        return contextlib.nullcontext()

    def one(self, sql, *a):
        return {"jira": json.loads(self.row)}

    def q(self, sql, *a):
        self.writes += 1
        if "'{oauth,webhook}'" in sql:  # one key merged in, nothing beside it written
            j = self.jira
            wh = j["oauth"].setdefault("webhook", {})
            wh.update(json.loads(a[0]))
            self.row = json.dumps(j)
        else:
            self.row = a[0]
        return []

    @property
    def jira(self):
        return json.loads(self.row)


CONN_APP = {"client_id": "i", "client_secret": "s"}


def conn(exp, **extra):
    return {"done_transition": "Done", "token": "api", "oauth": {"cloud_id": "c", "site": "https://x.atlassian.net", "access_token": "old-a",
            "refresh_token": "old-r", "expires_at": exp, "connected_at": 1, "error": None}, **extra}


class JiraConn(unittest.TestCase):
    def test_due(self):
        self.assertTrue(jiraconn.due({"expires_at": 900}, 1000))
        self.assertTrue(jiraconn.due({"expires_at": 1100}, 1000))
        self.assertFalse(jiraconn.due({"expires_at": 5000}, 1000))
        self.assertTrue(jiraconn.due({}, 1000))

    def test_good_token_is_returned_untouched(self):
        db, calls = FakeDB(conn(5000)), []
        got = jiraconn.fresh(db, CONN_APP, "f", 1000, refresh=lambda *a: calls.append(a))
        self.assertEqual(got, db.jira)
        self.assertEqual((calls, db.writes), ([], 0))

    def test_due_token_is_refreshed_and_stored(self):
        db, calls = FakeDB(conn(1050)), []

        def rf(app, tok):
            calls.append(tok)
            return {"access_token": "new-a", "refresh_token": "new-r", "expires_in": 3600}
        got = jiraconn.fresh(db, CONN_APP, "f", 1000, refresh=rf)
        self.assertEqual(calls, ["old-r"])
        oa = db.jira["oauth"]
        self.assertEqual((oa["access_token"], oa["refresh_token"], oa["expires_at"]), ("new-a", "new-r", 4600))
        self.assertEqual((db.jira["done_transition"], db.jira["token"], oa["cloud_id"]), ("Done", "api", "c"))
        self.assertEqual(got, db.jira)

    def test_refused_refresh_marks_the_connection(self):
        db = FakeDB(conn(1050))

        def rf(app, tok):
            raise jo.OAuthError(403, "x" * 300)
        self.assertIsNone(jiraconn.fresh(db, CONN_APP, "f", 1000, refresh=rf))
        oa = db.jira["oauth"]
        self.assertEqual(oa["error"], "Atlassian no longer accepts this connection (" + "x" * 150 + "); connect again")
        self.assertEqual((oa["access_token"], oa["refresh_token"]), ("old-a", "old-r"))
        self.assertIsNone(jiraconn.fresh(db, CONN_APP, "f", 1000, refresh=rf))  # an errored connection isn't tried again

    def test_other_failures_raise_and_change_nothing(self):
        db = FakeDB(conn(1050))
        before = db.row

        def rf(app, tok):
            raise jo.OAuthError(503, "down")
        with self.assertRaises(jo.OAuthError):
            jiraconn.fresh(db, CONN_APP, "f", 1000, refresh=rf)
        self.assertEqual((db.row, db.writes), (before, 0))

    def test_no_oauth_or_no_app(self):
        self.assertIsNone(jiraconn.fresh(FakeDB({"token": "t"}), CONN_APP, "f", 1000))
        self.assertIsNone(jiraconn.fresh(FakeDB(conn(5000)), None, "f", 1000))


def bearer(secret, **over):
    def seg(o):
        return base64.urlsafe_b64encode(json.dumps(o).encode()).rstrip(b"=").decode()
    claims = {"iss": "i", "exp": 5000, "context": {"cloudId": "c"}, **over}
    head = seg({"alg": "HS256", "typ": "JWT"})
    body = seg(claims)
    sig = base64.urlsafe_b64encode(hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
    return f"Bearer {head}.{body}.{sig}"


class FakeApi:
    OAuthError = jo.OAuthError

    def __init__(self, keys=("OPS", "KAN"), fail=None, ext=None):
        self.keys, self.fail, self.ext, self.calls = list(keys), fail, ext, []

    def projects(self, base, token):
        self.calls.append(("projects", base, token))
        return sorted(self.keys)

    def jql_for(self, keys):
        return jo.jql_for(keys)

    def register(self, base, token, url, jql):
        self.calls.append(("register", url, jql))
        if self.fail:
            raise self.fail
        return 7

    def extend(self, base, token, ids):
        self.calls.append(("extend", ids))
        return self.ext

    def unregister(self, base, token, ids):
        self.calls.append(("unregister", ids))


URL = "https://hub.example/hooks/jira/f"


class Webhook(unittest.TestCase):
    def test_plan(self):
        w = {"id": 1, "projects": ["KAN", "OPS"], "expires_at": 100 * 86400}
        keys = ["OPS", "KAN"]
        now = 50 * 86400
        self.assertEqual(jiraconn.plan(None, keys, now), "register")
        self.assertEqual(jiraconn.plan({"projects": keys, "expires_at": 10**9}, keys, now), "register")
        self.assertEqual(jiraconn.plan(w, ["KAN"], now), "register")
        self.assertEqual(jiraconn.plan(w, keys, 101 * 86400), "register")
        self.assertEqual(jiraconn.plan(w, keys, 95 * 86400), "extend")
        self.assertEqual(jiraconn.plan(w, keys, now), "keep")

    def test_register_first_time(self):
        db, api = FakeDB(conn(5000)), FakeApi()
        self.assertEqual(jiraconn.upkeep(db, CONN_APP, "f", URL, 1000, api=api), "register")
        self.assertIn(("register", URL, "project in (KAN, OPS)"), api.calls)
        self.assertFalse([c for c in api.calls if c[0] == "unregister"])
        self.assertEqual(db.jira["oauth"]["webhook"], {"id": 7, "projects": ["KAN", "OPS"], "expires_at": 1000 + 30 * 86400, "error": None})

    def test_register_replaces_old_after_new(self):
        c = conn(5000)
        c["oauth"]["webhook"] = {"id": 3, "projects": ["KAN"], "expires_at": 10**9, "error": None}
        db, api = FakeDB(c), FakeApi()
        jiraconn.upkeep(db, CONN_APP, "f", URL, 1000, api=api)
        names = [x[0] for x in api.calls]
        self.assertLess(names.index("register"), names.index("unregister"))
        self.assertIn(("unregister", [3]), api.calls)
        self.assertEqual(db.jira["oauth"]["webhook"]["id"], 7)

    def test_extend(self):
        c = conn(5000)
        c["oauth"]["webhook"] = {"id": 3, "projects": ["KAN", "OPS"], "expires_at": 1000 + 86400, "error": None}
        db, api = FakeDB(c), FakeApi(ext=123456)
        self.assertEqual(jiraconn.upkeep(db, CONN_APP, "f", URL, 1000, api=api), "extend")
        self.assertIn(("extend", [3]), api.calls)
        self.assertEqual(db.jira["oauth"]["webhook"]["expires_at"], 123456)
        api = FakeApi(ext=None)
        jiraconn.upkeep(db, CONN_APP, "f", URL, 1000, api=api)
        self.assertEqual(db.jira["oauth"]["webhook"]["expires_at"], 1000 + 30 * 86400)

    def test_keep_and_no_connection(self):
        c = conn(5000)
        c["oauth"]["webhook"] = {"id": 3, "projects": ["KAN", "OPS"], "expires_at": 10**9, "error": None}
        self.assertEqual(jiraconn.upkeep(FakeDB(c), CONN_APP, "f", URL, 1000, api=FakeApi()), "keep")
        self.assertIsNone(jiraconn.upkeep(FakeDB({"token": "t"}), CONN_APP, "f", URL, 1000, api=FakeApi()))

    def test_no_project(self):
        db = FakeDB(conn(5000))
        self.assertIsNone(jiraconn.upkeep(db, CONN_APP, "f", URL, 1000, api=FakeApi(keys=())))
        self.assertEqual(db.jira["oauth"]["webhook"]["error"], "this Jira account sees no project")

    def test_register_error_is_stored_not_raised(self):
        c = conn(5000)
        c["oauth"]["webhook"] = {"id": 3, "projects": ["KAN"], "expires_at": 10**9, "error": None}
        db = FakeDB(c)
        jiraconn.upkeep(db, CONN_APP, "f", URL, 1000, api=FakeApi(fail=jo.OAuthError(400, "x" * 300)))
        wh = db.jira["oauth"]["webhook"]
        self.assertEqual((wh["error"], wh["id"], wh["projects"]), ("x" * 200, 3, ["KAN"]))

    def test_tokens_untouched(self):
        db = FakeDB(conn(5000))
        jiraconn.upkeep(db, CONN_APP, "f", URL, 1000, api=FakeApi())
        oa = db.jira["oauth"]
        self.assertEqual((oa["access_token"], oa["refresh_token"], oa["expires_at"]), ("old-a", "old-r", 5000))


class Admit(unittest.TestCase):
    SECRET = "wh"
    RAW = b'{"a": 1}'

    def sig(self, secret=None):
        return {"x-hub-signature": "sha256=" + hmac.new((secret or self.SECRET).encode(), self.RAW, hashlib.sha256).hexdigest()}

    def admit(self, j, headers, app=CONN_APP):
        return jiraconn.admit(j, self.SECRET, headers, self.RAW, app, 1000)

    def test_pasted(self):
        self.assertEqual(self.admit(None, self.sig()), ("apply", None))
        self.assertEqual(self.admit(conn(5000), self.sig()), ("apply", None))
        self.assertEqual(self.admit(conn(5000), self.sig("other"))[0], "refuse")
        c = conn(5000)
        c["oauth"]["webhook"] = {"id": 3}
        self.assertEqual(self.admit(c, self.sig())[0], "ignore")
        self.assertEqual(self.admit(c, self.sig("other")), ("refuse", "X-Hub-Signature doesn't match this factory's secret"))

    def test_bearer(self):
        h = lambda **k: {"authorization": bearer("s", **k)}  # noqa: E731
        self.assertEqual(self.admit(conn(5000), h()), ("apply", None))
        self.assertEqual(self.admit(conn(5000), h(context={"cloudId": "elsewhere"}))[0], "refuse")
        self.assertEqual(self.admit(conn(5000), {"authorization": bearer("not-s")})[0], "refuse")
        self.assertEqual(self.admit(conn(5000), h(), app=None)[0], "refuse")
        self.assertEqual(self.admit({"token": "t"}, h())[0], "refuse")

    def test_neither(self):
        self.assertEqual(self.admit(conn(5000), {})[0], "refuse")
        self.assertEqual(self.admit(None, {"authorization": "Basic x"})[0], "refuse")


class Slim(unittest.TestCase):
    PEOPLE = ["Zed Zebra", "acct-9f8e7d", "zed@example.invalid", "Yan Yak", "acct-1a2b3c", "Xia Xerus"]

    def payload(self, desc="text"):
        who = lambda n, a, e: {"displayName": n, "accountId": a, "emailAddress": e}  # noqa: E731
        return {
            "timestamp": 1796602741000, "webhookEvent": "jira:issue_updated", "issue_event_type_name": "issue_generic",
            "user": who("Zed Zebra", "acct-9f8e7d", "zed@example.invalid"),
            "comment": {"author": who("Yan Yak", "acct-1a2b3c", "y@example.invalid"), "body": "Zed Zebra said"},
            "issue": {"id": "10066", "key": "KAN-20", "self": "https://x.atlassian.net/rest/api/2/issue/10066",
                      "fields": {"summary": "S", "description": desc, "labels": ["a"], "components": [{"name": "c", "id": "1"}],
                                 "project": {"key": "KAN", "name": "Kan", "id": "7"}, "issuetype": {"name": "Task", "id": "3"},
                                 "status": {"name": "To Do", "id": "1"},
                                 "reporter": who("Zed Zebra", "acct-9f8e7d", "zed@example.invalid"),
                                 "assignee": who("Yan Yak", "acct-1a2b3c", "y@example.invalid"),
                                 "creator": who("Zed Zebra", "acct-9f8e7d", "zed@example.invalid"),
                                 "customfield_10001": "Xia Xerus"}},
            "changelog": {"id": "5", "items": [
                {"field": "status", "fieldId": "status", "fieldtype": "jira", "from": "1", "to": "3",
                 "fromString": "To Do", "toString": "In Progress"},
                {"field": "assignee", "fieldId": "assignee", "from": "acct-1a2b3c", "to": "acct-9f8e7d",
                 "fromString": "Yan Yak", "toString": "Zed Zebra"}]},
        }

    def test_drops_people(self):
        s = jira.slim(self.payload())
        self.assertIs(s["_slim"], True)
        for k in ("user", "comment"):
            self.assertNotIn(k, s)
        for k in ("reporter", "assignee", "creator", "customfield_10001"):
            self.assertNotIn(k, s["issue"]["fields"])
        self.assertEqual(s["changelog"]["items"], [{"field": "status", "fieldId": "status", "fromString": "To Do", "toString": "In Progress"}])
        dumped = json.dumps(s)
        for name in self.PEOPLE:
            self.assertNotIn(name, dumped)

    def test_parse_is_kept(self):
        adf = {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "hello"}]}]}
        move = self.payload()
        created = self.payload()
        created["webhookEvent"] = "jira:issue_created"
        created["changelog"]["items"][0].pop("fieldId")
        created["changelog"]["items"][0]["field"] = "Status"
        nolog = self.payload()
        del nolog["changelog"]
        for p in (move, created, nolog, self.payload(adf)):
            self.assertEqual(jira.parse(jira.slim(p)), jira.parse(p))

    def test_never_raises(self):
        for v in (None, [], "x", {}, 5, {"issue": "x"}, {"issue": {"fields": []}}, {"changelog": {"items": [1, None]}}):
            self.assertIs(jira.slim(v)["_slim"], True)

    def test_idempotent(self):
        s = jira.slim(self.payload())
        self.assertEqual(jira.slim(s), s)


class SetUp(unittest.TestCase):
    def test_set_up(self):
        self.assertFalse(policy.set_up(1))
        self.assertTrue(policy.set_up(2))
        self.assertTrue(policy.set_up(40))
        self.assertFalse(policy.set_up(None))


class PrivacyPage(unittest.TestCase):
    def test_page(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "..", "web", "privacy.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertIn("support@startingsoftware.com", html)
        self.assertIn("Starting Software", html)
        self.assertNotIn("<script", html)
        self.assertNotIn("style=", html)



class WelcomeTests(unittest.TestCase):
    def test_once(self):
        o = welcome.Once()
        c = o.put({"a": 1}, 100)
        self.assertEqual(o.take(c, 101), {"a": 1})
        self.assertIsNone(o.take(c, 102))
        self.assertIsNone(o.take("nope", 102))
        self.assertIsNone(o.take(None, 102))
        c2 = o.put(1, 100)
        self.assertIsNone(o.take(c2, 400))
        self.assertNotEqual(o.put(1, 0), o.put(1, 0))

    def test_once_drops_expired_on_put(self):
        o = welcome.Once()
        o.put(1, 0)
        o.put(2, 1000)
        self.assertEqual(len(o.items), 1)

    def test_allow(self):
        self.assertEqual(welcome.allow([], 100, 3, 60), (True, []))
        self.assertEqual(welcome.allow([50, 60], 100, 3, 60), (True, [50, 60]))
        self.assertEqual(welcome.allow([50, 60, 70], 100, 3, 60), (False, [50, 60, 70]))
        self.assertEqual(welcome.allow([10, 20, 70], 100, 3, 60), (True, [70]))

    def test_factory_name(self):
        f = welcome.factory_name
        self.assertEqual(f({"name": "startingsoftware"}), "startingsoftware")
        self.assertEqual(f({"name": "a<b>/c; d"}), "abc d")
        self.assertEqual(f({"url": "https://startingsoftware.atlassian.net"}), "startingsoftware")
        self.assertEqual(f({}), "a factory")
        self.assertEqual(f({"name": "<>"}), "a factory")
        self.assertEqual(f(None), "a factory")


class Refusal(unittest.TestCase):
    URL = "https://x.atlassian.net"

    def test_taken_site_is_409_whatever_the_times(self):
        r = welcome.refusal(self.URL, [], [], 1000)
        self.assertEqual(r[0], 409)
        self.assertIn(self.URL, r[1])
        self.assertEqual(welcome.refusal(self.URL, [999] * 5, [999] * 30, 1000), r)

    def test_free_site_under_limits(self):
        self.assertIsNone(welcome.refusal(None, [900, 950], [900] * 19, 1000))

    def test_three_from_this_address_in_an_hour(self):
        self.assertEqual(welcome.refusal(None, [900, 950, 990], [], 1000)[0], 429)

    def test_twenty_on_the_host_in_a_day(self):
        self.assertEqual(welcome.refusal(None, [], [900] * 20, 1000)[0], 429)

    def test_old_times_do_not_count(self):
        now = 1_000_000
        self.assertIsNone(welcome.refusal(None, [now - 3600] * 3, [now - 86400] * 20, now))


def _import_hub():
    """factory.hub needs psycopg; where it is not installed, a stand-in module lets the import through."""
    import importlib
    import types
    try:
        import psycopg  # noqa: F401
    except ImportError:
        class Stub(types.ModuleType):
            __path__ = []
            __getattr__ = lambda self, k: None if k.startswith("__") else object  # noqa: E731
        for n in ("psycopg", "psycopg.rows", "psycopg.types", "psycopg.types.json", "psycopg.errors"):
            sys.modules[n] = Stub(n)
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    try:
        return importlib.import_module("factory.hub")
    except Exception:  # noqa: BLE001
        return None


class SignupGate(unittest.TestCase):
    def test_gate_returns_the_refusal_and_writes_nothing(self):
        import threading
        hubmod = _import_hub()
        if hubmod is None:
            self.skipTest("factory.hub cannot be imported here")

        class DB:
            def one(self, *a):
                return {"x": 1}

        class Hub:
            db, signup_lock, signups, signups_by = DB(), threading.Lock(), [], {}

        class Fake:
            hub = Hub()
            calls = []

            def where(self):
                return "1.2.3.4"

            def page(self, *a):
                self.calls.append(a)

        f = Fake()
        got = hubmod.Handler.signup_gate(f, {"id": "c1", "url": "https://x.atlassian.net"})
        self.assertTrue(got)
        self.assertEqual(got[0], 409)
        self.assertIn("https://x.atlassian.net", got[1])
        self.assertEqual(f.calls, [])


class SignInWithJira(unittest.TestCase):
    def test_me_calls_the_url_with_the_token(self):
        seen = []
        got = jo.me("tok", call=lambda m, u, body=None, token=None: seen.append((m, u, token)) or {"account_id": "a1"})
        self.assertEqual(got, {"account_id": "a1"})
        self.assertEqual(seen, [("GET", "https://api.atlassian.com/me", "tok")])
        self.assertIn("read:me", jo.SCOPES.split())

    def test_choice(self):
        c = welcome.choice
        self.assertEqual(c(False, None, "a"), "signup")
        self.assertEqual(c(True, "a", "a"), "signin")
        self.assertEqual(c(True, "a", "b"), "403")
        self.assertEqual(c(True, None, "a"), "409")
        self.assertEqual(c(True, "", "a"), "409")

    def test_a_sign_in_adds_nothing_to_the_counts(self):
        # the sign-in branch never reaches signup_gate or the counters: the choice alone decides, and counts only move on "signup"
        import inspect
        hubmod = _import_hub()
        if hubmod is None:
            self.skipTest("factory.hub cannot be imported here")
        src = inspect.getsource(hubmod.Handler.jira_callback)
        self.assertLess(src.index('what == "signin"'), src.index("self.signup_gate"))
        self.assertLess(src.index("return self.redirect"), src.index("self.signup_gate"))

    def _hub(self):
        hubmod = _import_hub()
        if hubmod is None:
            self.skipTest("factory.hub cannot be imported here")
        import types

        class DB:
            def __init__(self):
                self.factories, self.sessions = {hubmod.digest("fct_key"): {"id": "f1"}}, {}

            def one(self, sql, d):
                if "FROM sessions" in sql:
                    s = self.sessions.get(d)
                    return {"id": s[0]} if s and s[1] else None
                return self.factories.get(d)

            def q(self, sql, *a):
                if sql.startswith("INSERT INTO sessions"):
                    self.sessions[a[0]] = (a[1], True)
                elif sql.startswith("DELETE FROM sessions WHERE token_hash"):
                    self.sessions.pop(a[0], None)

        h = types.SimpleNamespace(db=DB())
        h.make_session = lambda fid: hubmod.Hub.make_session(h, fid)
        return hubmod, h

    def test_factory_by_token(self):
        hubmod, h = self._hub()
        find = lambda t: hubmod.Hub.factory_by_token(h, t)  # noqa: E731
        self.assertEqual(find("fct_key"), {"id": "f1"})
        self.assertIsNone(find("nope"))
        self.assertIsNone(find(None))
        t = h.make_session("f1")
        self.assertTrue(t.startswith("fcs_"))
        self.assertEqual(find(t), {"id": "f1"})
        d = hubmod.digest(t)
        h.db.sessions[d] = ("f1", False)               # expired
        self.assertIsNone(find(t))
        h.db.sessions[d] = ("f1", True)
        hubmod.Hub.end_session(h, t)                   # deleted
        self.assertIsNone(find(t))

    def test_welcome_carries_kind(self):
        hubmod = _import_hub()
        if hubmod is None:
            self.skipTest("factory.hub cannot be imported here")
        import types
        for put, kind in (({"token": "t", "name": "n", "kind": "session"}, "session"), ({"token": "t", "name": "n"}, "key")):
            once = welcome.Once()
            code = once.put(put, 0)
            sent = []

            class Fake:
                path = "/v1/welcome"
                hub = types.SimpleNamespace(welcome=once, apps=None, db=None)
                body = lambda self: {"code": code}  # noqa: E731
                reply = lambda self, status, out: sent.append((status, out))  # noqa: E731

            import time
            real = time.time
            time.time = lambda: 1
            try:
                hubmod.Handler.route(Fake(), "POST")
            finally:
                time.time = real
            self.assertEqual(sent, [(200, {"ok": True, "token": "t", "name": "n", "kind": kind})])


class ChatMarkdownAssets(unittest.TestCase):
    """No JS runtime here, so check the wiring and the renderer's safety rules in the source."""
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")

    def read(self, *p):
        with open(os.path.join(self.root, *p)) as f:
            return f.read()

    def test_served_and_loaded_before_app(self):
        self.assertIn('"/markdown.js": ("markdown.js", "text/javascript")', self.read("factory", "hub.py"))
        html = self.read("web", "index.html")
        self.assertLess(html.index("/markdown.js"), html.index("/app.js"))

    def test_three_collapsible_columns_in_order(self):
        html = self.read("web", "index.html")
        a, b, c = (html.index('data-col="%s"' % n) for n in ("profile", "orchestrator", "tickets"))
        self.assertLess(a, b)
        self.assertLess(b, c)
        self.assertLess(html.index('id="setup"'), html.index('id="chat-card"'))
        self.assertLess(html.index('id="chat-card"'), html.index('id="board-card"'))
        self.assertEqual(html.count('class="col-toggle'), 3)
        self.assertIn("factory.cols", self.read("web", "app.js"))
        # a saved minimized column must not shrink a shared run's only visible column
        self.assertIn("body.shared .columns:has(.min) { grid-template-columns: 1fr !important;", self.read("web", "style.css"))

    def test_renderer_builds_nodes_and_limits_links(self):
        js = self.read("web", "markdown.js")
        self.assertNotIn("innerHTML", js)
        self.assertNotIn("insertAdjacentHTML", js)
        self.assertIn("https?:", js)
        self.assertNotIn("javascript:", js)

    def test_chat_renders_orchestrator_only(self):
        app = self.read("web", "app.js")
        self.assertIn("renderMarkdown", app)
        self.assertIn("line.role === 'orchestrator'", app)


class TellingJira(unittest.TestCase):
    """What the factory says on a ticket as a run goes: the texts, and say_jira's once-only, never-raising post."""

    def test_texts(self):
        mr = jira.mr_text(12, "repo", "https://git.x/", "/o/repo/pulls/12")
        self.assertEqual(mr, "merge request !12 in repo (https://git.x/o/repo/pulls/12)")
        self.assertEqual(jira.mr_text(12, "repo", "", "/o/repo/pulls/12"), "merge request !12 in repo")
        self.assertEqual(jira.mr_text(12, "repo", None, "/o/repo/pulls/12"), "merge request !12 in repo")
        self.assertEqual(jira.text_queued(5, "repo", "T"), "The factory received this: run 5 for repo is queued and starts when a slot is free. Live trace: T")
        self.assertEqual(jira.text_started(5, "repo", "b", "T"), "The factory started on this: run 5, in repo on the branch b. Live trace: T")
        self.assertEqual(jira.text_opened(mr, "done *it*"),
                         f"The programmer opened {mr}; it is with the reviewer now. Its summary:\n{{noformat}}\ndone *it*\n{{noformat}}")
        self.assertEqual(jira.text_pushed({"kind": "review"}, 2, "main"), "The programmer pushed changes answering the review (round 2); it is with the reviewer again.")
        self.assertEqual(jira.text_pushed({"kind": "conflict"}, 2, "main"), "The programmer rebased onto main; it is with the reviewer again.")
        self.assertEqual(jira.text_pushed(None, 2, "main"), "The programmer pushed more work; it is with the reviewer again.")
        self.assertEqual(jira.text_review(1, 3, "fix it"),
                         "The reviewer asked for changes (round 1 of 3); it is back with the programmer. The review:\n{noformat}\nfix it\n{noformat}")
        self.assertEqual(jira.text_conflict(7, "main"), "Merge request 7 conflicts with main, which moved in the meantime; it is back with the programmer to rebase.")

    def test_quoted(self):
        self.assertEqual(jira.quoted("  hi  "), "{noformat}\nhi\n{noformat}")
        q = jira.quoted("a {noformat} b {NoFormat} c")
        self.assertEqual(q.lower().count("{noformat}"), 2)
        self.assertEqual(q, "{noformat}\na  b  c\n{noformat}")
        q = jira.quoted("x" * 50, most=10)
        self.assertEqual(q, "{noformat}\n" + "x" * 10 + " […]\n{noformat}")
        self.assertEqual(jira.quoted(""), "(nothing written)")
        self.assertEqual(jira.quoted(" \n "), "(nothing written)")
        self.assertEqual(jira.quoted(None), "(nothing written)")

    def engine(self, client=None, lookup_raises=False):
        import types
        try:
            import psycopg  # noqa: F401
        except ImportError:
            sys.modules["psycopg"] = types.ModuleType("psycopg")
        from factory import engine
        events = []

        class DB:
            def one(s, sql, rid, step):
                if lookup_raises:
                    raise RuntimeError("db away")
                return {"x": 1} if any(e[0] == rid and e[1] == "jira" and e[2]["step"] == step for e in events) else None

            def emit(s, rid, kind, data):
                events.append((rid, kind, data))

        e = engine.Engine.__new__(engine.Engine)
        e.db = DB()
        e.jira_client = lambda run: client
        return e, events

    class Client:
        def __init__(self, ok=True, boom=None):
            self.ok, self.boom, self.sent = ok, boom, []

        def comment(self, key, text):
            if self.boom:
                raise self.boom
            self.sent.append((key, text))

    RUN = {"id": 3, "issue_key": "KAN-1"}

    def test_posts_once(self):
        c = self.Client()
        e, ev = self.engine(c)
        e.say_jira(self.RUN, "started", "hello")
        e.say_jira(self.RUN, "started", "hello")
        self.assertEqual(c.sent, [("KAN-1", "hello")])
        self.assertEqual(ev, [(3, "jira", {"step": "started", "text": "hello", "told": True})])

    def test_steps_each_post(self):
        c = self.Client()
        e, ev = self.engine(c)
        e.say_jira(self.RUN, "a", "1")
        e.say_jira(self.RUN, "b", "2")
        self.assertEqual(len(c.sent), 2)
        self.assertEqual(len(ev), 2)

    def test_failure_is_not_retried(self):
        c = self.Client(boom=RuntimeError("nope"))
        e, ev = self.engine(c)
        e.say_jira(self.RUN, "a", "1")
        e.say_jira(self.RUN, "a", "1")
        self.assertEqual(ev, [(3, "jira", {"step": "a", "told": False, "error": "nope"})])

    def test_no_write_back(self):
        c = self.Client(ok=False)
        e, ev = self.engine(c)
        e.say_jira(self.RUN, "a", "1")
        self.assertEqual(c.sent, [])
        self.assertEqual(ev, [(3, "jira", {"step": "a", "told": False})])

    def test_database_raises(self):
        e, ev = self.engine(self.Client(), lookup_raises=True)
        e.say_jira(self.RUN, "a", "1")
        self.assertEqual(ev, [])


class MergeGate(unittest.TestCase):
    def engine(self):
        import types
        try:
            import psycopg  # noqa: F401
        except ImportError:
            m = types.ModuleType("psycopg")
            m.__path__ = []
            sys.modules["psycopg"] = m
            for sub, attrs in (("rows", ["dict_row"]), ("types", []), ("types.json", ["Jsonb"])):
                sm = types.ModuleType("psycopg." + sub)
                for a in attrs:
                    setattr(sm, a, object)
                sys.modules["psycopg." + sub] = sm
        from factory import engine
        return engine

    def test_script(self):
        sc = self.engine().gate_script("abc123def456")
        self.assertIn("abc123def456", sc)
        self.assertIn("checkout -q --detach", sc)
        self.assertIn("exit 111", sc)
        self.assertIn("/tmp/gate", sc)

    def test_script_runs(self):
        eng = self.engine()
        d = tempfile.mkdtemp()
        try:
            def git(*a, cwd=d):
                return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, check=True,
                                      capture_output=True, text=True).stdout.strip()
            git("init", "-q")
            open(os.path.join(d, "x"), "w").write("1")
            git("add", "x"); git("commit", "-q", "-m", "a")
            head = git("rev-parse", "HEAD")
            sc = eng.gate_script(head).replace("/srv/work", d).replace("/tmp/gate", d + "-gate")
            r = subprocess.run(["bash", "-c", sc], capture_output=True, text=True)
            self.assertEqual(r.returncode, 111)
        finally:
            shutil.rmtree(d, ignore_errors=True)
            shutil.rmtree(d + "-gate", ignore_errors=True)

    def test_outcome(self):
        go = self.engine().gate_outcome
        self.assertEqual(go(111, "")[0], "none")
        self.assertEqual(go(0, "ok")[0], "green")
        self.assertEqual(go(1, "boom"), ("red", "boom"))
        out = "a" * 5000 + "END"
        self.assertEqual(go(1, out)[1], out[-3000:])
        self.assertEqual(len(go(1, out)[1]), 3000)

    def test_texts(self):
        self.assertIn("!7", jira.text_tests(7))
        self.assertIn("failing tests", jira.text_pushed({"kind": "tests"}, 1, "main"))

    def test_prompt(self):
        run = {"feedback": {"kind": "tests", "output": "FAIL: test_x"}, "pr_number": 4, "base": "main", "rounds": 1}
        t = self.engine().coding_prompt(run, "THE TICKET")
        self.assertIn("FAIL: test_x", t)
        self.assertIn("THE TICKET", t)
        self.assertIn("!4", t)
        self.assertIsNone(self.engine().coding_prompt({**run, "feedback": None}, "t"))

    def test_repo_test_file(self):
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "test")
        self.assertTrue(os.path.isfile(p) and os.access(p, os.X_OK))


class DeployAfterJira(unittest.TestCase):
    """finish() asks for the factory's own deploy only after the ticket has been told."""

    def make(self, kind="self", auto=True, boom=None):
        engine = MergeGate().engine()
        from factory import forge
        calls, events = [], []
        run = {"id": 5, "issue_key": "KAN-9", "factory_id": 1, "repo": "r", "box": None, "reviewer_box": None,
               "group_key": "x", "branch": "b", "f_jira": {}}

        class DB:
            def move(s, *a, **k):
                calls.append("move")
                return True

            def one(s, sql, *a):
                return {"host": "h.x", "kind": kind, "auto": auto}

            def emit(s, rid, k, d):
                events.append(d.get("text"))

        class Apps:
            def want_head(s, fid, repo):
                calls.append("want_head")
                if boom:
                    raise forge.ForgeError(502, "forge down")
                return "a" * 40

        e = engine.Engine.__new__(engine.Engine)
        e.db, e.apps, e.me = DB(), Apps(), "me"
        e.sosa = None
        e.load = lambda rid: run
        e.link_jira = lambda r, t, resolved=False: calls.append("link_jira")
        e.tell_jira = lambda r: calls.append("tell_jira")
        return e, run, calls, events

    def test_after_jira(self):
        e, run, calls, ev = self.make()
        e.finish(run, "merged", None)
        self.assertEqual(calls, ["move", "link_jira", "tell_jira", "want_head"])
        self.assertTrue(any("is to be deployed" in t for t in ev))

    def test_auto_off(self):
        e, run, calls, ev = self.make(auto=False)
        e.finish(run, "merged", None)
        self.assertNotIn("want_head", calls)
        self.assertTrue(any("'Deploy' on the factory's page" in t for t in ev))

    def test_failed_and_cancelled(self):
        for st in ("failed", "cancelled"):
            e, run, calls, ev = self.make()
            e.finish(run, st, "x")
            self.assertNotIn("want_head", calls)

    def test_forge_error(self):
        e, run, calls, ev = self.make(boom=True)
        e.finish(run, "merged", None)
        self.assertTrue(any("wasn't started" in t for t in ev))

    def test_other_kinds_deploy_from_merging(self):
        e, run, calls, ev = self.make(kind="app")
        e.finish(run, "merged", None)
        self.assertNotIn("want_head", calls)          # not a second time from finish
        e.db.one = lambda sql, *a: {"host": "h.x", "kind": "app", "auto": True, "state": "live",
                                     "want_sha": "a" * 40, "live_sha": "a" * 40, "error": None}
        e.deploy(run)
        self.assertEqual(calls.count("want_head"), 1)

    def test_self_not_deployed_from_merging(self):
        e, run, calls, ev = self.make()
        e.deploy(run)
        self.assertNotIn("want_head", calls)


@unittest.skipIf(apps is None, "PyYAML isn't installed here")
class SmokeCheck(unittest.TestCase):
    SHA = "a" * 40
    PAGE = b'<link rel="stylesheet" href="/style.css"><script src="/app.js"></script>'

    def fake(self, **over):
        routes = {"/health": (200, "application/json", json.dumps({"ok": True, "commit": "a" * 10}).encode()),
                  "/": (200, "text/html", self.PAGE), "/style.css": (200, "text/css", b"x"),
                  "/app.js": (200, "text/javascript", b"x"), "/privacy": (200, "text/html", b"p"),
                  "/v1/apps": (401, "application/json", b'{"error":"token"}')}
        routes.update(over)
        return lambda path: routes.get(path, (404, "", b""))

    def check(self, **over):
        from factory import selfdeploy
        return selfdeploy.smoke(self.fake(**over), self.SHA)

    def test_local_refs_of_the_real_page(self):
        from factory import selfdeploy
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web", "index.html")) as f:
            refs = selfdeploy.local_refs(f.read())
        self.assertIn("/style.css", refs)
        self.assertIn("/app.js", refs)

    def test_local_refs_leaves_out_the_rest_and_duplicates(self):
        from factory import selfdeploy
        html = ('<script src="https://x/a.js"></script><script src="//h/b.js"></script><link href="data:x">'
                '<link href="#f"><script src="/a.js"></script><script src="/a.js"></script><link href="/c.css"><a href="/no">')
        self.assertEqual(selfdeploy.local_refs(html), ["/a.js", "/c.css"])

    def test_all_good(self):
        self.assertIsNone(self.check())

    def test_wrong_commit(self):
        why = self.check(**{"/health": (200, "application/json", b'{"ok":true,"commit":"bbbbbbbbbb"}')})
        self.assertIn("bbbbbbbbbb, not aaaaaaaaaa", why)

    def test_null_commit_passes(self):
        self.assertIsNone(self.check(**{"/health": (200, "application/json", b'{"ok":true,"commit":null}')}))

    def test_page_not_200(self):
        self.assertIn("GET / answered 500", self.check(**{"/": (500, "text/html", b"x")}))

    def test_asset_404_and_empty(self):
        self.assertIn("GET /app.js answered 404", self.check(**{"/app.js": (404, "", b"")}))
        self.assertIn("/style.css", self.check(**{"/style.css": (200, "text/css", b"")}))

    def test_privacy_404(self):
        self.assertIn("GET /privacy answered 404", self.check(**{"/privacy": (404, "", b"")}))

    def test_api(self):
        self.assertIn("GET /v1/apps answered 500", self.check(**{"/v1/apps": (500, "application/json", b"{}")}))
        self.assertIn("not JSON", self.check(**{"/v1/apps": (200, "text/html", b"<html>")}))
        self.assertIsNone(self.check(**{"/v1/apps": (200, "application/json", b"[]")}))
        self.assertIn("answered 0", self.check(**{"/v1/apps": (0, "", b"")}))


if __name__ == "__main__":
    unittest.main()


class SharedSay(unittest.TestCase):
    """jira.say: the once-only, never-raising comment the engine and the deployer share."""

    class DB:
        def __init__(self, away=False):
            self.events, self.away = [], away

        def one(self, sql, rid, step):
            if self.away:
                raise RuntimeError("db away")
            return {"x": 1} if any(e[0] == rid and e[2]["step"] == step for e in self.events) else None

        def emit(self, rid, kind, data):
            self.events.append((rid, kind, data))

    class Client:
        def __init__(self, ok=True, boom=None):
            self.ok, self.boom, self.sent = ok, boom, []

        def comment(self, key, text):
            if self.boom:
                raise self.boom
            self.sent.append((key, text))

    def test_posts_once(self):
        db, c = self.DB(), self.Client()
        jira.say(db, lambda: c, 4, "KAN-2", "deployed:abc", "hi")
        jira.say(db, lambda: c, 4, "KAN-2", "deployed:abc", "hi")
        self.assertEqual(c.sent, [("KAN-2", "hi")])
        self.assertEqual(db.events, [(4, "jira", {"step": "deployed:abc", "text": "hi", "told": True})])

    def test_client_not_ok(self):
        db, c = self.DB(), self.Client(ok=False)
        jira.say(db, lambda: c, 4, "KAN-2", "s", "hi")
        self.assertEqual(c.sent, [])
        self.assertEqual(db.events, [(4, "jira", {"step": "s", "told": False})])

    def test_client_raises(self):
        db = self.DB()
        jira.say(db, lambda: self.Client(boom=RuntimeError("nope")), 4, "KAN-2", "s", "hi")
        self.assertEqual(db.events, [(4, "jira", {"step": "s", "told": False, "error": "nope"})])

    def test_client_construction_raises(self):
        db = self.DB()

        def boom():
            raise ValueError("no conf")
        jira.say(db, boom, 4, "KAN-2", "s", "hi")
        self.assertEqual(db.events[0][2], {"step": "s", "told": False, "error": "no conf"})

    def test_database_away_does_not_raise(self):
        logged = []
        jira.say(self.DB(away=True), lambda: self.Client(), 4, "KAN-2", "s", "hi", log=logged.append)
        self.assertEqual(len(logged), 1)

    def test_deploy_texts(self):
        sha = "0123456789abcdef"
        self.assertEqual(jira.text_deployed("https://h.x", sha), "This is live: https://h.x now runs 0123456789.")
        self.assertEqual(jira.text_deploy_failed("https://h.x", sha, "tests failed", "https://hub.x"),
                         "The deploy of 0123456789 to https://h.x failed, and the version before it is still running: tests failed\n"
                         "It is tried again on the next merge, or with \"Deploy again\" on the factory's page (https://hub.x).")


class ParseGitLog(unittest.TestCase):
    def test_commits_oldest_first_with_multiline_messages(self):
        from factory import selfdeploy
        out = "a1\x00KAN-1: one\x00\x00\nb2\x00KAN-2: two\n\nbody line\nmore\n\x00\x00\nc3\x00plain\x00\x00\n"
        self.assertEqual(selfdeploy.parse_log(out), [
            {"sha": "a1", "message": "KAN-1: one"},
            {"sha": "b2", "message": "KAN-2: two\n\nbody line\nmore"},
            {"sha": "c3", "message": "plain"}])

    def test_empty_range(self):
        from factory import selfdeploy
        self.assertEqual(selfdeploy.parse_log(""), [])
        self.assertEqual(selfdeploy.parse_log("\n"), [])
