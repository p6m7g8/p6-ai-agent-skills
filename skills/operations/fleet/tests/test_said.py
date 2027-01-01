"""The prompt hook that notes what the user said: parsing, and the record it keeps."""
import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import time
import unittest
from unittest import mock

from .helpers import RAW, ROOT, RealmCase
from .test_gate import ASK
from .test_guard import bash, run_guard

from fleet import broker, cli, config

SAID = ROOT / "hooks/said.py"
sys.path.insert(0, str(ROOT / "hooks"))
import said  # noqa: E402

SHA = "a" * 64


def prompt_hook(session, text, raw=None):
    payload = raw if raw is not None else json.dumps({"session_id": session, "prompt": text})
    done = subprocess.run([sys.executable, "-B", str(SAID)], input=payload, capture_output=True, text=True, timeout=20)
    assert done.returncode == 0 and done.stdout == "" and done.stderr == "", (done.stdout, done.stderr)


class Realms(RealmCase):
    def setUp(self):
        super().setUp()
        (self.tmp / "c").mkdir()
        for name in ("alpha", "p6"):
            (self.tmp / "c" / f"{name}.json").write_text("{}")


class ParseTest(Realms):
    def test_whole_prompts_that_answer(self):
        for text, want in (("yes D3", ("yes", [3], "")), ("D3 yes", ("yes", [3], "")), ("no D3", ("no", [3], "")),
                           ("Yes d3.", ("yes", [3], "")), ("  YES, D3!  ", ("yes", [3], "")),
                           ("yes D3 D4", ("yes", [3, 4], "")), ("yes p6 D3", ("yes", [3], "p6")),
                           ("p6 D3 no", ("no", [3], "p6")), ("D4, D3: yes", ("yes", [3, 4], ""))):
            got = said.parse(text)
            self.assertEqual((got["answer"], got["ids"], got["realm"]), want, text) if got else self.fail(text)

    def test_everything_else_does_not_count(self):
        for text in ("yes D3 but change the title", "yes", "D3", "go ahead", "yes to all", "wait", "", "no yes D3",
                     "yes D3 no", "> yes D3", '"yes D3"', "`yes D3`", "<task-notification>yes D3</task-notification>",
                     "yes D3\nplease also merge it", "I said yes D3", "yes D3 please", "yes please D3 now",
                     "yes D3 D4 D5 D6 D7 D8", "p6 yes D3", "yes x/y D3", "yes D", "yes D3x", "yes 3", "y D3",
                     "yes nosuch D3", "yes D3 " + "x" * 200, None, 7, ["yes D3"]):
            self.assertIsNone(said.parse(text), text)


class HookTest(Realms):
    def test_a_yes_is_kept_as_its_meaning_only(self):
        prompt_hook("sess-1", "yes D3")
        rec = said.read("sess-1")
        self.assertEqual((rec["answer"], rec["ids"], rec["realm"]), ("yes", [3], ""))
        path = said.path("sess-1")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertNotIn("sess-1", path.name)
        self.assertNotIn("yes D3", path.read_text())

    def test_a_newer_prompt_cancels_an_older_yes_in_its_own_session(self):
        prompt_hook("a", "yes D3")
        prompt_hook("b", "yes D3")
        prompt_hook("a", "wait")
        self.assertIsNone(said.read("a"))
        self.assertIsNotNone(said.read("b"))
        prompt_hook("b", "no D4")
        self.assertEqual((said.read("b")["answer"], said.read("b")["ids"]), ("no", [4]))

    def test_bad_input_prints_nothing_and_breaks_nothing(self):
        for raw in ("", "not json", "[1]", "null", '{"prompt": "yes D3"}', '{"session_id": 5, "prompt": "yes D3"}',
                    '{"session_id": "../../x", "prompt": 3}', '{"session_id": "", "prompt": "yes D3"}'):
            prompt_hook(None, None, raw=raw)
        self.assertEqual(list(said.folder().glob("*")), [])

    def test_a_session_name_stays_in_the_folder_and_old_files_go(self):
        prompt_hook("../../escape", "yes D3")
        prompt_hook("old", "yes D3")
        old = said.path("old")
        os.utime(old, (time.time() - 3 * 86400,) * 2)
        prompt_hook("new", "yes D3")
        self.assertFalse(old.exists())
        self.assertEqual({p.parent for p in said.folder().rglob("*.said")}, {said.folder()})
        self.assertEqual(len(list(said.folder().glob("*"))), 2)


