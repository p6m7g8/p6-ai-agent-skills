"""`fleet follow REALM NAME`: the window of one helper. It only reads the helper's log and follows it.

It holds no lock file and talks to nobody, so closing its window stops nothing, and a helper never needs it. Like
`fleet top`, it ends only when its window is closed (fleet down) or with Ctrl-C.
"""
import os
import re
import sys
import time

from . import launcher
from .handover import clean

SHOW = 40  # lines shown first
LOOK = 64 * 1024  # bytes read from the end of the log to find them
EVERY = 0.5  # seconds between looks
# Whole control sequences go, so that no stray `[31m` is left; clean() then drops any other control character.
SEQUENCE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[P^_X][^\x1b]*\x1b\\|\x1b[@-_]")


def plain(raw: bytes) -> str:
    text = SEQUENCE.sub("", raw.decode("utf-8", errors="replace"))
    return clean(text.replace("\r", "\n")).replace("\t", " ")


def run(realm, name, out=None, pause=time.sleep):
    """Show the last lines of the log, then follow it. Copes with a log that is missing, cut short, or replaced."""
    if name not in launcher.HELPERS:
        raise SystemExit(f"fleet: {name} is not a helper; the helpers are {', '.join(launcher.HELPERS)}")
    out = out or sys.stdout
    launcher.announce(realm, name)
    path = realm.state / f"{name}.log"
    ident, pos, rest, waited = None, 0, b"", False
    try:
        while True:
            head, limit = "", False
            try:
                with open(path, "rb") as log:
                    info = os.fstat(log.fileno())
                    key = (info.st_dev, info.st_ino)
                    if key != ident or info.st_size < pos:  # the first look, a replaced log, or a log cut short
                        head = "-- the log started again --\n" if ident is not None else ""
                        limit, rest = ident is None, b""
                        start = max(0, info.st_size - LOOK) if limit else 0
                        log.seek(start)
                        data = log.read()
                        pos = start + len(data)
                        if start:  # the first bytes are the middle of a line
                            data = data[data.find(b"\n") + 1:]
                        ident = key
                    else:
                        log.seek(pos)
                        data = log.read()
                        pos += len(data)
                waited = False
            except FileNotFoundError:
                ident, pos, rest, data = None, 0, b"", b""
                head = "" if waited else f"waiting for {path.name}\n"
                waited = True
            data = rest + data
            cut = data.rfind(b"\n") + 1
            rest = data[cut:][-4096:]
            text = plain(data[:cut])
            if limit:
                text = "".join(text.splitlines(keepends=True)[-SHOW:])
            if head or text:
                out.write(head + text)
                out.flush()
            pause(EVERY)
    except (KeyboardInterrupt, BrokenPipeError, ValueError):  # Ctrl-C, or the window went away
        return
