#!/usr/bin/env python3
"""How the home network is wired, and so what to call the device the monitor's cable goes into (its gateway).

The setup is chosen per location on the Settings or Locations page and stored in netsettings ("setup"):

  router    modem > router > Pi                         the gateway is your router
  modem     modem > Pi, your router on another port     the gateway is the modem; your router is NOT on the measured path
  combined  one modem/router box > Pi                   the gateway is that box
  ""        not chosen                                  the wording from before there was a choice

Every page, report, alert and AI prompt takes its names for that device from here. Features that are about your router itself
(router log, Router Wi-Fi, outside logins, Wi-Fi channels) always say router and do not use this.

MODEM_MOVE_AT in netmon.conf is only a date: when the monitor's cable moved from the router to the modem. Readings from
before it were taken behind the router, whatever is chosen for now. The chosen setup says what is true since; with "router"
or "combined" chosen the date has nothing to separate. With a date and no choice, readings since it are at the modem.
"""
import re
import time
from dataclasses import dataclass
from datetime import datetime

import config
import netsettings
from network_id import get_network_id

SETUPS = ("router", "modem", "combined")
_NOUN = {"router": "router", "modem": "modem", "combined": "modem/router"}
_EITHER = "router or modem"


@dataclass(frozen=True)
class Words:
    """Names for the gateway. `gw` and `hop1` differ only when nothing is chosen: some sentences have always said "router"
    and others "modem", and both are kept as they were for installs that choose nothing."""
    setup: str | None          # a SETUPS key, "mixed" (the period spans a move) or None
    gw: str = "router"
    hop1: str = "modem"
    either: str = _EITHER

    @property
    def Gw(self):
        return self.gw[0].upper() + self.gw[1:]

    @property
    def Hop1(self):
        return self.hop1[0].upper() + self.hop1[1:]

    @property
    def at_modem(self):
        """True when the gateway is the modem (or the box that is both), so there is no router of yours on the path."""
        return self.setup in ("modem", "combined")


def for_setup(setup):
    if setup == "mixed":
        return Words("mixed", _EITHER, _EITHER, _EITHER)
    if setup in _NOUN:
        n = _NOUN[setup]
        return Words(setup, n, n, n)
    return Words(None)


UNSET = for_setup(None)


def move_time():
    """When the monitor was moved from the router to the modem (MODEM_MOVE_AT), local time; None when it never was."""
    raw = (config.get("MODEM_MOVE_AT", "") or "").strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(raw, fmt).astimezone()
        except ValueError:
            continue
    return None


def configured(net_id=None):
    """The setup chosen for a location, or "" when none is."""
    value = netsettings.get(net_id or get_network_id()).get("setup")
    return value if value in SETUPS else ""


def move_for(net_id=None):
    """The move date, if it separates two periods at this location; else None."""
    return None if configured(net_id) in ("router", "combined") else move_time()


def _setup_at(chosen, move, t):
    if move and t < move.timestamp() and chosen != "combined":
        return "router"
    return chosen or ("modem" if move else None)


def words(net_id=None, t=None, since=None):
    """The names as of time t (epoch seconds, default now). With `since`, for a whole period: if the device changed during
    it, "router or modem"."""
    if net_id and not isinstance(net_id, str):        # a list of linked network ids: the first is the current one
        net_id = list(net_id)[0]
    chosen, move = configured(net_id), move_time()
    t = t or time.time()
    setup = _setup_at(chosen, move, t)
    if since is not None and _setup_at(chosen, move, since) != setup:
        setup = "mixed"
    return for_setup(setup)


def span(times, net_id=None):
    """words() for a set of readings taken at these times (epoch seconds); now when there are none."""
    times = [x for x in times if x]
    return words(net_id, max(times), min(times)) if times else words(net_id)


# "your router" / "your modem" as a name for the gateway, not the device's own Wi-Fi, lights, status page and so on
_STORED = re.compile(r"\b([Yy]our) (?:router|modem)\b(?!/)(?!['’]s (?:Wi-Fi|lights|status|event|log|own page))(?! (?:Wi-Fi|log))")


def rephrase(text, w):
    """A stored sentence (event, alert, outage summary) with the gateway named as it is now understood. Records are never
    rewritten; unchanged when no setup is known."""
    return _STORED.sub(lambda m: f"{m[1]} {w.gw}", text) if w.setup and text else text


def describe(w, net_id=None):
    """A sentence or two about the layout for an AI prompt; "" when none is known."""
    if not w.setup:
        return ""
    move = move_for(net_id)
    text = {
        "router": "The measuring computer is wired to the customer's own router, which sits behind the modem.",
        "modem": "The measuring computer is wired straight into the modem. The customer's own router is on a separate port of that modem and is NOT on the "
                 "measured path: nothing measured here says anything about that router, so never blame it or clear it. The gateway, or first device, is the modem.",
        "combined": "The measuring computer is wired to a single combined modem/router box, which is both the gateway and the modem.",
        "mixed": "The measuring computer was moved during this period, from behind the customer's router to the modem.",
    }[w.setup]
    if move and w.setup in ("modem", "mixed"):
        text += f" Measurements before {move:%Y-%m-%d %H:%M} were taken behind the router."
    return "Network layout: " + text


def public(net_id=None):
    """What the web pages need to name things."""
    net_id = net_id or get_network_id()
    w = words(net_id)
    return {"network_id": net_id, "chosen": configured(net_id), "setup": w.setup, "gw": w.gw, "Gw": w.Gw, "hop1": w.hop1, "Hop1": w.Hop1,
            "either": w.either, "at_modem": w.at_modem}
