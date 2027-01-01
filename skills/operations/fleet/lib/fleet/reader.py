"""Answers lookup jobs: one read only search in one service, with this realm's login. No model runs here."""
import json
import os
from datetime import datetime, timedelta, timezone

from . import broker, runner
from .handover import clean
from .inbox import gws

MAX_WORDS = 200
MAX_ANSWER = 50_000


def gcal(realm, words, now, read=gws):
    """Events that match, from 90 days back to a year ahead."""
    def at(days):
        return (now + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    found = read(realm, "calendar", "events", "list", "--params", json.dumps(
        {"calendarId": "primary", "q": words, "timeMin": at(-90), "timeMax": at(365), "singleEvents": True,
         "orderBy": "startTime", "maxResults": 50}))
    for event in found.get("items", []):
        start = event.get("start", {})
        yield "\n".join([f"When: {start.get('dateTime') or start.get('date', '')}", f"What: {event.get('summary', '')}",
                         f"From: {event.get('organizer', {}).get('email', '')}", str(event.get("description", ""))])


SEARCHES = {"gcal": gcal}


def answer(realm, prompt, now=None, searches=SEARCHES) -> str:
    want = json.loads(prompt)
    source, words = want["source"], " ".join(clean(want["words"]).split())
    if source not in realm.lookups:
        raise ValueError(f"{source} is not allowed in this realm")
    if not words or len(words) > MAX_WORDS:
        raise ValueError(f"search words must be 1 to {MAX_WORDS} characters")
    found = [clean(item) for item in searches[source](realm, words, now or datetime.now(timezone.utc))]
    text = f"{len(found)} results in {source} for: {words}\n\n" + "\n\n---\n\n".join(found)
    return text if len(text) <= MAX_ANSWER else text[:MAX_ANSWER] + "\n\n[cut here: too long]"


def step(realm, ask, searches=SEARCHES, wait=30, epic=""):
    job = ask("claim", worker="reader", role="reader", wait=wait, epic=epic)
    if not job:
        return None
    try:
        with runner.beating(ask, job):
            ok, result = True, answer(realm, job["prompt"], searches=searches)
    except Exception as exc:  # odd data from outside may fail this lookup, never the reader
        ok, result = False, f"lookup failed: {type(exc).__name__}: {exc}"
    try:
        ask("finish", job_id=job["id"], lease=job["lease"], ok=ok, result=result)
    except broker.Refused as exc:
        print(f"#{job['id']} dropped: {exc}", flush=True)  # cancelled meanwhile
    return job


def loop(realm):
    """Ends when the broker does."""
    def ask(op, **args):
        return broker.call(realm.socket, op, **args)
    try:
        ask("hello", name="reader", role="reader", pid=os.getpid())
        while True:
            step(realm, ask)
    except OSError:
        return
