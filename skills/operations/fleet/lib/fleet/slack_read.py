"""Searches the Slack channels a realm lists, or lists their recent messages. It can only call
conversations.history and conversations.replies."""
import urllib.parse
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

METHODS = {"conversations.history", "conversations.replies"}
DAYS, PAGES, PAGE_SIZE, MOST, TITLE = 7, 50, 200, 100, 60


def call(read, token, method, **query):
    """One GET that reads, with the token only in a header. Slack answers ok: false with a 200."""
    if method not in METHODS:
        raise ValueError("slack can only read channel history and threads")
    got = read(f"https://slack.com/api/{method}?{urllib.parse.urlencode(query)}", {"Authorization": f"Bearer {token}"})
    if not isinstance(got, dict) or got.get("ok") is not True:
        why = got.get("error") if isinstance(got, dict) else None
        raise OSError(f"Slack said {why or 'no'}")
    return got


def every(read, token, method, **query):
    """Messages from every page. A repeated cursor, or more pages than the limit, is an error, never a short answer."""
    seen, cursor = set(), ""
    for _ in range(PAGES):
        at = {"cursor": cursor} if cursor else {}
        got = call(read, token, method, **query, limit=PAGE_SIZE, **at)
        yield from (m for m in got.get("messages") or [] if isinstance(m, dict))
        cursor = str((got.get("response_metadata") or {}).get("next_cursor") or "")
        if not cursor:
            return
        if cursor in seen:
            raise OSError("Slack sent the same page twice")
        seen.add(cursor)
    raise OSError(f"Slack has more than {PAGES} pages of {method}; the search would be incomplete")


def stamp(message):
    try:
        ts = Decimal(str(message.get("ts")))
        datetime.fromtimestamp(float(ts), timezone.utc)
    except (InvalidOperation, ValueError, OverflowError, OSError):
        return None
    return ts if ts.is_finite() else None


def unescape(text):
    for code, sign in (("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&")):  # Slack escapes only these, & last
        text = text.replace(code, sign)
    return text


def show(channel, ts, message, text):
    when = datetime.fromtimestamp(float(ts), timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    files = message.get("files") if isinstance(message.get("files"), list) else []
    names = ", ".join(str(f.get("name") or "unnamed") if isinstance(f, dict) else "unnamed" for f in files)
    who = message.get("user") or message.get("bot_id") or ""
    return "\n".join([f"Channel: {channel}", f"When: {when}", f"User: {who}", f"Files: {names or 'none'}", "", text])


def recent(realm, now, read, token):
    """Every message and thread reply of the last 7 days in the listed channels, each once: (ts, channel, message)."""
    login = token(realm, "slack-read")
    oldest = Decimal(str((now - timedelta(days=DAYS)).timestamp()))
    have = {}
    for channel in realm.slack_channels:
        for top in every(read, login, "conversations.history", channel=channel, oldest=f"{oldest:.6f}"):
            count = top.get("reply_count")
            if isinstance(count, int) and count > 0:
                thread = top.get("thread_ts") or top.get("ts")
                for reply in every(read, login, "conversations.replies", channel=channel, ts=str(thread)):
                    have[(channel, str(reply.get("ts")))] = reply
            have[(channel, str(top.get("ts")))] = top
    for (channel, _), message in have.items():
        ts = stamp(message)
        if ts is not None and ts >= oldest:
            yield ts, channel, message


def search(realm, words, now, read, token):
    """The newest matches from the last 7 days in the listed channels, each message once."""
    wanted, kept = [w.casefold() for w in words.split()], []
    for ts, channel, message in recent(realm, now, read, token):
        text = unescape(str(message.get("text") or ""))
        if all(w in text.casefold() for w in wanted):
            kept.append((ts, channel, message, text))
    kept.sort(key=lambda k: (k[0], k[1]), reverse=True)
    for ts, channel, message, text in kept[:MOST]:
        yield show(channel, ts, message, text)


def housekeeping(message):
    """Joins, leaves, topic changes and the like: channel notices, not something a person wrote."""
    kind = str(message.get("subtype") or "")
    return kind.startswith(("channel_", "group_")) or kind in {"pinned_item", "unpinned_item", "reminder_add"}


def messages(realm, now, read, token):
    """Items for every recent message and thread reply in the listed channels, housekeeping aside. Newest first."""
    kept = [(ts, channel, message) for ts, channel, message in recent(realm, now, read, token)
            if not housekeeping(message)]
    kept.sort(key=lambda k: (k[0], k[1]), reverse=True)
    for ts, channel, message in kept:
        text = unescape(str(message.get("text") or ""))
        yield {"id": f"{channel}-{ts}", "sender": str(message.get("user") or message.get("bot_id") or ""),
               "title": f"{channel}: {' '.join(text.split())[:TITLE]}", "body": show(channel, ts, message, text)}
