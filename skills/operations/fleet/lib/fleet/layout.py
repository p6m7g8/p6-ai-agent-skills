"""Where the fleet's windows go: a pure function from window names and a screen to one rectangle per name."""
import math

MIN_W, MIN_H = 220, 130  # the smallest a window gets; past that, windows overlap rather than shrink
ROLES = ("top", "dispatcher", "worker", "checker")
HELPERS = ("broker", "scaler", "github-writer", "slack", "inbox", "reader")  # as launcher.HELPERS


def order(names) -> list:
    """Stable order: main group, then each epic by name; in a group top, dispatchers, workers, checkers by number;
    helper windows last."""
    def key(name):
        epic, _, short = name.rpartition(".")
        if name in HELPERS:
            return (1, "", len(ROLES), 0, name)
        role, digits = short.rstrip("0123456789"), short[len(short.rstrip("0123456789")):]
        return (0, epic and "~" + epic, ROLES.index(role) if role in ROLES else len(ROLES), int(digits or 0), name)
    return sorted(names, key=key)


def _spans(total, count, least) -> list:
    """(start, size) of `count` cells along one axis: equal and touching, or overlapping at `least` wide if needed."""
    least = min(least, total)
    size = max(total // count, least)
    step = (total - size) // (count - 1) if count > 1 else 0
    step = min(step, size) if size * count <= total else step
    return [(i * step, size) for i in range(count)]


def arrange(names, screen) -> dict:
    """`{name: (left, top, right, bottom)}` for each name; `screen` is `(left, top, width, height)`, y down.

    A grid that fills the screen. Every rectangle is inside the screen and at least MIN_W by MIN_H (or the whole
    screen if that is smaller); they overlap only when no grid of MIN_W by MIN_H cells holds that many windows."""
    names = order(names)
    if not names:
        return {}
    left, top, width, height = screen
    n = len(names)
    fits = [c for c in range(1, n + 1) if c * MIN_W <= width and math.ceil(n / c) * MIN_H <= height]
    if fits:  # a split with no overlap exists: take the one whose cells are closest to square
        cols = min(fits, key=lambda c: abs(width / c - height / math.ceil(n / c)))
    else:
        cols = max(1, min(n, round(math.sqrt(n * width / height))))
    rows = math.ceil(n / cols)
    xs, ys = _spans(width, cols, MIN_W), _spans(height, rows, MIN_H)
    found = {}
    for i, name in enumerate(names):
        (x, w), (y, h) = xs[i % cols], ys[i // cols]
        found[name] = (left + x, top + y, left + x + w, top + y + h)
    return found


def to_top(visible, full_height) -> tuple:
    """Turn AppKit's visible frame `(x, y, w, h)`, y up from the bottom, into `(x, top, w, h)` with y down."""
    x, y, w, h = visible
    return x, full_height - (y + h), w, h
