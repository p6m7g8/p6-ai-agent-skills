"""Answers lookup jobs: one read only search in one service, with this realm's login. No model runs here."""
import base64
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from . import broker, hlog, mail, runner, secret, slack_read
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


def gdrive(realm, words, now, read=gws):
    """Names and links of matching files, not their contents."""
    found = read(realm, "drive", "files", "list", "--params", json.dumps(
        {"q": f"fullText contains '{words}' and trashed = false", "pageSize": 50, "supportsAllDrives": True,
         "includeItemsFromAllDrives": True, "fields": "files(name,mimeType,modifiedTime,webViewLink)"}))
    for file in found.get("files", []):
        yield "\n".join([f"Name: {file.get('name', '')}", f"Type: {file.get('mimeType', '')}",
                         f"Changed: {file.get('modifiedTime', '')}", f"Link: {file.get('webViewLink', '')}"])


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the login to another host."""

    def redirect_request(self, *args):
        return None


def fetch(url, headers, body=None):
    """One request that reads. Some services take a search as a POST."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data, headers={"Accept": "application/json", "Content-Type": "application/json",
                                                     **headers})
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=30) as reply:
            return json.load(reply)
    except urllib.error.HTTPError as exc:
        raise OSError(f"{urllib.parse.urlsplit(url).hostname} said {exc.code}") from None


def atlassian(realm, product, path, **query):
    """One GET with the realm's read only token. Tokens with scopes work only through this host."""
    login = base64.b64encode(f"{realm.atlassian['user']}:{secret.read(realm, 'atlassian')}".encode()).decode()
    url = f"https://api.atlassian.com/ex/{product}/{realm.atlassian['cloud_id']}{path}?{urllib.parse.urlencode(query)}"
    return fetch(url, {"Authorization": f"Basic {login}"})


def jira(realm, words, now, read=atlassian):
    found = read(realm, "jira", "/rest/api/3/search/jql", jql=f'text ~ "{words}" ORDER BY updated DESC',
                 fields="summary,status,assignee,updated", maxResults=50)
    for issue in found.get("issues", []):
        have = issue.get("fields", {})
        yield "\n".join([f"{issue.get('key', '')}: {have.get('summary', '')}",
                         f"Status: {(have.get('status') or {}).get('name', '')}",
                         f"Assignee: {(have.get('assignee') or {}).get('displayName', 'nobody')}",
                         f"Updated: {have.get('updated', '')}"])


def confluence(realm, words, now, read=atlassian):
    found = read(realm, "confluence", "/wiki/rest/api/search", cql=f'type = page AND text ~ "{words}"', limit=25)
    for page in found.get("results", []):
        yield "\n".join([f"Title: {page.get('title', '')}", f"Changed: {page.get('lastModified', '')}",
                         f"Path: {page.get('url', '')}", str(page.get("excerpt", ""))])


HUBSPOT = {"companies": ("name", "domain"), "deals": ("dealname", "dealstage", "amount", "closedate")}


def hubspot(realm, words, now, read=fetch, token=secret.read):
    """Companies and deals. Never contacts: those are people's details, and few goals need them."""
    login = {"Authorization": f"Bearer {token(realm, 'hubspot')}"}
    for kind, fields in HUBSPOT.items():
        found = read(f"https://api.hubapi.com/crm/objects/2026-09/{kind}/search", login,
                     {"query": words, "limit": 25, "properties": list(fields)})
        for item in found.get("results", []):
            have = item.get("properties", {})
            yield "\n".join([f"Kind: {kind}", *(f"{name}: {have.get(name) or ''}" for name in fields)])


def rocketlane(realm, words, now, read=fetch, token=secret.read):
    query = urllib.parse.urlencode({"projectName.cn": words, "pageSize": 50})
    found = read(f"https://api.rocketlane.com/api/1.0/projects?{query}", {"api-key": token(realm, "rocketlane")})
    for item in found.get("data", []):
        yield "\n".join([f"Project: {item.get('projectName', '')}",
                         f"Customer: {(item.get('customer') or {}).get('companyName', '')}",
                         f"Status: {(item.get('status') or {}).get('label', '')}",
                         f"Dates: {item.get('startDate', '')} to {item.get('dueDate', '')}"])


def intercom(realm, words, now, read=fetch, token=secret.read):
    """Published help articles only. Never conversations, contacts, or companies: those hold people's details."""
    query = urllib.parse.urlencode({"phrase": words, "state": "published", "per_page": 25})
    found = read(f"https://api.intercom.io/articles/search?{query}",
                 {"Authorization": f"Bearer {token(realm, 'intercom')}"}).get("data") or {}
    for item in found.get("articles", []):
        yield "\n".join([f"Title: {item.get('title', '')}", f"Link: {item.get('url') or ''}",
                         str(item.get("description") or "")])


def gmail(realm, words, now, read=gws):
    return mail.gmail(realm, words, now, read)


def slack(realm, words, now, read=fetch, token=secret.read):
    """Messages and thread replies from the channels the realm lists, for the last 7 days."""
    return slack_read.search(realm, words, now, read, token)


SEARCHES = {"gmail": gmail, "gcal": gcal, "gdrive": gdrive, "jira": jira, "confluence": confluence,
            "hubspot": hubspot, "rocketlane": rocketlane, "intercom": intercom,
            "slack": slack}


def answer(realm, prompt, now=None, searches=SEARCHES) -> str:
    want = json.loads(prompt)
    # Letters, digits, and a few marks only, so the words cannot change the query they sit in.
    source, words = want["source"], " ".join(re.sub(r"[^\w\s.-]", " ", clean(want["words"])).split())
    if source not in realm.lookups:
        raise ValueError(f"{source} is not allowed in this realm")
    if not words or len(words) > MAX_WORDS:
        raise ValueError(f"search words must be 1 to {MAX_WORDS} characters")
    found = [clean(item) for item in searches[source](realm, words, now or datetime.now(timezone.utc))]
    text = f"{len(found)} results in {source} for: {words}\n\n" + "\n\n---\n\n".join(found)
    return text if len(text) <= MAX_ANSWER else text[:MAX_ANSWER] + "\n\n[cut here: too long]"


def source_of(realm, prompt) -> str:
    """The source a lookup names, if this realm allows it; the search words are never logged."""
    try:
        return hlog.word(json.loads(prompt).get("source"), realm.lookups)
    except (ValueError, AttributeError, TypeError):
        return "?"


def step(realm, ask, searches=SEARCHES, wait=30, epic=""):
    job = ask("claim", worker="reader", role="reader", wait=wait, epic=epic)
    if not job:
        return None
    look = f"lookup #{hlog.num(job['id'])}"
    hlog.say(realm, "reader", f"{look} taken: {source_of(realm, job['prompt'])}")
    try:
        with runner.beating(ask, job):
            ok, result, how = True, answer(realm, job["prompt"], searches=searches), "answered"
    except Exception as exc:  # odd data from outside may fail this lookup, never the reader
        ok, result, how = False, f"lookup failed: {type(exc).__name__}: {exc}", f"failed ({type(exc).__name__})"
    hlog.say(realm, "reader", f"{look} {how}")
    try:
        ask("finish", job_id=job["id"], lease=job["lease"], ok=ok, result=result)
    except broker.Refused:
        hlog.say(realm, "reader", f"{look} dropped: cancelled meanwhile")
        print(f"#{hlog.num(job['id'])} dropped: cancelled meanwhile", flush=True)  # cancelled meanwhile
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
