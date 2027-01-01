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
        self.bad(domains=["*.example.com"])
        self.bad(job_budget_usd=0)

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
