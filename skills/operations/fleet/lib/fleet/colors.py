"""Window colors: one family for each group (the main group or an epic), one shade for each role.

Pure functions, no state. `Windows` hands out the slot (see launcher.py); the slot alone decides the family."""
import colorsys
import zlib

# One shade for each role, as a share of the family's worker shade. To give a new role its own shade, add a line here.
# A role not listed gets a stable shade of its own, from a hash of its name (see `shade`).
SHADES = {"top": 0.45, "dispatcher": 0.7, "worker": 1.0, "checker": 1.4}
SPREAD = (0.6, 1.3)  # the range for a role that is not listed
GOLDEN = 137.508  # degrees of hue between slots; the golden angle keeps any number of slots apart
MIN_VALUE = 0.15  # a black or very dark base is lifted to this brightness, so its shades can differ
SLOT_VALUE = 0.3  # the same for the later slots, which need room to differ from each other
MIN_SAT = 0.7  # a later slot gets at least this much color, so a gray base still gets a hue
LUMINANCE = 0.09  # most light a background may give; white text on it then has a contrast of 7.5:1 (7:1 needed)
MAX_VALUE_SHARE = 0.75  # the worker shade stays this far under the limit, so the checker shade has room above it


def shade(role) -> float:
    if role in SHADES:
        return SHADES[role]
    low, high = SPREAD
    return low + (high - low) * (zlib.crc32(role.encode()) % 1000) / 999


def luminance(rgb) -> float:
    """Relative luminance (WCAG) of three 0 to 65535 integers."""
    lin = [c / 65535 for c in rgb]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in lin]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast_with_white(rgb) -> float:
    return 1.05 / (luminance(rgb) + 0.05)


def _rgb(h, s, v):
    return tuple(round(c * 65535) for c in colorsys.hsv_to_rgb(h % 1.0, s, v))


def _limit(h, s) -> float:
    """The brightest value of this hue and saturation whose color still stays under LUMINANCE."""
    low, high = 0.0, 1.0
    for _ in range(20):
        mid = (low + high) / 2
        low, high = (mid, high) if luminance(_rgb(h, s, mid)) <= LUMINANCE else (low, mid)
    return low


def pick(base, slot, role) -> tuple:
    """The background of one window: `base` is the realm's color, `slot` the group's (0 is the main group)."""
    h, s, v = colorsys.rgb_to_hsv(*(c / 65535 for c in base))
    if slot:
        h, s = h + slot * GOLDEN / 360, max(s, MIN_SAT)
    v = min(max(v, SLOT_VALUE if slot else MIN_VALUE), _limit(h, s) * MAX_VALUE_SHARE)
    return _rgb(h, s, min(v * shade(role), _limit(h, s)))
