"""Is a moment inside any of many time windows? Fast enough for thousands of windows and tens of thousands of readings."""
import bisect


def within(windows, pad=0):
    """A test for "a - pad <= t <= b + pad for some (a, b) in windows"."""
    starts, ends = [], []
    for a, b in sorted((a - pad, b + pad) for a, b in windows if b + pad >= a - pad):
        if ends and a <= ends[-1]:
            ends[-1] = max(ends[-1], b)
        else:
            starts.append(a)
            ends.append(b)

    def hit(t):
        i = bisect.bisect_right(starts, t) - 1
        return i >= 0 and t <= ends[i]
    return hit
