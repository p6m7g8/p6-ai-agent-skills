import json
import socket
import struct

from .helpers import RAW, RealmCase

from fleet import broker, config, slack_dm
from fleet.websocket import Closed, WebSocket

ME, DM = "U0000001", "D0000001"
WRITE = {"action": "github.draft_pr", "title": "t", "body": "b", "head": "a" * 40, "changes": "a | 1 +"}


class SlackTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.realm = config.parse({**RAW, "name": "alpha", "slack_user": ME})
        self.b = broker.Broker(self.realm)
        self.addCleanup(self.b.db.close)
        self.posts = []
        self.bridge = slack_dm.Bridge(self.realm, self.ask, lambda **a: self.posts.append(a), DM)

    def ask(self, op, **args):
        return getattr(self.b, op)(**{k: 0 if k == "wait" else v for k, v in args.items()})

    def asked(self, **more):
        self.b.submit("t", "p", repo="demo")
        job = self.b.claim("w", "worker")
        self.b.finish(job["id"], job["lease"], True, "x", writes=[{**WRITE, **more}])
        job = self.b.claim("c", "checker")
        self.b.finish(job["id"], job["lease"], True, '{"verdict": "pass"}')
        self.bridge.tell(0)

    def press(self, at=0, user=ME, channel=DM):
        value = self.posts[0]["blocks"][-1]["elements"][at]["value"]
        self.bridge.hear("interactive", {"type": "block_actions", "user": {"id": user}, "channel": {"id": channel},
                                         "actions": [{"action_id": "fleet_yes", "value": value}]})

    def text(self, text, user=ME, channel=DM, **more):
        self.bridge.hear("events_api", {"event": {"type": "message", "user": user, "channel": channel, "text": text,
                                                  **more}})

    def state(self):
        return self.b.write(1)["state"]

    def test_yes_and_no_buttons(self):
        self.asked()
        self.press(0)
        self.assertEqual((self.state(), self.b.write(1)["decider"]), ("approved", "slack"))
        self.press(1)
        self.assertEqual(self.state(), "approved")
        self.assertIn("Not done", self.posts[-1]["text"])

    def test_everyone_else_is_ignored(self):
        self.asked()
        self.press(user="U0000002")
        self.press(channel="C0000001")
        self.text("do: bad", user="U0000002")
        self.text("do: bad", channel="C0000001")
        self.text("do: bad", bot_id="B1")
        self.text("do: bad", subtype="message_changed")
        self.assertEqual((self.state(), len(self.posts)), ("asked", 1))
        self.assertIsNone(self.b.claim("d", "dispatcher"))

    def test_typing_yes_approves_nothing(self):
        self.asked()
        self.text("yes")
        self.text("D1 yes")
        self.assertEqual(self.state(), "asked")

    def test_no_buttons_when_the_payload_does_not_fit(self):
        self.asked(body="x" * 5000)
        self.assertNotIn("actions", [b["type"] for b in self.posts[0]["blocks"]])

    def test_payload_cannot_format_or_mention(self):
        self.asked(body="<!channel> *bold*")
        self.assertEqual(self.posts[0]["blocks"][1]["text"]["type"], "plain_text")
        self.assertNotIn("channel>", self.posts[0]["text"])

    def test_commands(self):
        self.text("do demo: tidy the readme")
        self.assertEqual(self.b.claim("d", "dispatcher")["repo"], "demo")
        self.text("Do Nowhere: x")
        self.assertIn("'Nowhere' is not", self.posts[-1]["text"])
        self.text(": x")
        self.assertEqual(self.posts[-1]["text"], slack_dm.HELP)
        self.text("status")
        self.assertIn("ALPHA", self.posts[-1]["text"])


    def test_slack_escapes_are_undone(self):
        self.text("do demo: keep a &lt; b &amp;amp; c")
        self.assertEqual(self.b.claim("d", "dispatcher")["prompt"], "keep a < b &amp; c")

    def test_a_slack_outage_delays_news_and_only_a_lost_broker_ends_it(self):
        turns = [slack_dm.SlackDown("no network")] * 9 + [None] + [ConnectionRefusedError("gone")] * 5
        seen = []

        def tell():
            seen.append(1)
            if turns[len(seen) - 1]:
                raise turns[len(seen) - 1]

        slack_dm.keep_telling(tell, pause=lambda seconds: None)
        self.assertEqual(len(seen), 15)


class WebSocketTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.near, self.far = socket.socketpair()
        self.ws = WebSocket(self.near)
        self.addCleanup(self.far.close)
        self.addCleanup(self.ws.close)

    def test_joins_parts_and_answers_pings(self):
        self.far.sendall(b"\x01\x02he" + b"\x89\x01p" + b"\x80\x03llo" + b"\x88\x00")
        self.assertEqual(self.ws.receive(), b"hello")
        pong = self.far.recv(100)
        self.assertEqual((pong[0], pong[1], pong[6] ^ pong[2]), (0x8A, 0x81, ord("p")))
        with self.assertRaises(Closed):
            self.ws.receive()

    def test_sends_masked_and_limits_size(self):
        self.ws.send(b"x" * 300)
        frame = self.far.recv(1000)
        self.assertEqual(struct.unpack(">H", frame[2:4])[0], 300)
        self.assertEqual(bytes(b ^ frame[4 + i % 4] for i, b in enumerate(frame[8:])), b"x" * 300)
        self.far.sendall(b"\x81\x7f" + struct.pack(">Q", 1 << 40))
        with self.assertRaises(OSError):
            self.ws.receive()

    def test_refuses_plain_connections(self):
        with self.assertRaises(ValueError):
            WebSocket.connect("ws://example.com/")

    def test_repeated_events_act_once(self):
        heard = []
        bridge = slack_dm.Bridge(self.realm, None, None, DM)

        def hear(kind, payload):
            heard.append(kind)
            raise RuntimeError("a bad message must not end the listening")

        bridge.hear = hear
        for mark in ("1", "2"):
            data = json.dumps({"envelope_id": mark, "type": "events_api", "payload": {"event_id": "same"}}).encode()
            self.far.sendall(bytes([0x81, len(data)]) + data)
        self.far.sendall(b"\x81\x15" + b'{"type":"disconnect"}')
        bridge.listen(self.ws)
        self.assertEqual(heard, ["events_api"])
