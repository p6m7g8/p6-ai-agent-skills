"""The realm's Slack DM: asks for approval with buttons, and takes a few plain commands from one person."""
import json
import threading
import time
import urllib.request

from . import broker, secret, top
from .gate import shown
from .handover import clean
from .websocket import WebSocket

ROOM = 2800
HELP = "Say `status`, or `do: GOAL`, or `do REPO: GOAL`. Approve writes with the buttons."
NEWS = {"written": "done", "denied": "not done", "expired": "expired, not done",
        "unsure": "may have happened; please check by hand"}


class SlackDown(Exception):
    """Slack could not be reached or said no. Kept apart from OSError, which here means the broker is gone."""


def api(token, method, **body):
    req = urllib.request.Request(f"https://slack.com/api/{method}", json.dumps(body).encode(), headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=30) as reply:
            answer = json.load(reply)
    except (OSError, ValueError) as exc:
        raise SlackDown(f"{method}: {exc}") from None
    if not answer.get("ok"):
        raise SlackDown(f"{method}: {answer.get('error')}")
    return answer


def plain(text):
    return {"type": "plain_text", "text": text, "emoji": False}


def question(row) -> dict:
    """The whole payload and two buttons. If it does not fit, no buttons: nobody approves what they cannot see."""
    full = shown(row["payload"])
    title = f"D{row['id']}  {row['action']}  for job #{row['job']}"
    fits = len(full) <= ROOM
    blocks = [{"type": "header", "text": plain(title)},
              {"type": "section", "text": plain(full if fits else full[:ROOM - 200] + "\n\n(cut)")}]
    if fits:
        def button(text, yes, style):
            value = json.dumps({"id": row["id"], "sha": row["sha"], "yes": yes})
            return {"type": "button", "text": plain(text), "style": style, "action_id": f"fleet_{text}".lower(),
                    "value": value}
        blocks.append({"type": "actions", "elements": [button("Yes", True, "primary"), button("No", False, "danger")]})
    else:
        blocks.append({"type": "section", "text": plain("Too long to approve here. Use `fleet decide` on the Mac.")})
    return {"text": title, "blocks": blocks}


class Bridge:
    def __init__(self, realm, ask, post, channel):
        self.realm, self.ask, self.post, self.channel = realm, ask, post, channel

    def say(self, text):
        self.post(channel=self.channel, text=text, blocks=[{"type": "section", "text": plain(text[:2900])}])

    def tell(self, wait=30):
        """Send each new question and outcome once."""
        for row in self.ask("untold", wait=wait):
            if row["state"] == "asked":
                self.post(channel=self.channel, **question(row))
            else:
                self.say(f"D{row['id']} {NEWS.get(row['state'], row['state'])}. {clean(row['result'])[:500]}".strip())
            self.ask("told", write_id=row["id"], state=row["state"])

    def hear(self, kind, payload):
        """Act on one Slack event, only when it comes from the realm's person in this DM."""
        if kind == "interactive" and payload.get("type") == "block_actions":
            if (payload.get("user", {}).get("id"), payload.get("channel", {}).get("id")) != self.me():
                return
            for action in payload.get("actions", []):
                if str(action.get("action_id", "")).startswith("fleet_"):
                    self.answer(action.get("value", ""))
        elif kind == "events_api":
            event = payload.get("event", {})
            if event.get("type") != "message" or event.get("subtype") or event.get("bot_id"):
                return
            if (event.get("user"), event.get("channel")) == self.me():
                text = str(event.get("text", ""))
                for code, sign in (("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&")):  # Slack escapes only these
                    text = text.replace(code, sign)
                self.command(text.strip())

    def me(self):
        return self.realm.slack_user, self.channel

    def answer(self, value):
        try:
            want = json.loads(value)
            state = self.ask("decide", write_id=want["id"], sha=want["sha"], yes=want["yes"] is True, by="slack")
            self.say(f"D{want['id']} {state}.")
        except (broker.Refused, ValueError, KeyError, TypeError) as exc:
            self.say(f"Not done: {exc}")

    def command(self, text):
        head, colon, goal = text.partition(":")
        words = head.split()
        if text.lower() == "status":
            lines = top.render(self.realm, top.snapshot(self.realm), 90)[0][:-1]
            self.say("\n".join(line.rstrip() for _, line in lines))
        elif colon and goal.strip() and words and words[0].lower() == "do" and len(words) <= 2:
            try:
                job = self.ask("submit", title=goal.strip()[:80], prompt=goal.strip(), kind="plan",
                               repo=words[1] if len(words) == 2 else "")
                self.say(f"Queued as #{job}.")
            except broker.Refused as exc:
                self.say(f"Not queued: {exc}")
        else:
            self.say(HELP)

    def listen(self, ws):
        """Acknowledge each event first, then act. Slack resends what is not acknowledged, and a repeat is harmless."""
        seen = []
        while True:
            message = json.loads(ws.receive())
            if message.get("type") == "disconnect":
                return
            mark = message.get("envelope_id")
            if mark:
                ws.send(json.dumps({"envelope_id": mark}).encode())
                event = message.get("payload", {}).get("event_id", mark)
                if event not in seen:
                    seen = [*seen[-200:], event]
                    try:
                        self.hear(message.get("type"), message.get("payload", {}))
                    except Exception as exc:  # one bad message must not end the listening
                        print(f"slack: could not act on a message: {type(exc).__name__}: {exc}", flush=True)


def keep_telling(tell, pause=time.sleep):
    """Ends when the broker is gone. Slack being down only delays things; nothing is marked as told until it is."""
    misses = 0
    while misses < 5:
        try:
            tell()
            misses = 0
        except SlackDown as exc:
            print(f"slack: {exc}", flush=True)
            misses = 0
            pause(10)
        except OSError as exc:
            print(f"broker: {exc}", flush=True)
            misses += 1
            pause(2)


def loop(realm):
    bot, app = secret.read(realm, "slack-bot"), secret.read(realm, "slack-app")
    while True:
        try:
            channel = api(bot, "conversations.open", users=realm.slack_user)["channel"]["id"]
            break
        except SlackDown as exc:
            print(f"slack: {exc}; trying again", flush=True)
            broker.call(realm.socket, "untold")  # ends this helper if the broker is gone
            time.sleep(10)
    bridge = Bridge(realm, lambda op, **a: broker.call(realm.socket, op, **a),
                    lambda **a: api(bot, "chat.postMessage", **a), channel)

    def listen():
        while True:
            try:
                ws = WebSocket.connect(api(app, "apps.connections.open")["url"])
                try:
                    bridge.listen(ws)
                finally:
                    ws.close()
            except (SlackDown, OSError, ValueError) as exc:
                print(f"slack: {exc}; connecting again", flush=True)
                time.sleep(5)

    threading.Thread(target=listen, daemon=True).start()
    keep_telling(bridge.tell)
