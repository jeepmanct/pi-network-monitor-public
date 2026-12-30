#!/usr/bin/env python3
"""Records radio noise with a tinySA spectrum analyzer plugged into the Pi, for the Line Noise page.

Sweeps 5 to 85 MHz over and over (where a cable modem sends, and where noise from a building gets in) and stores, once a minute,
the usual and the highest level of each 1 MHz. Every 10 minutes one sweep of 85 to 800 MHz. With no tinySA plugged in it waits;
plug one in and it starts by itself. It only listens: the tinySA is put in input mode and never transmits.
See noise.py for what is stored.
"""
import logging
import signal
import statistics
import sys
import time

import config
import noise
import tinysa

LOOK_EVERY_S = 10
WIDE_EVERY_S = 600
stopping = False


def slices(sweeps, count):
    """(typical, highest) level of each of `count` equal slices over some sweeps of the same points."""
    per = len(sweeps[0]) // count
    cells = [[v for s in sweeps for v in s[i * per:(i + 1) * per]] for i in range(count)]
    return [round(statistics.median(c), 1) for c in cells], [round(max(c), 1) for c in cells]


def record(kind, sweeps, setup, minute):
    typ, top = slices(sweeps, noise.RANGES[kind]["slices"])
    noise.append({"t": int(minute), "r": kind, "s": setup["id"], "n": len(sweeps), "typ": typ, "max": top})
    if kind == "low":
        points = list(zip(*sweeps))
        noise.write("latest.json", {"t": int(minute), "s": setup["id"], "typ": [round(statistics.median(p), 1) for p in points],
                                    "max": [round(max(p), 1) for p in points]})


def status(state, now, **more):
    noise.write("status.json", {"t": int(now), "state": state, **more})


def sweep(device, kind):
    r = noise.RANGES[kind]
    return device.scan(r["start"] * noise.MHZ, r["stop"] * noise.MHZ, r["points"], r["rbw"])


def run(device, clock=time.time, stop=lambda: stopping):
    """Sweep until told to stop; raises when the tinySA goes away. A minute's sweeps are stored when the minute is over, or as
    soon as the setup changes, so two places are never mixed in one line."""
    setup, sweeps, minute, wide_at, cut = None, [], None, 0, 0
    while not stop():
        now, wanted = clock(), noise.setups()[-1]
        this = now // 60 * 60
        if sweeps and (this != minute or wanted != setup):
            record("low", sweeps, setup, minute)
            status("recording", now, version=device.version, sweeps=len(sweeps))
            sweeps = []
        if wanted != setup:
            device.set_up(wanted["attenuation"], wanted["lna"])
            setup, wide_at = wanted, 0
            status("recording", now, version=device.version, sweeps=0)
        minute = this
        if now - wide_at >= WIDE_EVERY_S:
            got = sweep(device, "wide")
            if got and noise.setups()[-1] == setup:
                record("wide", [got], setup, minute)
                wide_at = now
        got = sweep(device, "low")
        cut = 0 if got else cut + 1
        if cut >= 20:
            raise tinysa.TinySAError("the sweeps keep being cut short")
        if got and noise.setups()[-1] == setup:          # the loop may have been moved during this sweep
            sweeps.append(got)
    if sweeps:
        record("low", sweeps, setup, minute)


def _stop(*_):
    global stopping
    stopping = True


def pause(seconds):
    end = time.monotonic() + seconds
    while not stopping and time.monotonic() < end:
        time.sleep(0.5)


def main():
    config.setup_logging("noise")
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    said = pruned = None
    while not stopping:
        now = time.time()
        if now // 86400 != pruned:
            noise.prune(now)
            pruned = now // 86400
        found, problem = tinysa.ports(), None
        for path in found:
            device = None
            try:
                device = tinysa.TinySA(path)
                logging.info("recording with %s on %s", device.version, path)
                said = None
                run(device)
            except (tinysa.TinySAError, OSError) as e:
                problem = str(e)[:200]
            finally:
                if device:
                    if problem is None:
                        try:
                            device.release()
                        except (tinysa.TinySAError, OSError):
                            pass
                    device.close()
            if stopping:
                break
        if stopping:
            break
        if problem != said or not found:
            if problem and problem != said:
                logging.warning("tinySA: %s", problem)
            said = problem
        status("trouble" if found and problem else "waiting", time.time(), problem=problem if found else None)
        pause(LOOK_EVERY_S)
    status("stopped", time.time())
    return 0


if __name__ == "__main__":
    sys.exit(main())
