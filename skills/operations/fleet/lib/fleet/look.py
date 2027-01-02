"""How `fleet top` looks: symbols, widths, wrapping, the budget meter and colors. No ledger access here."""
import locale
import re
import unicodedata

SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
FANCY = {"running": "●", "queued": "○", "checking": "◐", "underway": "◑", "waiting": "◌", "review": "◆", "held": "■",
         "stalled": "▲", "failed": "✖", "done": "✔", "cancelled": "⊘", "idle": "·", "lost": "✖", "dead": "✖",
         "stopped": "–", "unknown": "?", "never": "–", "up": "●", "starting": "◌", "child": " "}
PLAIN = {"running": "*", "queued": ".", "checking": "~", "underway": ">", "waiting": ":", "review": "?", "held": "=",
         "stalled": "!", "failed": "x", "done": "+", "cancelled": "-", "idle": "_", "lost": "X", "dead": "X",
         "stopped": "-", "unknown": "?", "never": "-", "up": "*", "starting": "~", "child": " "}
STYLE = {"running": "good", "checking": "info", "queued": "", "underway": "info", "waiting": "dim", "review": "bad",
         "held": "bad", "stalled": "bad", "failed": "bad", "done": "dim", "cancelled": "dim", "idle": "dim",
         "lost": "bad", "dead": "bad", "stopped": "dim", "unknown": "dim", "never": "dim", "up": "good",
         "starting": "info", "child": "dim"}
# tree branches: (vertical, tee, last, fill)
GUIDE = {False: ("|", "+", "`", "-"), True: ("│", "├", "└", "─")}
# 256 colors are fixed palette numbers (16 to 255), which themes rarely change: (text, background)
PALETTE = {"bad": (203, -1), "good": (114, -1), "warn": (214, -1), "info": (117, -1), "title": (231, 24),
           "rule": (246, -1), "head": (117, -1), "dim": (248, -1), "name": (255, -1), "epic": (110, -1)}


def can_unicode() -> bool:
    try:
        ("".join(FANCY.values()) + SPIN + "█░─▕▏│├└").encode(locale.getpreferredencoding(False))
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def clean(text) -> str:
    """Only printable characters, so ledger text cannot move the cursor or send escape codes."""
    return "".join(c if c.isprintable() else " " for c in str(text))


def cells(char) -> int:
    if unicodedata.category(char) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


def width(text) -> int:
    return sum(cells(c) for c in text)


def fit(text, size, right=False) -> str:
    """Cut or pad text to exactly size screen cells."""
    out, used = "", 0
    for char in text:
        if used + cells(char) > size:
            break
        out, used = out + char, used + cells(char)
    pad = " " * (size - used)
    return pad + out if right else out + pad


def wrap(text, size, indent="") -> list:
    """Break text into lines of at most size screen cells, at spaces, with indent before each later line.

    A word longer than a line is broken. With under 8 cells left after the indent the text comes back whole, for the
    caller to cut."""
    if size - width(indent) < 8:
        return [text]
    out, line, used, fresh = [], "", 0, True
    for token in re.findall(r"\s+|\S+", text):
        if token.isspace():
            if used + width(token) <= size:
                line, used = line + token, used + width(token)
            continue
        if used + width(token) > size and not fresh:
            out.append(line.rstrip())
            line, used, fresh = indent, width(indent), True
        for char in token:
            if used + cells(char) > size and not fresh:
                out.append(line)
                line, used, fresh = indent, width(indent), True
            line, used, fresh = line + char, used + cells(char), False
    return out + [line.rstrip()]


def branch(stack, unit, fancy, tee=True) -> str:
    """The branch drawn before a tree line. `stack` says, for each depth from the outermost and ending with this
    line, whether that line was the last child of its parent. A parent that is not last gets a vertical line below
    it, one that is last gets blanks. `unit` is the cells for each depth (3 to 0: the indent that gives way on a
    narrow window). With `tee` False the text is for what hangs under this line, so it has no branch of its own."""
    if unit < 2:
        return " " * unit * len(stack)
    down, mid, end, fill = GUIDE[fancy]
    out = "".join(" " * unit if last else down + " " * (unit - 1) for last in (stack[:-1] if tee else stack))
    if tee:
        out += (end if stack[-1] else mid) + fill * (unit - 2) + " "
    return out


def pack(prefix, items, size, gap="  ") -> list:
    """Lines of prefix and items side by side. A line ends between items, never inside one."""
    indent, out, line, empty = " " * width(prefix), [], prefix, True
    for item in items:
        if not empty and width(line + gap + item) > size:
            out.append(line)
            line, empty = indent + item, False
        else:
            line, empty = line + ("" if empty else gap) + item, False
    return out + [line]


def ago(seconds) -> str:
    seconds = max(0, int(seconds))
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{seconds // size}{unit} ago"
    return f"{seconds}s ago"


def rule(label, size, fancy) -> str:
    """A section title with a line after it. Plain text gets just the label."""
    if not fancy:
        return f" {label}"
    head = f" ── {label} "
    return head + "─" * max(0, size - width(head))


def meter(spent, budget, size, fancy):
    """Returns the bar, a percent text and a style: green, then yellow, then red as the day budget fills."""
    share = spent / budget if budget > 0 else (1.0 if spent > 0 else 0.0)
    full = round(size * min(share, 1))
    on, off = ("█", "░") if fancy else ("#", ".")
    bar = on * full + off * (size - full)
    text = f"{share * 100:.0f}%" if budget > 0 else "no budget"
    style = "good" if share < 0.6 else "warn" if share < 0.85 else "bad"
    return ("▕" + bar + "▏" if fancy else "[" + bar + "]"), text, style


def spans(style, text):
    """Split a line into (style, text) pieces where parts of it have their own color.

    `job:state:state column:JOB column:why length:epic length:why style[:now start:now end]` is a row of the table:
    symbol and state in the state's color, the numbers quiet, its epic and [why] set apart in the JOB text, which
    starts at the JOB column. The NOW text, left of JOB, is between the now start and the now end."""
    kind, *part = style.split(":")
    if kind == "job":
        state, col, name, why, epic = part[0], *map(int, part[1:5])
        now = tuple(map(int, part[6:8])) or (name, name)
        cuts = [(0, 3, STYLE[state]), (3, col, "dim"), (col, col + 11, STYLE[state]), (col + 11, now[0], "dim"),
                (now[0], now[1], "info"), (now[1], name, "dim"),
                (name, name + why, part[5]), (name + why, name + why + epic, "epic"),
                (name + why + epic, None, "name")]
    elif style == "counts":
        out = []
        for piece in re.split(r"(\s{2,})", text):
            look = STYLE.get(next((s for s in STYLE if f" {s} " in f" {piece} "), ""), "")
            out.append((look, piece))
        return out
    else:
        return [(style, text)]
    return [(look, text[a:b]) for a, b, look in cuts if text[a:b]]


def styles(curses) -> dict:
    """Curses attributes by style name: 256 colors if there are, else 8, else bold and dim only."""
    base = {"": 0, "bad": curses.A_BOLD, "good": 0, "warn": curses.A_BOLD, "info": 0, "dim": curses.A_DIM,
            "title": curses.A_REVERSE | curses.A_BOLD, "head": curses.A_BOLD | curses.A_UNDERLINE,
            "rule": curses.A_DIM, "counts": 0, "name": 0, "epic": 0}
    if not curses.has_colors():
        return base
    curses.use_default_colors()
    big = curses.COLORS >= 256
    colors = PALETTE if big else {
        "bad": (curses.COLOR_RED, -1), "good": (curses.COLOR_GREEN, -1), "warn": (curses.COLOR_YELLOW, -1),
        "info": (curses.COLOR_CYAN, -1), "title": (curses.COLOR_BLACK, curses.COLOR_CYAN),
        "rule": (curses.COLOR_BLUE, -1), "head": (curses.COLOR_CYAN, -1), "epic": (curses.COLOR_CYAN, -1)}
    for pair, (name, (fore, back)) in enumerate(colors.items(), 1):
        curses.init_pair(pair, fore, back)
        own = name == "title" or big and name in ("rule", "dim", "name", "epic")  # the color alone, no bold or dim
        base[name] = (0 if own else base[name]) | curses.color_pair(pair)
    return base
