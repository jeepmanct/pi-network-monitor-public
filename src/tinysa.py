#!/usr/bin/env python3
"""Talks to a tinySA spectrum analyzer over its USB serial port (standard library only).

The tinySA shows up as /dev/ttyACM*. Its shell takes one command per line, echoes it, and ends each answer with "ch> ".
`scanraw` answers "{", then "x" and two bytes (low byte first) per point, then "}": the level is value / 32 minus the
"zero" level (174 on the Ultra models, 128 on the first tinySA), in dBm. It does not depend on what the screen shows.
"""
import fcntl
import glob
import os
import re
import select
import termios
import time
import tty
from pathlib import Path

PROMPT = b"ch> "
USB_IDS = ("0483", "5740")            # shared with other gadgets (NanoVNA), so the version text is checked too


class TinySAError(Exception):
    pass


def ports(sys_tty="/sys/class/tty"):
    """Serial ports whose USB ids fit a tinySA."""
    found = []
    for path in sorted(glob.glob(f"{sys_tty}/ttyACM*")):
        usb = Path(os.path.realpath(f"{path}/device")).parent
        try:
            ids = tuple((usb / f).read_text().strip().lower() for f in ("idVendor", "idProduct"))
        except OSError:
            continue
        if ids == USB_IDS:
            found.append("/dev/" + os.path.basename(path))
    return found


class TinySA:
    def __init__(self, path, timeout=5):
        self.timeout, self.buf = timeout, b""
        self.fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            fcntl.ioctl(self.fd, termios.TIOCEXCL)          # nobody else may open the port meanwhile
            tty.setraw(self.fd)
            self.sync()
            self.version = self.command("version").split("\n")[0].strip()
            if "tinysa" not in self.version.lower():
                raise TinySAError(f"not a tinySA: {self.version[:60]!r}")
            m = re.search(r"(-?\d+)\s*dBm", self.command("zero"))
            self.zero = int(m.group(1)) if m else (174 if "tinysa4" in self.version.lower() else 128)
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _write(self, data):
        end = time.monotonic() + self.timeout
        while data:
            if not select.select([], [self.fd], [], max(0, end - time.monotonic()))[1]:
                raise TinySAError("the tinySA does not take commands")
            data = data[os.write(self.fd, data):]

    def _more(self, timeout):
        """Wait for more bytes; an unplugged tinySA raises OSError or reads as empty."""
        if not select.select([self.fd], [], [], max(0, timeout))[0]:
            raise TinySAError("the tinySA stopped answering")
        got = os.read(self.fd, 65536)
        if not got:
            raise TinySAError("the tinySA was unplugged")
        self.buf += got

    def _until(self, mark, timeout=None):
        end = time.monotonic() + (timeout or self.timeout)
        while mark not in self.buf:
            self._more(end - time.monotonic())
        out, self.buf = self.buf.split(mark, 1)
        return out

    def sync(self):
        """Drop whatever was under way and get a fresh prompt."""
        end = time.monotonic() + 0.3
        self._write(b"\r")
        while True:                                        # swallow leftovers until it is quiet
            try:
                self._more(min(0.3, max(0.05, end - time.monotonic())))
            except TinySAError as e:
                if "unplugged" in str(e):
                    raise
                break
            if time.monotonic() > end + self.timeout:
                raise TinySAError("the tinySA keeps sending")
        self.buf = b""
        self._write(b"\r")
        self._until(PROMPT)

    def command(self, text):
        self._write(text.encode() + b"\r")
        answer = self._until(PROMPT).decode("ascii", "replace").replace("\r", "")
        return answer.split("\n", 1)[1] if "\n" in answer else ""        # the first line is the echo

    def set_up(self, attenuation, lna):
        """Input mode with a FIXED attenuation: on automatic, the noise floor would move by itself."""
        self.command("mode low input")
        self.command(f"attenuate {int(attenuation)}")
        self.command("lna " + ("on" if lna else "off"))
        self.command("spur auto")

    def scan(self, start, stop, points, rbw_khz, wait=20):
        """Levels in dBm at `points` steps from start; None when somebody used the tinySA's screen and cut the sweep short."""
        self.command(f"rbw {rbw_khz}")
        self._write(f"scanraw {int(start)} {int(stop)} {points}\r".encode())
        self._until(b"{", wait)
        levels, i = [], 0
        while True:
            while len(self.buf) <= i or (self.buf[i:i + 1] == b"x" and len(self.buf) < i + 3):
                self._more(wait)
            if self.buf[i:i + 1] == b"}":
                break
            if self.buf[i:i + 1] != b"x":
                self.sync()
                raise TinySAError("the sweep could not be read")
            levels.append(int.from_bytes(self.buf[i + 1:i + 3], "little") / 32 - self.zero)
            i += 3
        self.buf = self.buf[i + 1:]
        try:
            self._until(PROMPT, 2)
        except TinySAError:
            self.sync()                                    # a cut-short sweep ends without a prompt
        return levels if len(levels) == points else None

    def release(self):
        """Give the screen back to the person holding it."""
        self.command("rbw auto")
        self.command("attenuate auto")
        self.command("resume")
