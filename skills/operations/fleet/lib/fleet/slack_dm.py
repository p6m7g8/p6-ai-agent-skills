"""The realm's Slack DM: asks for approval with buttons, and takes a few plain commands from one person."""
import json
import re
import threading
import time
import urllib.request

from . import broker, hlog, secret, top
from .handover import clean
from .websocket import WebSocket

HELP = "Say `status`, or `do: GOAL`, or `do REPO: GOAL`. Approve writes with the buttons."
NEWS = {"written": "done", "denied": "not done", "expired": "expired, not done",
        "unsure": "may have happened; please check by hand"}


class SlackDown(Exception):
    """Slack could not be reached or said no. Kept apart from OSError, which here means the broker is gone."""


class Rejected(SlackDown):
    """Slack read the message and refused its content. Sending it again would fail the same way."""


REFUSALS = {"invalid_blocks", "invalid_blocks_format", "msg_too_long", "msg_blocks_too_long", "invalid_arguments",
            "block_mismatch", "no_text"}


def api(token, method, **body):
    req = urllib.request.Request(f"https://slack.com/api/{method}", json.dumps(body).encode(), headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=30) as reply:
            answer = json.load(reply)
    except (OSError, ValueError) as exc:
        raise SlackDown(f"{method}: {exc}") from None
    if not answer.get("ok"):
        raise (Rejected if answer.get("error") in REFUSALS else SlackDown)(f"{method}: {answer.get('error')}")
    return answer


def plain(text):
    return {"type": "plain_text", "text": text, "emoji": False}


# Slack allows 50 blocks and 3000 characters of text in one block. One message stays well under that, in total too.
ATOM, BLOCK, TEXT, BLOCKS, MAX_PARTS = 2400, 2900, 7300, 46, 6
LABELS = {"title": "Title", "repo": "Repo", "branch": "Branch", "head": "Commit", "body": "Body",
          "changes": "Changed files"}
KINDS = {"github.draft_pr": "pull request"}
EVENTS = ("events_api", "interactive", "slash_commands")  # the kinds of Slack message the log may name
HEADING = re.compile(r"^ {0,3}#{1,6} +(\S.*)$")
FENCE = re.compile(r"^ {0,3}`{3,}([\w+.#-]*)\s*$")
HASH = re.compile("^[0-9a-f]{40}$")


def lit(text, **style):
    """Literal text. A payload value only ever goes into one of these, so Slack cannot read markup in it."""
    return {"type": "text", "text": text, **({"style": style} if style else {})}


def section(elements):
    return {"type": "rich_text_section", "elements": elements}


def pre(text):
    return {"type": "rich_text_preformatted", "elements": [lit(text)]}


def rich(elements):
    return {"type": "rich_text", "elements": elements}


def chunks(text, room):
    """Cut text into pieces of at most room characters, after a newline or space when there is one. Nothing is lost."""
    while len(text) > room:
        cut = max(text.rfind("\n", 0, room), text.rfind(" ", 0, room)) + 1 or room
        yield text[:cut]
        text = text[cut:]
    if text:
        yield text


def pieces(body):
    """Light reading of a GitHub body: headings bold, code fences monospaced. Only the # and a plain fence are dropped.
    A fence with a word keeps its line, and an empty code block shows its fence lines, so nothing is hidden."""
    out, text, code, opener = [], [], None, ""

    def block(end=None):
        body = "\n".join(code)
        if FENCE.match(opener).group(1):
            body = "\n".join([opener] + ([body] if body.strip() else [end] if end else []))
        elif not body.strip():
            body = "\n".join([opener] + ([end] if end else []))
        out.append(("pre", body, False))

    def flush():
        if "".join(text).strip():
            out.append(("text", "".join(text), False))
        text.clear()

    for line in body.split("\n"):
        fence = FENCE.match(line)
        if fence and (code is None or not fence.group(1)):
            flush()
            if code is not None:
                block(line)
            code, opener = ([], line) if code is None else (None, "")
        elif code is not None:
            code.append(line)
        elif HEADING.match(line):
            flush()
            out.append(("text", HEADING.match(line).group(1) + "\n", True))
        else:
            text.append(line + "\n")
    flush()
    if code is not None:
        block()
    return out


def atoms(parts):
    """Pieces of text as (elements, weight). Text in a row shares one section, so a long body has few elements."""
    out, run, size = [], [], 0
    for kind, text, bold in parts:
        for part in chunks(text, ATOM):
            if run and (kind == "pre" or size + len(part) + 4 > ATOM):
                out.append(([section(run)], size))
                run, size = [], 0
            if kind == "pre":
                out.append(([pre(part)], len(part) + 4))
            else:
                run.append(lit(part, bold=True) if bold else lit(part))
                size += len(part) + 4
    return out + ([([section(run)], size)] if run else [])


def field(key, value):
    """One payload field as rich_text blocks, each with its weight. Whatever the field is, all of it is shown."""
    value = clean(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))
    label = LABELS.get(key) or clean(key).replace("\n", " ")[:60] or "?"
    if key == "body":
        parts = atoms(pieces(value))
    elif key == "head" and HASH.match(value):
        parts = [([section([lit(f"{value[:9]} ({value})", code=True)])], 60)]
    elif "\n" in value or len(value) > 500 or key == "changes":
        parts = atoms([("pre", value, False)])
    else:
        parts = atoms([("text", value, False)])
    parts = parts or [([section([lit("(empty)")])], 10)]
    (first, weight), rest = parts[0], parts[1:]  # the label stays with the start of its value
    parts = [([section([lit(label, bold=True)]), *first], weight + len(label) + 4), *rest]
    out, cur, size = [], [], 0
    for elements, w in parts:
        if cur and size + w > BLOCK:
            out.append((rich(cur), size))
            cur, size = [], 0
        cur, size = cur + elements, size + w
    return out + [(rich(cur), size)]


def fields(payload):
    data = json.loads(payload)
    return [(k, data[k]) for k in [*(k for k in LABELS if k in data), *(k for k in data if k not in LABELS)]]


def question(row, realm) -> list:
    """Every field of the payload in full, over as many messages as it takes. The buttons go on the last one only.
    If it would take too many, there are no buttons at all: nobody approves what they cannot see."""
    name = f"D{row['id']}: {KINDS.get(row['action']) or clean(row['action'])[:60]}"
    command = f"Main will show it in your chat: reply yes D{row['id']} or no D{row['id']} there."
    groups, size = [[]], 0
    for key, value in fields(row["payload"]):
        for block, weight in field(key, value):
            if groups[-1] and (size + weight > TEXT or len(groups[-1]) >= BLOCKS):
                groups.append([])
                size = 0
            groups[-1].append(block)
            size += weight
    count = len(groups)

    def message(number, body, text, last=False):
        mark = f"Job #{row['job']}" + (f" · part {number} of {count}" if count > 1 and not text else "")
        blocks = [{"type": "header", "text": plain(name[:150])}, {"type": "context", "elements": [plain(mark)]}, *body]
        if last:
            def button(label, yes, style):
                value = json.dumps({"id": row["id"], "sha": row["sha"], "yes": yes})
                return {"type": "button", "text": plain(label), "style": style, "action_id": f"fleet_{label}".lower(),
                        "value": value}
            blocks += [{"type": "context", "elements": [plain("That is everything in this request.")]},
                       {"type": "actions", "elements": [button("Yes", True, "primary"), button("No", False, "danger")]}]
        return {"text": text or f"{name} (job #{row['job']})" + (f", part {number} of {count}" if count > 1 else ""),
                "blocks": blocks}

    if count <= MAX_PARTS:
        return [message(i, group, "", i == count) for i, group in enumerate(groups, 1)]
    lines = []
    for key, value in fields(row["payload"])[:15]:
        value = clean(value if isinstance(value, str) else json.dumps(value))
        label = (LABELS.get(key) or clean(key).replace("\n", " "))[:30]
        short = value if "\n" not in value and len(value) <= 100 else f"{len(value)} characters"
        lines.append(f"{label}: {short}")
    note = f"Too long for Slack: it would need {count} messages, so there are no buttons. Read it on the Mac, then run:"
    body = [{"type": "section", "text": plain(note)}, rich([pre("\n".join(lines))]), rich([pre(command)])]
    return [message(1, body, f"{name} is too long for Slack. {command}")]


class Bridge:
    def __init__(self, realm, ask, post, channel):
        self.realm, self.ask, self.post, self.channel = realm, ask, post, channel

    def say(self, text):
        self.post(channel=self.channel, text=text, blocks=[{"type": "section", "text": plain(text[:2900])}])

    def mono(self, text):
        """Fixed-width text, so columns line up."""
        blocks = [rich([pre(part)]) for part in chunks(clean(text), ATOM)][:3]
        self.post(channel=self.channel, text=f"Status of {self.realm.name}", blocks=blocks)

    def tell(self, wait=30):
        """Send each new question and outcome once. A request is marked as told only after all its parts are posted."""
        for row in self.ask("untold", wait=wait):
            try:
                if row["state"] == "asked":
                    for message in question(row, self.realm.name):
                        self.post(channel=self.channel, **message)
                    hlog.say(self.realm, "slack", f"D{hlog.num(row['id'])} shown, waiting for an answer")
                else:
                    head = f"D{row['id']} {NEWS.get(row['state'], row['state'])}."
                    result = clean(row["result"])[:500].strip()
                    body = [lit(head, bold=True), *([lit("\n" + result)] if result else [])]
                    self.post(channel=self.channel, text=head, blocks=[rich([section(body)])])
                    shown = hlog.word(row["state"], NEWS)
                    hlog.say(self.realm, "slack", f"D{hlog.num(row['id'])} outcome shown: {shown}")
            except Rejected as exc:  # Slack will never take this one, so say so once rather than block all later news
                print(f"slack: D{row['id']} was refused ({type(exc).__name__})", flush=True)
                if row["state"] == "asked":
                    self.say(f"D{row['id']} could not be shown in Slack. Main will show it in your chat: "
                             f"reply yes D{row['id']} or no D{row['id']} there.")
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
            lines = top.render(self.realm, top.snapshot(self.realm), 90, status=True)[0][:-1]
            self.mono("\n".join(line.rstrip() for _, line in lines))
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
                        kind = hlog.word(message.get("type"), EVENTS)
                        hlog.say(self.realm, "slack", f"{kind} message handled")
                    except Exception as exc:  # one bad message must not end the listening
                        print(f"slack: could not act on a message: {type(exc).__name__}", flush=True)


def keep_telling(tell, pause=time.sleep, log=lambda text: None):
    """Ends when the broker is gone. Slack being down only delays things; nothing is marked as told until it is."""
    misses, last = 0, ""
    while misses < 5:
        try:
            tell()
            misses, last = 0, ""
        except SlackDown as exc:
            print(f"slack: Slack is not answering ({type(exc).__name__})", flush=True)
            misses = 0
            if last != "slack":  # said when it starts, not every ten seconds
                log(f"Slack is not answering ({type(exc).__name__}); trying again")
            last = "slack"
            pause(10)
        except OSError as exc:
            print(f"broker: no answer ({type(exc).__name__})", flush=True)
            misses += 1
            log(f"broker did not answer ({type(exc).__name__}), miss {misses} of 5")
            pause(2)


def loop(realm):
    bot, app = secret.read(realm, "slack-bot"), secret.read(realm, "slack-app")
    while True:
        try:
            channel = api(bot, "conversations.open", users=realm.slack_user)["channel"]["id"]
            hlog.say(realm, "slack", "connected to the DM")
            break
        except SlackDown as exc:
            hlog.say(realm, "slack", f"could not open the DM ({type(exc).__name__}); trying again")
            print(f"slack: could not open the DM ({type(exc).__name__}); trying again", flush=True)
            broker.call(realm.socket, "untold")  # ends this helper if the broker is gone
            time.sleep(10)
    bridge = Bridge(realm, lambda op, **a: broker.call(realm.socket, op, **a),
                    lambda **a: api(bot, "chat.postMessage", **a), channel)

    def listen():
        while True:
            try:
                ws = WebSocket.connect(api(app, "apps.connections.open")["url"])
                hlog.say(realm, "slack", "listening")
                try:
                    bridge.listen(ws)
                finally:
                    ws.close()
            except (SlackDown, OSError, ValueError) as exc:
                hlog.say(realm, "slack", f"connection lost ({type(exc).__name__}); connecting again")
                print(f"slack: connection lost ({type(exc).__name__}); connecting again", flush=True)
                time.sleep(5)

    threading.Thread(target=listen, daemon=True).start()
    keep_telling(bridge.tell, log=lambda text: hlog.say(realm, "slack", text))
