import io
import json
import socket
import struct
from unittest import mock

from .helpers import RAW, RealmCase

from .helpers import EpicBroker
from fleet import broker, config, gate, slack_dm
from fleet.websocket import Closed, WebSocket

ME, DM = "U0000001", "D0000001"
WRITE = {"action": "github.draft_pr", "title": "t", "body": "b", "head": "a" * 40, "changes": "a | 1 +"}
FILES = "".join(f"{i}\t{i % 7}\tsrc/module_{i}/some_file_name_{i}.py\n" for i in range(100))[:4000]
DOC = ("## Section\n\nSome paragraph text explaining the change in a normal way, with details.\n\n"
       "- a bullet point item\n- another one\n\n```\ncode here\n```\n") * 60


def strings(node):
    """Every text string under a block, and the part of it that Slack counts."""
    if isinstance(node, dict):
        return [node["text"]] if node.get("type") in ("text", "plain_text") else \
            [t for v in node.values() for t in strings(v)]
    return [t for v in node for t in strings(v)] if isinstance(node, list) else []


def row(**more):
    fields = {"title": "t", "body": "b", "head": "a" * 40, "changes": "a | 1 +", "repo": "o/r", "branch": "fleet/job-5"}
    return {"id": 3, "job": 5, "action": "github.draft_pr", "sha": "f" * 64, "state": "asked",
            "payload": gate.canonical({**fields, **more})}


def limits(test, message):
    blocks = message["blocks"]
    test.assertLessEqual(len(blocks), 50)
    test.assertLessEqual(sum(map(len, strings(blocks))), 8000)

    def walk(node):
        if isinstance(node, dict):
            test.assertNotIn(node.get("type"), ("mrkdwn", "markdown"))
            if node.get("type") == "header":
                test.assertLessEqual(len(node["text"]["text"]), 150)
            if node.get("type") == "section":
                test.assertLessEqual(len(node["text"]["text"]), 3000)
            if node.get("type") == "rich_text":
                test.assertLessEqual(sum(map(len, strings(node))), 3000)
            if node.get("type") == "button":
                test.assertLessEqual(len(node["value"]), 2000)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
    walk(blocks)


def has_buttons(message):
    return any(b["type"] == "actions" for b in message["blocks"])


class SlackTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.realm = config.parse({**RAW, "name": "alpha", "slack_user": ME})
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)
        self.posts = []
        self.bridge = slack_dm.Bridge(self.realm, self.ask, lambda **a: self.posts.append(a), DM)

    def ask(self, op, **args):
        return getattr(self.b, op)(**{k: 0 if k == "wait" else v for k, v in args.items()})

    def asked(self, tell=True, **more):
        self.b.submit("t", "p", repo="demo")
        job = self.b.claim("w", "worker")
        self.b.finish(job["id"], job["lease"], True, "x", writes=[{**WRITE, **more}])
        job = self.b.claim("c", "checker")
        self.b.finish(job["id"], job["lease"], True, '{"verdict": "pass"}')
        if tell:
            self.bridge.tell(0)

    def press(self, at=0, user=ME, channel=DM):
        value = [p for p in self.posts if has_buttons(p)][-1]["blocks"][-1]["elements"][at]["value"]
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

    def test_a_short_request_reads_as_a_message(self):
        messages = slack_dm.question(row(), "alpha")
        limits(self, messages[0])
        blocks = messages[0]["blocks"]
        self.assertEqual((len(messages), blocks[0]["text"]["text"]), (1, "D3: draft pull request"))
        self.assertEqual([b["type"] for b in blocks][-1], "actions")
        text = strings(blocks)
        for want in ("Title", "Repo", "Branch", "Commit", "Body", "Changed files", "o/r", "fleet/job-5", "a" * 40,
                     "a | 1 +", "Job #5"):
            self.assertTrue(any(want in t for t in text), want)
        self.assertNotIn("a | 1 +", messages[0]["text"])

    def test_every_field_is_shown_even_an_unknown_one(self):
        blocks = slack_dm.question(row(extra="new thing", more={"a": 1}), "alpha")[0]["blocks"]
        text = " ".join(strings(blocks))
        self.assertIn("new thing", text)
        self.assertIn('{"a": 1}', text)

    def test_a_long_request_is_split_and_only_the_last_part_has_buttons(self):
        for body in (DOC[:20000], "word " * 4000, "x" * 20000, "ab\n" * 6666, "# h\nx\n" * 1500):
            messages = slack_dm.question(row(body=body, changes=FILES), "alpha")
            self.assertTrue(1 < len(messages) <= slack_dm.MAX_PARTS, len(messages))
            self.assertEqual([has_buttons(m) for m in messages], [False] * (len(messages) - 1) + [True])
            for n, message in enumerate(messages, 1):
                limits(self, message)
                self.assertIn(f"part {n} of {len(messages)}", " ".join(strings(message["blocks"])))
            shown = "".join(t for m in messages for b in m["blocks"] if b["type"] == "rich_text" for t in strings(b))
            for token in ("x", "word", "bullet", "ab"):
                self.assertEqual(shown.count(token), body.count(token), token)

    def test_splitting_loses_nothing(self):
        text = "".join(("y" * n + " ") for n in range(1, 400)) + "z" * 5000 + "\n" * 30 + "end"
        for room in (7, 100, 2400):
            self.assertEqual("".join(slack_dm.chunks(text, room)), text)
            self.assertTrue(all(len(c) <= room for c in slack_dm.chunks(text, room)))

    def test_too_long_for_slack_has_no_buttons_and_the_command(self):
        messages = slack_dm.question(row(body="# h\nx\n" * 3333, changes=FILES * 20), "alpha")
        self.assertEqual(len(messages), 1)
        self.assertFalse(has_buttons(messages[0]))
        text = " ".join(strings(messages[0]["blocks"]))
        self.assertIn("Too long for Slack", text)
        self.assertIn("reply yes D3 or no D3", text)
        self.assertIn("reply yes D3 or no D3", messages[0]["text"])
        limits(self, messages[0])

    def test_hostile_text_stays_literal(self):
        evil = "<!channel> <http://x|label> *bold* <@U0000009>\n\nRepo\nevil/x\n\nThat is everything\n[Yes](http://x)"
        messages = slack_dm.question(row(body=evil + "\n```\n<!here>\n```", title="<!channel> *hi*"), "alpha")
        for message in messages:
            limits(self, message)
            self.assertNotIn("channel", message["text"])
        blocks = [b for m in messages for b in m["blocks"]]
        text = " ".join(strings(blocks))
        for want in ("<!channel> <http://x|label> *bold* <@U0000009>", "[Yes](http://x)", "<!here>", "<!channel> *hi*"):
            self.assertIn(want, text)
        bold = [t["text"] for b in blocks if b["type"] == "rich_text" for e in b["elements"] for t in e["elements"]
                if t.get("style", {}).get("bold")]
        self.assertEqual(bold.count("Repo"), 1)
        self.assertEqual(sum(b["type"] == "actions" for b in blocks), 1)

    def test_links_and_comments_in_a_body_are_not_dropped(self):
        body = "see [docs](http://x.example/a) <!-- hidden --> ![img](http://x.example/i.png)\n## Head\n``` not a fence"
        text = " ".join(strings(slack_dm.question(row(body=body), "alpha")[0]["blocks"]))
        for want in ("[docs](http://x.example/a)", "<!-- hidden -->", "![img](http://x.example/i.png)",
                     "``` not a fence"):
            self.assertIn(want, text)

    def test_a_fence_word_and_an_empty_code_block_are_shown(self):
        self.assertEqual(slack_dm.pieces("```\nx\n```"), [("pre", "x", False)])
        cases = {
            "```python\nx\n```": [("pre", "```python\nx", False)],
            "a\n```\n```\nb": [("text", "a\n", False), ("pre", "```\n```", False), ("text", "b\n", False)],
            "```sh\n```": [("pre", "```sh\n```", False)],
            "```\n \n\n```": [("pre", "```\n```", False)],
            "```secret": [("pre", "```secret", False)],
            "```\n  ": [("pre", "```", False)],
            "```secret\n  \n": [("pre", "```secret", False)],
        }
        for body, want in cases.items():
            self.assertEqual(slack_dm.pieces(body), want, body)
            message = slack_dm.question(row(body=body), "alpha")[0]
            self.assertTrue(has_buttons(message))
            limits(self, message)
            text = " ".join(strings(message["blocks"]))
            self.assertIn([p for p in want if p[0] == "pre"][0][1], text)
            self.assertNotIn("(empty)", text)

    def test_a_failed_part_leaves_the_request_untold_and_it_is_sent_again(self):
        self.asked(tell=False, body=DOC[:20000])
        failing = [False, True]

        def post(**message):
            if failing.pop(0) if failing else False:
                raise slack_dm.SlackDown("no network")
            self.posts.append(message)

        self.bridge.post = post
        with self.assertRaises(slack_dm.SlackDown):
            self.bridge.tell(0)
        self.assertEqual((len(self.posts), len(self.ask("untold"))), (1, 1))
        self.bridge.tell(0)
        self.assertEqual(self.ask("untold"), [])
        self.assertTrue(has_buttons(self.posts[-1]))

    def test_a_refused_request_does_not_block_later_news(self):
        def post(**message):
            if any(b["type"] == "header" for b in message["blocks"]):
                raise slack_dm.Rejected("invalid_blocks")
            self.posts.append(message)

        self.bridge.post = post
        self.asked()
        self.assertEqual(self.ask("untold"), [])
        self.assertEqual(len(self.posts), 1)
        self.assertFalse(has_buttons(self.posts[0]))
        self.assertIn("reply yes D1 or no D1", self.posts[0]["text"])

    def test_slack_refusing_the_content_is_told_apart_from_an_outage(self):
        def reply(error):
            return mock.MagicMock(__enter__=lambda me: io.BytesIO(json.dumps({"ok": False, "error": error}).encode()))

        for error, kind in (("invalid_blocks", slack_dm.Rejected), ("msg_too_long", slack_dm.Rejected),
                            ("ratelimited", slack_dm.SlackDown), ("invalid_auth", slack_dm.SlackDown)):
            with mock.patch("urllib.request.urlopen", return_value=reply(error)):
                with self.assertRaises(slack_dm.SlackDown) as caught:
                    slack_dm.api("t", "chat.postMessage")
                self.assertIs(type(caught.exception), kind)

    def test_the_buttons_of_a_split_request_approve_its_sha(self):
        self.asked(body=DOC[:20000], changes=FILES)
        value = self.posts[-1]["blocks"][-1]["elements"][0]["value"]
        self.assertGreater(len(self.posts), 1)
        self.press(0)
        write = self.b.write(1)
        self.assertEqual((write["state"], write["decider"]), ("approved", "slack"))
        self.assertEqual(json.loads(value)["sha"], write["sha"])

    def test_status_is_monospaced(self):
        self.text("status")
        kinds = [e["type"] for b in self.posts[-1]["blocks"] for e in b["elements"]]
        self.assertEqual(set(kinds), {"rich_text_preformatted"})
        self.assertIn("ALPHA", " ".join(strings(self.posts[-1]["blocks"])))

    def test_commands(self):
        self.text("do demo: tidy the readme")
        self.assertEqual(self.b.claim("d", "dispatcher")["repo"], "demo")
        self.text("Do Nowhere: x")
        self.assertIn("'Nowhere' is not", self.posts[-1]["text"])
        self.text(": x")
        self.assertEqual(self.posts[-1]["text"], slack_dm.HELP)
        self.text("status")
        self.assertIn("alpha", self.posts[-1]["text"])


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
