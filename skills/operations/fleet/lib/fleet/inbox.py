"""Brings in items from outside services. Each waits for a person's yes before any model sees it."""
import itertools
import json
import os
import subprocess
import time
from datetime import datetime, timedelta, timezone

from . import broker, intake, mail, secret, slack_read
from .sandbox import SandboxError

EVERY = 300  # seconds; these services cannot tell a laptop that something changed
BEAT = 3
LOOK_BACK = timedelta(days=7)  # so what found no room, or came while the Mac was off, still gets in


def gws(realm, *args):
    """Run one read with this realm's Google login and nothing else from the caller's environment."""
    env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "GOOGLE_WORKSPACE_CLI_CONFIG_DIR": realm.gws_config}
    done = subprocess.run(["gws", *args], env=env, capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise OSError(f"gws failed: {done.stderr.strip()[-200:]}")
    return json.loads(done.stdout)


def gcal(realm, now, read=gws):
    """Invitations other people made or changed lately."""
    since = (now - LOOK_BACK).strftime("%Y-%m-%dT%H:%M:%SZ")
    found = read(realm, "calendar", "events", "list", "--params", json.dumps(
        {"calendarId": "primary", "updatedMin": since, "orderBy": "updated", "maxResults": 2500}))
    for event in found.get("items", []):
        if event.get("status") == "cancelled" or event.get("organizer", {}).get("self"):
            continue
        start, sender = event.get("start", {}), event.get("organizer", {}).get("email", "")
        yield {"id": event["id"], "title": event.get("summary", ""), "sender": sender,
               "body": f"Starts: {start.get('dateTime') or start.get('date', '')}\n{event.get('description', '')}"}


def slack(realm, now):
    """Recent messages and thread replies in this realm's channels, with the `slack-read` token."""
    from . import reader  # reader imports this module, so not at the top
    return slack_read.messages(realm, now, reader.fetch, secret.read)


# Gmail keeps what it has seen in memory: one helper runs for one realm.
READERS = {"gcal": gcal, "gmail": mail.Unread(gws), "slack": slack}
KNOWN = (broker.Refused, OSError, ValueError, KeyError, SandboxError, subprocess.SubprocessError)


def reason(exc):
    """What to say of a failure. Only known kinds give their text, and never more than a line."""
    text = f"{type(exc).__name__}: {exc}" if isinstance(exc, KNOWN) else type(exc).__name__
    return intake.line(text)[:300]


def turns(lists):
    """One item from each source in turn, so one busy source cannot keep the others out of the places."""
    for row in itertools.zip_longest(*lists):
        yield from (pair for pair in row if pair)


def step(realm, ask, now=None, readers=READERS, said=()):
    """Offer everything new. One refused item does not hold up the rest. Returns how many were new, and the notes made.

    `said` holds the notes of the last pass, so a trouble that lasts is noted once. A reader with a `done` method is
    told of each item the broker took or already had, and only of those: the rest come again.
    """
    now, new, notes, found = now or datetime.now(timezone.utc), 0, set(), []

    def note(source, exc):
        text = f"{source}: {reason(exc)}"
        if text not in notes and text not in said:
            ask("note", text=text)
        notes.add(text)

    for source in realm.inputs:
        try:
            found.append([(source, item) for item in readers[source](realm, now)])
        except Exception as exc:  # one source's trouble, whatever it is, stops only that source
            note(source, exc)
    for source, item in turns(found):
        try:
            new += ask("offer", source=source, item=item) is not None
        except broker.Refused as exc:
            note(source, exc)
            continue
        except ValueError as exc:
            note(source, exc)
        getattr(readers[source], "done", lambda _: None)(item)
    return new, notes


def rest(ping, pause=time.sleep):
    """Wait for the next round, but ask the broker for a sign of life every few seconds, so this ends soon after it."""
    for _ in range(0, EVERY, BEAT):
        pause(BEAT)
        ping()


def loop(realm):
    """Ends when the broker does."""
    said = ()
    while True:
        try:
            _, said = step(realm, lambda op, **args: broker.call(realm.socket, op, **args), said=said)
            rest(lambda: broker.call(realm.socket, "untold"))
        except OSError:
            return
