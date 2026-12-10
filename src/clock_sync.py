#!/usr/bin/env python3
"""Is this device's clock synchronised? Evidence with wrong timestamps is worthless, so the report states it.

Reads chrony if it is installed, otherwise systemd-timesyncd through `timedatectl`. Recorded every few minutes by hop_loss.py as
clock_synchronized (0/1) and read live when the evidence report is built.
"""
import re
import subprocess


def _run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout


def parse_timedatectl(text):
    """{"synced": bool|None, "ntp": bool|None, "source": "timedatectl"} from `timedatectl show`."""
    kv = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    if "NTPSynchronized" not in kv:
        return None
    return {"synced": kv["NTPSynchronized"] == "yes", "ntp": kv.get("NTP") == "yes", "source": "timedatectl"}


def parse_chrony(text):
    """From `chronyc tracking`: synced when the leap status is Normal and a reference exists; offset in seconds."""
    leap = re.search(r"Leap status\s*:\s*(.+)", text)
    if not leap:
        return None
    off = re.search(r"System time\s*:\s*([\d.]+) seconds (fast|slow)", text)
    ref = re.search(r"Reference ID\s*:\s*(\S+)", text)
    synced = leap.group(1).strip() == "Normal" and bool(ref) and not ref.group(1).startswith("00000000")
    out = {"synced": synced, "ntp": True, "source": "chrony"}
    if off:
        out["offset_s"] = float(off.group(1)) * (1 if off.group(2) == "fast" else -1)
    return out


def status(run=_run):
    """Current clock state: {"synced", "ntp", "source", ["offset_s"]}; "synced" is None when it cannot be determined."""
    for cmd, parse in ((["chronyc", "tracking"], parse_chrony),
                       (["timedatectl", "show", "-p", "NTPSynchronized", "-p", "NTP"], parse_timedatectl)):
        try:
            got = parse(run(cmd))
        except (OSError, subprocess.SubprocessError):
            continue
        if got:
            return got
    return {"synced": None, "ntp": None, "source": None}


def influx_lines(st, base):
    return [] if st["synced"] is None else [f"clock_synchronized,{base} value={1 if st['synced'] else 0}"]


def sentence(st, synced_pct=None):
    """One line for the evidence report."""
    if st["synced"] is None:
        return "The clock's synchronisation status could not be read, so timestamps cannot be vouched for."
    src = {"chrony": "chrony", "timedatectl": "the system time service (NTP)"}.get(st["source"], "network time")
    text = (f"The NetMonitor Tool's clock is synchronised to network time ({src})" if st["synced"]
            else f"The NetMonitor Tool's clock is NOT currently synchronised to network time ({src}); timestamps may be off")
    if st.get("offset_s") is not None:
        text += f", offset {abs(st['offset_s']) * 1000:.1f} ms"
    if synced_pct is not None:
        text += f". It reported itself synchronised in {synced_pct:.0f}% of checks over the period"
    return text + "."


if __name__ == "__main__":
    print(sentence(status()))
