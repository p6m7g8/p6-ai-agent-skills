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
    def __init__(self, realm, read, root=None):
        self.realm, self.read = realm, read
        root = Path(root or os.environ.get("FLEET_MAIL_SNAPSHOTS") or Path.home() / ".gmail-snapshots")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.folder = root / f"{stamp}-fleet-{realm.name}-{secrets.token_hex(3)}"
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

    def find(self, words):
        self.save_drafts()
        for ident in self.every("messages", MAX_MAIL, q=words):
            yield self.save("msg", ident, self.ask("messages", "get", id=ident, format="raw")["raw"])


def gmail(realm, words, now, read, root=None):
    """The newest matches: who, when, subject, and the start of the plain text. Attachments are only named."""
    for data in Mail(realm, read, root).find(words):
        mail = email.message_from_bytes(data, policy=email.policy.default)
        body = mail.get_body(("plain",))
        try:
            text = body.get_content() if body else "(no plain text)"
        except (LookupError, ValueError):
            text = "(unreadable text)"
        names = ", ".join(part.get_filename() or "unnamed" for part in mail.iter_attachments())
        yield "\n".join([f"From: {mail['from'] or ''}", f"To: {mail['to'] or ''}", f"Date: {mail['date'] or ''}",
                         f"Subject: {mail['subject'] or ''}", f"Attachments: {names or 'none'}", "", text[:MAX_TEXT]])
