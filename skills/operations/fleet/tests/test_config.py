import json
import re
import subprocess
import unittest

from .helpers import RAW, ROOT, RealmCase

from fleet import config


class ConfigTest(RealmCase):
    def bad(self, **change):
        with self.assertRaises(config.ConfigError):
            config.parse({**RAW, **change})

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
