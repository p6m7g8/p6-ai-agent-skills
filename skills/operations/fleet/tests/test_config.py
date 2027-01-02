import json
import re
import subprocess
import unittest
import unittest.mock

from .helpers import RAW, ROOT, RealmCase

from fleet import config


class ConfigTest(RealmCase):
    def bad(self, **change):
        with self.assertRaises(config.ConfigError):
            config.parse({**RAW, **change})

    def test_update_is_off_unless_a_real_boolean_turns_it_on(self):
        self.assertIs(config.parse({**RAW}).update, False)
        self.assertIs(config.parse({**RAW, "update": True}).update, True)
        for value in ("true", 1, None):
            self.bad(update=value)

    def test_rejects_unsafe_values(self):
        self.bad(name="../other")
        self.bad(name="a b")
        self.bad(surprise=1)
        self.bad(max_workers=50)
        self.bad(max_workers=17)
        self.bad(max_workers=0)
        self.bad(max_workers=2.5)
        self.bad(max_workers="3")
        self.bad(domains=["*.example.com"])
        self.bad(job_budget_usd=0)

    def test_max_workers_allows_1_to_16(self):
        self.assertEqual(config.parse({**RAW, "max_workers": 16}).max_workers, 16)
        self.assertEqual(config.parse({**RAW, "max_workers": 1}).max_workers, 1)
        self.assertEqual(config.parse(RAW).max_workers, 3)
        with self.assertRaisesRegex(config.ConfigError, "1 to 16"):
            config.parse({**RAW, "max_workers": 17})

    def test_efforts_are_optional_and_checked(self):
        self.assertEqual(self.realm.efforts, {})
        self.assertEqual(config.parse({**RAW, "efforts": {"worker": "high", "checker": "max"}}).efforts,
                         {"worker": "high", "checker": "max"})
        for bad in ("high", ["worker"], None, {"boss": "high"}, {"worker": "turbo"}, {"worker": ["high"]},
                    {"worker": {"a": 1}}, {"worker": None}, {"worker": 5}, {("a",): "low"}):
            self.bad(efforts=bad)

    def test_checker_must_differ_from_worker(self):
        self.bad(models={**RAW["models"], "checker": RAW["models"]["worker"]})

    def test_file_must_describe_its_own_realm(self):
        (self.tmp / "c").mkdir()
        (self.tmp / "c/alpha.json").write_text(json.dumps({**RAW, "name": "beta"}))
        with self.assertRaises(config.ConfigError):
            config.load("alpha")

    def test_realms_share_no_state(self):
        other = config.parse({**RAW, "name": "beta"})
        self.assertFalse(self.realm.state.is_relative_to(other.state))
        self.assertNotEqual(self.realm.keychain_service("claude"), other.keychain_service("claude"))


class SlackConfigTest(RealmCase):
    CHANNEL = "CTESTROOM1"

    def good(self, **change):
        return config.parse({**RAW, "lookups": ["slack"], "slack_channels": [self.CHANNEL], **change})

    def test_slack_needs_channels(self):
        for change in ({"slack_channels": []}, {"slack_channels": None}):
            with self.assertRaisesRegex(config.ConfigError, "slack lookups need slack_channels in"):
                self.good(**change)
        with self.assertRaises(config.ConfigError):
            config.parse({**RAW, "lookups": ["slack"]})

    def test_bad_channels_are_refused(self):
        for bad in (["CTESTROOM1\n"], ["DTESTROOM1"], ["#general"], [5], [None], "CTESTROOM1", {"CTESTROOM1": 1},
                    ["CTESTROOM1", "CTESTROOM1"], ["ctestroom1"], ["C123"]):
            with self.assertRaises(config.ConfigError, msg=bad):
                self.good(slack_channels=bad)

    def test_good_channels_are_kept_as_a_tuple(self):
        realm = self.good(slack_channels=[self.CHANNEL, "GTESTROOM1"])
        self.assertEqual(realm.slack_channels, (self.CHANNEL, "GTESTROOM1"))
        self.assertEqual(config.parse(RAW).slack_channels, ())

    def test_realms_share_no_channel(self):
        (self.tmp / "c").mkdir()
        mine = {**RAW, "name": "alpha", "repos": {}, "github": {}, "lookups": ["slack"],
                "slack_channels": [self.CHANNEL]}
        (self.tmp / "c/alpha.json").write_text(json.dumps(mine))
        theirs = {**mine, "name": "beta", "slack_channels": ["C9999999999", self.CHANNEL]}
        (self.tmp / "c/beta.json").write_text(json.dumps(theirs))
        with self.assertRaisesRegex(config.ConfigError, "overlap"):
            config.load("alpha")
        theirs["slack_channels"] = ["C9999999999"]
        (self.tmp / "c/beta.json").write_text(json.dumps(theirs))
        self.assertEqual(config.load("alpha").slack_channels, (self.CHANNEL,))
        theirs["slack_channels"] = "CTESTROOM1"
        (self.tmp / "c/beta.json").write_text(json.dumps(theirs))
        with self.assertRaisesRegex(config.ConfigError, "cannot check"):
            config.load("alpha")


class RepoGroupTest(RealmCase):
    def group(self, *names, **more):
        """A folder holding one checkout for each name, and a realm config that maps it to some-owner/*."""
        home = self.tmp / "demo"
        home.mkdir(exist_ok=True)
        for name in names:
            (home / name / ".git").mkdir(parents=True, exist_ok=True)
        return {**RAW, "repos": {"demo": str(home)}, "github": {"demo": "some-owner/*"}, **more}

    def test_group_expands_to_one_repo_for_each_checkout(self):
        home = self.tmp / "demo"
        raw = self.group("one", "two", "odd name", "bad\n")
        (home / "notgit").mkdir()
        (home / "file").write_text("x")
        (home / "viagit").mkdir()
        (home / "viagit/.git").write_text("gitdir: elsewhere")
        (home / "link").symlink_to(home / "one")
        (home / "deep/inner/.git").mkdir(parents=True)
        (home / "gitlink").mkdir()
        (home / "gitlink/.git").symlink_to(home / "one/.git")
        realm = config.parse(raw)
        self.assertEqual(realm.repos, {"demo": str(home), "demo/one": str(home / "one"),
                                       "demo/two": str(home / "two")})
        self.assertEqual(realm.github, {"demo/one": "some-owner/one", "demo/two": "some-owner/two"})

    def test_bad_groups_are_refused(self):
        (self.tmp / "demo/plain").mkdir(parents=True)
        with self.assertRaisesRegex(config.ConfigError, "demo.*no git checkouts"):
            config.parse(self.group())
        with self.assertRaisesRegex(config.ConfigError, "demo.*no folder"):
            config.parse({**self.group("one"), "repos": {"demo": str(self.tmp / "nowhere")}})
        for bad in ("*", "*/*", "some-owner/*x", "some-owner/a*", "some-owner/**", "some/owner/*", "some-owner/*\n"):
            with self.assertRaises(config.ConfigError, msg=bad):
                config.parse({**self.group("one"), "github": {"demo": bad}})

    def test_configured_name_may_not_equal_an_expanded_one(self):
        raw = self.group("one")
        raw["repos"]["demo/one"] = str(self.tmp / "other")
        with self.assertRaisesRegex(config.ConfigError, "demo/one"):
            config.parse(raw)

    def test_plain_values_work_as_before(self):
        realm = config.parse({**RAW, "repos": {"demo": "~/src/demo"}, "github": {"demo": "a/b"}})
        self.assertEqual((realm.github, realm.owners), ({"demo": "a/b"}, ()))

    def test_reading_a_group_runs_nothing(self):
        raw = self.group("one")
        with unittest.mock.patch("subprocess.run") as run, unittest.mock.patch("subprocess.Popen") as popen:
            config.parse(raw)
        run.assert_not_called()
        popen.assert_not_called()

    def overlap(self, mine, theirs):
        (self.tmp / "c").mkdir(exist_ok=True)
        (self.tmp / "c/beta.json").write_text(json.dumps({**RAW, "name": "beta", **theirs}))
        config.refuse_overlap(config.parse({**RAW, "name": "alpha", **mine}), self.tmp / "c/beta.json")

    def test_realms_may_not_share_a_group_owner(self):
        (self.tmp / "x").mkdir()
        mine = self.group("one")
        other = lambda slug: {"repos": {"x": str(self.tmp / "x")}, "github": {"x": slug}}  # noqa: E731
        for slug in ("Some-Owner/thing", "some-owner/*", "SOME-OWNER/*"):
            with self.assertRaisesRegex(config.ConfigError, "overlap", msg=slug):
                self.overlap(mine, other(slug))  # their repo or group, our group
        with self.assertRaisesRegex(config.ConfigError, "overlap"):
            self.overlap(other("SOME-owner/thing"), mine)  # our repo, their group
        self.overlap(mine, other("other-owner/thing"))
        self.overlap(mine, other("other-owner/*"))

    def test_groups_keep_the_folder_overlap_rule(self):
        mine = self.group("one")
        with self.assertRaisesRegex(config.ConfigError, "overlap"):
            self.overlap(mine, {"repos": {"y": str(self.tmp / "demo/one")}, "github": {}})

    def test_broker_and_gate_use_the_expanded_repo(self):
        from fleet import broker, gate
        realm = config.parse(self.group("one"))
        b = broker.Broker(realm)
        self.addCleanup(b.db.close)
        b.submit("t", "p", repo="demo/one", epic="docs")
        ask = {"action": "github.draft_pr", "title": "t", "body": "b", "head": "a" * 40, "changes": "1 0 a"}
        gate.check_requests(realm, {"repo": "demo/one"}, [ask])
        bad = {"action": "github.draft_pr", "title": "t"}
        with self.assertRaises(gate.Refused):
            gate.check_requests(realm, {"repo": "demo/one"}, [bad])  # has a destination: judged
        gate.check_requests(realm, {"repo": "demo"}, [bad])  # the group has none: skipped

    def test_writer_accepts_an_expanded_repo_and_no_other(self):
        from fleet import github_writer
        realm = config.parse(self.group("one"))
        sent = []
        row = lambda repo: {"payload": json.dumps({"repo": repo}), "job": 1, "attempt": 1}  # noqa: E731
        for repo in ("some-owner/other", "some-owner/*"):
            with self.assertRaisesRegex(OSError, "not in this realm"):
                github_writer.draft_pr(realm, row(repo), "t", lambda *a: sent.append(a))
        self.assertEqual(sent, [])
        self.assertIn("some-owner/one", realm.github.values())


class InputsConfigTest(RealmCase):
    def parse(self, **change):
        return config.parse({**RAW, **change})

    def test_each_source_is_allowed_with_what_it_needs_and_none_is_the_default(self):
        self.assertEqual(self.parse().inputs, ())
        google = {"gws_config": "/g/one"}
        self.assertEqual(self.parse(inputs=["gcal"], **google).inputs, ("gcal",))
        both = {"slack_channels": ["CTESTROOM1"]}
        self.assertEqual(self.parse(inputs=["slack"], **both).inputs, ("slack",))  # no gws_config
        self.assertEqual(self.parse(inputs=["gcal", "slack"], **google, **both).inputs,
                         ("gcal", "slack"))

    def test_errors_name_what_is_missing(self):
        for source, change, missing in (
                ("gcal", {}, "gws_config"),
                ("slack", {}, "slack_channels"),
                ("slack", {"slack_channels": []}, "slack_channels")):
            with self.assertRaisesRegex(config.ConfigError, f"{source} inputs need {missing}"):
                self.parse(inputs=[source], **change)

    def test_unknown_or_malformed_inputs_are_refused(self):
        for bad in (["sms"], "gcal", ["gcal", "gcal"], [5], None):
            with self.assertRaises(config.ConfigError, msg=bad):
                self.parse(inputs=bad, gws_config="/g/one")

    def test_realms_that_only_poll_share_no_google_login_or_channel(self):
        (self.tmp / "c").mkdir()
        mine = {**RAW, "name": "alpha", "repos": {}, "github": {}, "inputs": ["gcal", "slack"],
                "gws_config": "/g/one", "slack_channels": ["CTESTROOM1"], "slack_user": "U0000ME1"}
        theirs = {**mine, "name": "beta", "gws_config": "/g/two", "slack_channels": ["C9999999999"]}
        (self.tmp / "c/alpha.json").write_text(json.dumps(mine))
        for share in ({}, {"gws_config": "/g/one"}, {"gws_config": "/g/one/sub"}, {"slack_channels": ["CTESTROOM1"]}):
            (self.tmp / "c/beta.json").write_text(json.dumps({**theirs, **share}))
            if share:
                with self.assertRaisesRegex(config.ConfigError, "overlap", msg=share):
                    config.load("alpha")
            else:
                self.assertEqual(config.load("alpha").inputs, ("gcal", "slack"))


class PublicRepoTest(unittest.TestCase):
    def test_no_private_names_or_secrets(self):
        """This repo is public. Org details belong in each org's private repo."""
        bad = re.compile(r"ark" r"estro|bid-" r"ops|xox[abp]-|gh[pousr]_\w{20}|sk-" r"ant-|/Users/\w+"
                         r"|@[\w-]+\.com", re.I)
        names = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "."], cwd=ROOT, text=True,
                               capture_output=True, check=True).stdout.split()
        self.assertTrue(names)
        for name in names:
            if name.endswith("package-lock.json"):
                continue
            hit = bad.search((ROOT / name).read_text(errors="replace"))
            self.assertIsNone(hit, f"{name}: {hit}")
