"""The parts with no VM and no database under them: the webhook's signature and shape, and the routing policy.

    python3 -m unittest discover -s tests -v
"""
import hashlib
import hmac
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "factory"))
import jira  # noqa: E402
import policy  # noqa: E402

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

    def test_grouping_decides_who_shares_a_vm(self):
        repo = {"repo": "web", "route": "web", "grouping": "repo"}
        self.assertEqual(policy.group_key(repo, "A-1", 1), policy.group_key(repo, "A-2", 1))
        ticket = {**repo, "grouping": "ticket"}
        self.assertNotEqual(policy.group_key(ticket, "A-1", 1), policy.group_key(ticket, "A-2", 1))
        self.assertNotEqual(policy.group_key(ticket, "A-1", 1), policy.group_key(ticket, "A-1", 2))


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


if __name__ == "__main__":
    unittest.main()
