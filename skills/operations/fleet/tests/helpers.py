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

from fleet import config  # noqa: E402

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
