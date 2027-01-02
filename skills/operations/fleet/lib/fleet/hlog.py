"""One short, timestamped line in a helper's log, for the window that shows what the helper does.

`say` never raises and never waits long: a log must not change what a helper does. Write ids, kinds, states, counts,
names, and exception type names only; never a token, a prompt, a result, a message, search words, or a payload.

The log is also the helper's stdout and stderr (see cli.background), held open for append. So it is trimmed in place,
never replaced: when it passes CAP, the last KEEP bytes are moved to the front and the rest is cut off. Writers that
append go on at the new end; `watch` sees the file shrink and starts again at its top.
"""
import os
import threading
import time

from .handover import clean

CAP, KEEP = 512 * 1024, 128 * 1024  # bytes: the log may pass CAP only until the next line, then it is cut to KEEP
LINE = 300  # characters a line may have
_hold = threading.Lock()


def trim(path, keep=KEEP):
    """Cut the file to its last `keep` bytes, from a line start. It is opened without append: a positioned write on
    an append descriptor may go to the end instead."""
    fd = os.open(path, os.O_RDWR)
    try:
        size = os.fstat(fd).st_size
        tail = os.pread(fd, keep, max(0, size - keep))
        tail = tail[tail.find(b"\n") + 1:] if size > keep else tail
        os.pwrite(fd, tail, 0)
        os.ftruncate(fd, len(tail))
    finally:
        os.close(fd)


def say(realm, name, text, cap=CAP):
    """Append `HH:MM:SS text` to this helper's log. Returns whether it was written. Never raises."""
    try:
        line = f"{time.strftime('%H:%M:%S')} {' '.join(clean(str(text)).split())[:LINE]}\n"
        if not _hold.acquire(timeout=2):
            return False
        try:
            path = realm.state / f"{name}.log"
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, line.encode())
                over = os.fstat(fd).st_size > cap
            finally:
                os.close(fd)
            if over:
                trim(path, min(KEEP, cap // 2))
        finally:
            _hold.release()
        return True
    except Exception:  # a full disk, a missing folder, an odd value
        return False


def num(value) -> str:
    """A number for a line, and `?` for anything else, so that odd input from a socket cannot put text in the log."""
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else "?"


def word(value, allowed) -> str:
    """A word for a line if it is one of the known words, else `?`."""
    return value if isinstance(value, str) and value in allowed else "?"
