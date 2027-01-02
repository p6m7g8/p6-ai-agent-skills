"""What a helper writes to its log, which its window shows: short lines, bounded, and never a secret."""
import json
import socket
import types
from unittest import mock

from .helpers import RAW, RealmCase

from fleet import broker, config, github_writer, hlog, reader, slack_dm


def serve(b, op, **args):
    """Send one request to the broker's Handler over a socket pair (no bind), and return its value or raise."""
    near, far = socket.socketpair()
    with near, far:
        near.sendall(json.dumps({"op": op, **args}).encode() + b"\n")
        broker.Handler(far, ("", 0), types.SimpleNamespace(broker=b, ops=frozenset(broker.ADMIN_OPS)))
        with near.makefile() as lines:
            reply = json.loads(lines.readline())
    if not reply["ok"]:
        raise broker.Refused(reply["error"])
    return reply["value"]


class LogTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.realm.state.mkdir(parents=True)
        self.log = self.realm.state / "scaler.log"

    def test_a_line_has_a_time_and_is_one_line(self):
        self.assertTrue(hlog.say(self.realm, "scaler", "a\nb \x1b[31mred"))
        self.assertRegex(self.log.read_text(), r"^\d\d:\d\d:\d\d a b \[31mred\n$")
        self.assertNotIn("\x1b", self.log.read_text())

    def test_the_log_is_bounded_while_a_process_holds_it_open(self):
        holder = open(self.log, "a", encoding="utf-8")  # the helper's own stdout
        self.addCleanup(holder.close)
        for n in range(400):
            hlog.say(self.realm, "scaler", f"line {n} " + "x" * 40, cap=4096)
        self.assertLessEqual(self.log.stat().st_size, 4096 + hlog.LINE)
        holder.write("from stdout\n")
        holder.flush()
        hlog.say(self.realm, "scaler", "last")
        text = self.log.read_text()
        self.assertIn("line 399 ", text)
        self.assertNotIn("line 0 ", text)

    def test_a_failure_to_log_is_swallowed(self):
        with mock.patch.object(hlog.os, "open", side_effect=OSError("disk full")):
            self.assertFalse(hlog.say(self.realm, "scaler", "x"))
        other = config.parse({**RAW, "name": "beta"})
        self.assertFalse(hlog.say(other, "scaler", "x"))  # no state folder

    def test_a_helper_goes_on_when_its_log_fails(self):
        b = broker.Broker(self.realm)
        self.addCleanup(b.db.close)
        b.submit("t", "p", kind="plan")
        with mock.patch.object(hlog, "say", side_effect=RuntimeError("odd")):
            self.assertEqual(serve(b, "submit", title="u", prompt="q", kind="plan"), 2)


class WhatIsLoggedTest(RealmCase):
    MARKER = "SECRET-CONTENT-77"

    def setUp(self):
        super().setUp()
        self.realm.state.mkdir(parents=True, exist_ok=True)

    def lines(self, name):
        path = self.realm.state / f"{name}.log"
        return path.read_text().splitlines() if path.exists() else []

    def test_the_broker_logs_changes_and_refusals_but_no_contents(self):
        b = broker.Broker(self.realm)
        self.addCleanup(b.db.close)
        serve(b, "submit", title=self.MARKER, prompt=self.MARKER, kind="plan")
        serve(b, "hello", name="d1", role="dispatcher", pid=1)
        serve(b, "claim", worker="d1", role="dispatcher", wait=0)
        with self.assertRaises(broker.Refused):
            serve(b, "retire", name="d1")
        text = "\n".join(self.lines("broker"))
        self.assertIn("submit #1 plan", text)
        self.assertIn("claim #1 plan by d1", text)
        self.assertIn("retire refused or failed", text)
        self.assertNotIn(self.MARKER, text)
        self.assertEqual(len(self.lines("broker")), 3)  # hello and empty claims are not logged

    def test_the_github_writer_logs_the_write_and_its_result_only(self):
        rows = [{"id": 5, "action": "github.draft_pr", "payload": self.MARKER}]

        def ask(op, **args):
            return rows.pop() if op == "claim_write" and rows else None

        def do(realm, row, token):
            raise OSError("GitHub said 500: " + self.MARKER)
        github_writer.step(self.realm, ask, "tok-" + self.MARKER, do)
        text = "\n".join(self.lines("github-writer"))
        self.assertIn("D5 taken: github.draft_pr", text)
        self.assertIn("D5 failed (OSError)", text)
        self.assertNotIn(self.MARKER, text)

    def test_the_reader_logs_the_source_and_end_but_not_the_words(self):
        realm = config.parse({**RAW, "name": "alpha", "lookups": ["gcal"], "gws_config": "/x/g"})
        realm.state.mkdir(parents=True, exist_ok=True)
        job = {"id": 7, "lease": "l", "prompt": json.dumps({"source": "gcal", "words": self.MARKER})}

        def boom(realm, words, now):
            raise ValueError(words)
        reader.step(realm, lambda op, **a: job if op == "claim" else None, {"gcal": boom}, wait=0)
        text = "\n".join(self.lines("reader"))
        self.assertIn("lookup #7 taken: gcal", text)
        self.assertIn("lookup #7 failed (ValueError)", text)
        self.assertNotIn(self.MARKER, text)

    def test_slack_logs_that_a_message_was_handled_but_not_its_body(self):
        bridge = slack_dm.Bridge(self.realm, lambda op, **a: 1, lambda **a: None, "D1")
        bridge.me = lambda: ("U1", "D1")
        event = {"type": "events_api", "envelope_id": "e1", "payload": {"event_id": "x", "event": {
            "type": "message", "user": "U1", "channel": "D1", "text": "do: " + self.MARKER}}}
        ws = mock.Mock()
        ws.receive.side_effect = [json.dumps(event), json.dumps({"type": "disconnect"})]
        bridge.listen(ws)
        text = "\n".join(self.lines("slack"))
        self.assertIn("events_api message handled", text)
        self.assertNotIn(self.MARKER, text)

    def test_slack_says_a_long_outage_once(self):
        said, calls = [], iter(range(3))

        def tell():
            raise slack_dm.SlackDown("down " + self.MARKER)

        def pause(seconds):
            if next(calls) == 2:
                raise SystemExit
        with self.assertRaises(SystemExit), mock.patch("builtins.print"):
            slack_dm.keep_telling(tell, pause, said.append)
        self.assertEqual(len(said), 1)
        self.assertNotIn(self.MARKER, said[0])


class NoSecretTest(RealmCase):
    """Whatever a helper logs, in its own lines or by print (its stdout is the same file), holds no outside text."""
    MARKER = "SECRET-CONTENT-77"

    def setUp(self):
        super().setUp()
        self.realm.state.mkdir(parents=True, exist_ok=True)

    def logs(self):
        return "".join(path.read_text() for path in self.realm.state.glob("*.log"))

    def test_odd_names_and_states_from_a_socket_are_not_logged(self):
        b = broker.Broker(self.realm)
        self.addCleanup(b.db.close)
        odd = "\x1b[2J" + self.MARKER
        for op, args in (("claim", {"worker": self.MARKER, "role": "worker"}), ("retire", {"name": self.MARKER}),
                         ("finish", {"job_id": 1, "ok": True}), ("cancel", {"job_id": odd}),
                         ("submit", {"title": odd, "prompt": "p", "kind": odd}),
                         ("decide", {"write_id": 1, "sha": "s", "yes": True, "by": self.MARKER})):
            try:
                serve(b, op, **args)
            except broker.Refused:
                pass
        self.assertNotIn("SECRET", self.logs())
        self.assertNotIn("\x1b", self.logs())

    def test_error_text_reaches_neither_the_log_lines_nor_the_prints(self):
        def down():
            raise slack_dm.SlackDown("conversations.open: " + self.MARKER)

        def gone(op, **args):
            if op in ("claim", "claim_write"):
                return {"id": 3, "lease": "l", "prompt": "{}", "action": "x"}
            raise broker.Refused("gone " + self.MARKER)
        said, calls = [], iter(range(3))

        def pause(seconds):
            if next(calls) == 2:
                raise SystemExit
        with mock.patch("builtins.print") as shown:
            with self.assertRaises(SystemExit):
                slack_dm.keep_telling(down, pause, said.append)
            reader.step(self.realm, gone, {}, wait=0)
            github_writer.step(self.realm, gone, "tok", lambda *args: self.MARKER)
        self.assertTrue(shown.called)
        self.assertNotIn("SECRET", repr(shown.call_args_list) + "".join(said) + self.logs())
