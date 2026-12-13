#!/usr/bin/env python3
"""Per-location settings. When the Pi moves to another network (another home,
another ISP) these must NOT carry over: your plan speed, which machine to run
the LAN speed test against, the services you watch there, who the provider is.

Stored in data/network_settings.json, keyed by network_id (see network_id.py):

  plan       {"down": Mbps, "up": Mbps}   speeds you pay for at this location
  lan_peer   host running `iperf3 -s`      (None = not set up here)
  lan_port   its port (default 5201)
  provider   {"name", "phone", "account", "website"}   for escalation
  notes      free text
  setup      how it is wired: "router", "modem", "combined" or "" (see netsetup.py)
  services   [{"name", "url"}] watched services (None = the defaults)

Older single-location installs kept some of these globally (plan.json,
services.json, LAN_IPERF_HOST in netmon.conf); while only one location exists
they are adopted into it, once.
"""
import fcntl
import json
import os
import re
from contextlib import contextmanager

import config

FILE = config.DATA_DIR / "network_settings.json"
MARKER = config.state_file("netsettings_migrated")
HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.\-]{0,251}[A-Za-z0-9])?$")

DEFAULTS = {
    "plan": {"down": 0, "up": 0},
    "lan_peer": None,
    "lan_port": None,
    "provider": {"name": "", "phone": "", "account": "", "website": ""},
    "notes": "",
    "setup": "",
    "services": None,
    "sla": {"price": 0.0, "target_pct": 99.9, "tiers": []},
    "modem": {"url": "", "user": "", "password": ""},
    "coords": {"lat": None, "lon": None, "source": None, "accuracy_m": None},     # exact position for the weather log; None = locate by public IP
}


@contextmanager
def _locked():
    with open(f"{FILE}.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _load():
    try:
        with open(FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(data):
    tmp = f"{FILE}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)     # may hold the modem login
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, FILE)


def _merged(saved):
    out = json.loads(json.dumps(DEFAULTS))
    for k, v in (saved or {}).items():
        if k in ("plan", "provider", "sla", "modem", "coords") and isinstance(v, dict):
            out[k].update(v)
        elif k in DEFAULTS:
            out[k] = v
    return out


def get(net_id):
    migrate_legacy()
    return _merged(_load().get(net_id))


def all_settings():
    migrate_legacy()
    return {nid: _merged(v) for nid, v in _load().items()}


_NUM = r"(-?\d{1,3}\.\d+)"
_COORD_PATTERNS = [                                   # most specific first; all need a decimal point so "12, 5" is never taken for a place
    re.compile(r"@" + _NUM + r",\s*" + _NUM),                                    # Google Maps  .../@41.12,-72.99,17z
    re.compile(r"!3d" + _NUM + r"!4d" + _NUM),                                   # Google Maps  ...!3d41.12!4d-72.99
    re.compile(r"[?&](?:q|ll|query|sll|center|daddr|destination)=" + _NUM + r",\s*" + _NUM),   # ?q=41.12,-72.99  Apple/Google/OSM
    re.compile(r"#map=\d+/" + _NUM + r"/" + _NUM),                               # openstreetmap.org/#map=17/41.12/-72.99
    re.compile(_NUM + r"\s*,\s*" + _NUM),                                       # 41.12, -72.99
]
_HEMI = re.compile(r"(\d{1,3}\.\d+)\s*\u00b0?\s*([NS])[\s,;]+(\d{1,3}\.\d+)\s*\u00b0?\s*([EW])", re.I)   # 41.12 N, 72.99 W


def parse_coords(text):
    """(lat, lon) from what you can copy on a phone: 'lat, lon', '41.12 N, 72.99 W', or a Google/Apple/OpenStreetMap link.
    Raises ValueError if no plausible coordinates are found."""
    from urllib.parse import unquote
    t = unquote(str(text or "")).strip()
    found = None
    m = _HEMI.search(t)
    if m:
        lat, lon = float(m.group(1)), float(m.group(3))
        found = (-lat if m.group(2).upper() == "S" else lat, -lon if m.group(4).upper() == "W" else lon)
    else:
        for pat in _COORD_PATTERNS:
            m = pat.search(t)
            if m:
                found = (float(m.group(1)), float(m.group(2)))
                break
    if not found or not (-90 <= found[0] <= 90 and -180 <= found[1] <= 180) or found == (0.0, 0.0):
        raise ValueError("couldn't find coordinates in that. Paste a map link, or type them like 41.1234, -72.9876")
    return found


def _clean_str(v, limit):
    s = str(v).strip()
    return s[:limit] if limit >= 300 else " ".join(s.split())[:limit]


def update(net_id, changes):
    """Validate and merge `changes` into a location's settings. Returns the merged settings."""
    migrate_legacy()
    clean = {}
    if "plan" in changes:
        p = changes["plan"] or {}
        plan = {}
        for k in ("down", "up"):
            if k in p:
                n = int(p[k])
                if not 0 <= n <= 100000:
                    raise ValueError("plan speeds must be between 0 and 100000 Mbps")
                plan[k] = n
        clean["plan"] = plan
    if "lan_peer" in changes:
        host = (changes["lan_peer"] or "").strip()
        if host and not HOST_RE.match(host):
            raise ValueError("lan_peer must be a hostname or IP address")
        clean["lan_peer"] = host or None
    if "lan_port" in changes:
        port = changes["lan_port"]
        if port in (None, ""):
            clean["lan_port"] = None
        else:
            port = int(port)
            if not 1 <= port <= 65535:
                raise ValueError("lan_port must be 1-65535")
            clean["lan_port"] = port
    if "provider" in changes:
        pr = changes["provider"] or {}
        clean["provider"] = {k: _clean_str(pr[k], 200) for k in ("name", "phone", "account", "website") if k in pr}
    if "sla" in changes:
        import sla
        s = changes["sla"] or {}
        clean_sla = {}
        if "price" in s:
            price = float(s["price"])
            if not 0 <= price <= 100000:
                raise ValueError("price must be between 0 and 100000")
            clean_sla["price"] = price
        if "target_pct" in s:
            target = float(s["target_pct"])
            if not 90 <= target <= 100:
                raise ValueError("promised uptime must be between 90 and 100 percent")
            clean_sla["target_pct"] = target
        if "tiers" in s:
            clean_sla["tiers"] = sla.parse_tiers(s["tiers"])
        clean["sla"] = clean_sla
    if "modem" in changes:
        m = changes["modem"] or {}
        clean_modem = {}
        if "url" in m:
            url = str(m["url"]).strip()
            if url and not re.match(r"^https?://[A-Za-z0-9.\-:]+(/\S*)?$", url):
                raise ValueError("modem address must look like http://192.168.100.1/")
            clean_modem["url"] = url
        for k in ("user", "password"):
            if k in m:
                clean_modem[k] = str(m[k])[:200]
        clean["modem"] = clean_modem
    if "coords" in changes:
        c = changes["coords"] or {}
        if c.get("text"):
            lat, lon = parse_coords(c["text"])
            source = "pasted"
        elif c.get("lat") in (None, "") or c.get("lon") in (None, ""):
            lat = lon = None
            source = None
        else:
            lat, lon = float(c["lat"]), float(c["lon"])
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError("coordinates must be latitude -90..90 and longitude -180..180")
            source = c.get("source") if c.get("source") in ("phone", "pasted", "typed") else "typed"
        acc = c.get("accuracy_m")
        clean["coords"] = {"lat": lat, "lon": lon, "source": source,
                           "accuracy_m": round(float(acc)) if (lat is not None and acc not in (None, "")) else None}
    if "setup" in changes:
        import netsetup
        setup = str(changes["setup"] or "")
        if setup and setup not in netsetup.SETUPS:
            raise ValueError("setup must be router, modem or combined")
        clean["setup"] = setup
    if "notes" in changes:
        clean["notes"] = _clean_str(changes["notes"], 4000)
    if "services" in changes:
        if changes["services"] is None:
            clean["services"] = None
        else:
            import service_check
            clean["services"] = service_check.validate_services(changes["services"])
    with _locked():
        data = _load()
        cur = _merged(data.get(net_id))
        for k, v in clean.items():
            if k in ("plan", "provider", "sla", "modem", "coords"):
                cur[k].update(v)
            else:
                cur[k] = v
        data[net_id] = cur
        _save(data)
    return cur


def plan(net_id):
    p = get(net_id)["plan"]
    return {"down": int(p.get("down") or 0), "up": int(p.get("up") or 0)}


def lan_peer(net_id, default_port=5201):
    s = get(net_id)
    return (s["lan_peer"] or "", int(s["lan_port"] or default_port))


# ------------------------------------------------------------ legacy migration
def migrate_legacy():
    """Adopt old global settings into the one location that exists. Runs once."""
    if os.path.exists(MARKER):
        return
    try:
        from network_id import list_networks
        networks = list_networks()
    except Exception:
        return
    if not networks:
        return                                   # fresh install: try again once the first network is registered
    if len(networks) == 1:
        nid = networks[0]["id"]
        with _locked():
            data = _load()
            cur = _merged(data.get(nid))
            legacy_plan = config.DATA_DIR / "plan.json"
            try:
                with open(legacy_plan) as f:
                    saved = json.load(f)
                cur["plan"] = {"down": int(saved.get("down", 0)), "up": int(saved.get("up", 0))}
                os.replace(legacy_plan, f"{legacy_plan}.migrated")
            except (OSError, ValueError):
                conf_down, conf_up = config.get_int("PLAN_DOWN_MBPS", 0), config.get_int("PLAN_UP_MBPS", 0)
                if (conf_down or conf_up) and not (cur["plan"]["down"] or cur["plan"]["up"]):
                    cur["plan"] = {"down": conf_down, "up": conf_up}
            legacy_services = config.DATA_DIR / "services.json"
            try:
                with open(legacy_services) as f:
                    services = json.load(f)
                if isinstance(services, list) and cur["services"] is None:
                    cur["services"] = services
                os.replace(legacy_services, f"{legacy_services}.migrated")
            except (OSError, ValueError):
                pass
            host = config.get("LAN_IPERF_HOST", "")
            if host and not cur["lan_peer"]:
                cur["lan_peer"] = host
                cur["lan_port"] = config.get_int("LAN_IPERF_PORT", 5201)
            data[nid] = cur
            _save(data)
    try:
        with open(MARKER, "w") as f:
            f.write("1")
    except OSError:
        pass
