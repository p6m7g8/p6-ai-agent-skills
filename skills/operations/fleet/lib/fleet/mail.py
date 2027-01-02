"""Searches Gmail, but first saves every draft and every message it will touch. It can only list and get.

Gmail keeps no history of drafts, so a saved copy is the only way back. If anything cannot be saved, nothing is read.
"""
import base64
import binascii
import email
import email.policy
import json
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path

MAX_MAIL = 10
MAX_TEXT = 3000
IDENT = re.compile(r"[A-Za-z0-9_-]{1,128}")


class Mail:
    def __init__(self, realm, read, root=None, folder=True):
        """`folder=False` is for listing ids only: nothing is made on disk, and nothing can be saved."""
        self.realm, self.read = realm, read
        root = Path(root or os.environ.get("FLEET_MAIL_SNAPSHOTS") or Path.home() / ".gmail-snapshots")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.folder = root / f"{stamp}-fleet-{realm.name}-{secrets.token_hex(3)}"
        if folder:
            self.folder.mkdir(parents=True, mode=0o700)

    def ask(self, kind, verb, **params):
        if (kind, verb) not in {("drafts", "list"), ("drafts", "get"), ("messages", "list"), ("messages", "get")}:
            raise ValueError("mail can only be listed and read")
        return self.read(self.realm, "gmail", "users", kind, verb, "--params", json.dumps({"userId": "me", **params}))

    def every(self, kind, most=None, **params):
        """Ids from every page, each once, up to `most` if given. A repeated page is an error, not an endless loop."""
        ids, page, seen = {}, "", set()  # an id can move to the next page while we read
        while True:
            at = {"pageToken": page} if page else {}
            got = self.ask(kind, "list", maxResults=min(most or 100, 100), **params, **at)
            ids.update((item["id"], None) for item in got.get(kind, []))
            page = got.get("nextPageToken", "")
            if not page or (most and len(ids) >= most):
                return list(ids)[:most]
            if page in seen:
                raise OSError("Gmail sent the same page twice")
            seen.add(page)

    def save(self, name, ident, raw) -> bytes:
        if not IDENT.fullmatch(ident):
            raise ValueError("unexpected mail id")
        try:
            data = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        except (binascii.Error, TypeError) as exc:
            raise OSError(f"a {name} could not be saved: {exc}") from None
        if not data:
            raise OSError(f"a {name} came back empty")
        with open(self.folder / f"{name}-{ident}.eml", "xb") as out:
            os.fchmod(out.fileno(), 0o600)
            out.write(data)
        return data

    def save_drafts(self):
        for ident in self.every("drafts"):
            self.save("draft", ident, self.ask("drafts", "get", id=ident, format="raw")["message"]["raw"])

    def take(self, idents):
        """Each of these messages, read and saved. The raw bytes come back only when all are saved."""
        return [self.save("msg", ident, self.ask("messages", "get", id=ident, format="raw")["raw"])
                for ident in idents]

    def find(self, words):
        self.save_drafts()
        return self.take(self.every("messages", MAX_MAIL, q=words))


def parts(data):
    """Who, when, subject, the start of the plain text, and the names of attachments of one raw message."""
    mail = email.message_from_bytes(data, policy=email.policy.default)
    body = mail.get_body(("plain",))
    try:
        text = body.get_content() if body else "(no plain text)"
    except (LookupError, ValueError):
        text = "(unreadable text)"
    names = ", ".join(part.get_filename() or "unnamed" for part in mail.iter_attachments())
    return {"from": mail["from"] or "", "to": mail["to"] or "", "date": mail["date"] or "",
            "subject": mail["subject"] or "", "attachments": names or "none", "text": text[:MAX_TEXT]}


def gmail(realm, words, now, read, root=None):
    """The newest matches: who, when, subject, and the start of the plain text. Attachments are only named."""
    for data in Mail(realm, read, root).find(words):
        one = parts(data)
        yield "\n".join([f"From: {one['from']}", f"To: {one['to']}", f"Date: {one['date']}",
                         f"Subject: {one['subject']}", f"Attachments: {one['attachments']}", "", one["text"]])


QUERY = "newer_than:7d -in:sent -in:drafts -in:spam -in:trash"  # received mail; 7 days as the calendar
LISTED, PER_PASS, KEPT, HANDLED = 50, 10, 50, 2000


class Unread:
    """Offers new received mail to the inbox helper, for one realm. It only lists and gets.

    Each pass lists ids only. Drafts and messages are saved and read only for an id not handled yet, and the built item
    is kept in memory until the broker takes it or says it has it, so a refusal costs no second read.
    """

    def __init__(self, read, root=None):
        self.read, self.root = read, root
        self.handled, self.built = {}, {}  # oldest first

    def __call__(self, realm, now):
        ids = Mail(realm, self.read, self.root, folder=False).every("messages", LISTED, q=QUERY)
        new = [i for i in ids if i not in self.handled][:PER_PASS]
        self.built = {i: v for i, v in self.built.items() if i in ids}
        missing = [i for i in new if i not in self.built]
        if missing:
            box = Mail(realm, self.read, self.root)
            box.save_drafts()  # all saved before any message is read; a failure offers nothing from this pass
            for ident, data in zip(missing, box.take(missing)):
                one = parts(data)
                self.built[ident] = {"id": ident, "sender": one["from"], "title": one["subject"], "body": "\n".join(
                    [f"Date: {one['date']}", f"Attachments: {one['attachments']}", "", one["text"]])}
            while len(self.built) > KEPT:
                del self.built[next(iter(self.built))]
        return [self.built[i] for i in new if i in self.built]

    def done(self, item):
        self.built.pop(item["id"], None)
        self.handled[item["id"]] = None
        while len(self.handled) > HANDLED:
            del self.handled[next(iter(self.handled))]
