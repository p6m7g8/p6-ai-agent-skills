"""Shared test setup: a throwaway realm in a temp folder."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from fleet import broker, config, sandbox  # noqa: E402

RAW = json.loads((ROOT / "realms/example.json").read_text())


class RealmCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fl", dir="/private/tmp" if sys.platform == "darwin" else None))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        os.environ["FLEET_STATE"] = str(self.tmp / "s")
        os.environ["FLEET_CONFIG"] = str(self.tmp / "c")
        self.addCleanup(os.environ.pop, "FLEET_STATE", None)
        self.addCleanup(os.environ.pop, "FLEET_CONFIG", None)
        self.realm = config.parse({**RAW, "name": "alpha"})


class SandboxCase(RealmCase):
    """A realm with the real sandbox installed once for each test class."""

    @classmethod
    def setUpClass(cls):
        if sys.platform != "darwin" or not shutil.which("npm"):
            raise unittest.SkipTest("needs macOS and node")
        cls.shared = Path(tempfile.mkdtemp(prefix="flsrt", dir="/private/tmp"))
        cls.addClassCleanup(shutil.rmtree, cls.shared, ignore_errors=True)
        os.environ["FLEET_STATE"] = str(cls.shared)
        sandbox.install(config.parse({**RAW, "name": "alpha"}))
        os.environ.pop("FLEET_STATE")

    def setUp(self):
        super().setUp()
        self.realm.state.mkdir(parents=True)
        (self.realm.state / "srt").symlink_to(self.shared / "alpha/srt")


class EpicBroker(broker.Broker):
    """A broker for tests of job mechanics: work, checks and plans run inside one epic, as all real work now does.
    Tests of the levels themselves use `broker.Broker` and name their epics."""
    EPIC = "testing"

    def submit(self, title, prompt, kind="work", repo="", epic="", **more):
        if kind != "plan":
            return super().submit(title, prompt, kind, repo, epic or self.EPIC, **more)
        if repo and repo not in self.realm.repos:
            raise broker.Refused(f"repo {repo!r} is not in realm {self.realm.name}")
        if not title.strip() or not prompt.strip():
            raise broker.Refused("title and prompt are required")
        with self.change():
            return self._add("plan", title, prompt, repo=repo, epic=epic or self.EPIC, checked=0)

    def claim(self, worker, role, wait=0.0, epic=""):
        return super().claim(worker, role, wait, epic or (self.EPIC if role != "reader" else ""))

    def hello(self, name, role, pid, window=0, epic=""):
        return super().hello(name, role, pid, window, epic or (self.EPIC if role != "reader" else ""))
