"""Small helpers that turn a byte count into short human text, e.g. 1536 -> "1.5 KB".

Pure functions, no I/O. A second safe target for the self-improvement "write tests for an untested module" loop.
"""

_STEPS = ("B", "KB", "MB", "GB", "TB")


def scale_bytes(count, base=1024):
    """Return (value, unit_index): the count divided down until it is below base, and how many divisions that took."""
    value = max(0.0, float(count))
    index = 0
    while value >= base and index < len(_STEPS) - 1:
        value /= base
        index += 1
    return value, index


def human_bytes(count, digits=1):
    """1536 -> "1.5 KB", 512 -> "512 B", 0 -> "0 B". Whole bytes are shown without decimals."""
    value, index = scale_bytes(count)
    if index == 0:
        return f"{int(value)} B"
    return f"{value:.{max(0, digits)}f} {_STEPS[index]}"


def human_rate(bits_per_second, digits=1):
    """Network style, in decimal bits: 12_500_000 -> "12.5 Mbit/s", 800 -> "800 bit/s"."""
    units = ("bit/s", "kbit/s", "Mbit/s", "Gbit/s")
    value, index = max(0.0, float(bits_per_second)), 0
    while value >= 1000 and index < len(units) - 1:
        value /= 1000
        index += 1
    if index == 0:
        return f"{int(value)} {units[0]}"
    return f"{value:.{max(0, digits)}f} {units[index]}"


def parse_bytes(text):
    """Inverse of human_bytes: "1.5 KB" -> 1536. Returns None when the text is not a number followed by a known unit."""
    parts = str(text).split()
    if len(parts) != 2 or parts[1] not in _STEPS:
        return None
    try:
        return int(float(parts[0]) * 1024 ** _STEPS.index(parts[1]))
    except ValueError:
        return None
