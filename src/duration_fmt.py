"""Small helpers that turn a number of seconds into short human text, e.g. 3725 -> "1h 2m".

Pure functions, no I/O. Added as a safe target for the self-improvement "write tests for an untested module" loop.
"""

_UNITS = (("d", 86400), ("h", 3600), ("m", 60), ("s", 1))


def split_duration(seconds):
    """Break a non-negative number of seconds into (days, hours, minutes, seconds). Fractions are dropped; negatives count as 0."""
    left = max(0, int(seconds))
    parts = []
    for _, size in _UNITS:
        parts.append(left // size)
        left %= size
    return tuple(parts)


def short_duration(seconds, max_parts=2):
    """The largest non-zero units, at most max_parts of them: 3725 -> "1h 2m", 59 -> "59s", 0 -> "0s"."""
    pieces = [f"{n}{label}" for (label, _), n in zip(_UNITS, split_duration(seconds)) if n]
    if not pieces:
        return "0s"
    return " ".join(pieces[:max(1, max_parts)])


def clock_duration(seconds):
    """Clock style: 3725 -> "1:02:05"; under an hour it is "2:05"; days are folded into the hours."""
    days, hours, minutes, secs = split_duration(seconds)
    hours += days * 24
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def is_long(seconds, threshold=3600):
    """True when the duration is at least the threshold (default one hour)."""
    return max(0, seconds) >= threshold


def parse_short(text):
    """Inverse of short_duration: "1h 2m" -> 3720. Unknown or malformed pieces are ignored."""
    sizes = dict(_UNITS)
    total = 0
    for piece in str(text).split():
        number, label = piece[:-1], piece[-1:]
        if number.isdigit() and label in sizes:
            total += int(number) * sizes[label]
    return total
