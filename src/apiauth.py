#!/usr/bin/env python3
"""Who must log in to the control-panel API.

AUTH_MODE (netmon.conf):
  tailnet (default)  no login for requests that arrive over Tailscale (from this machine, which is how `tailscale serve` delivers
                     them, or from a Tailscale address); plain LAN requests still need the login
  always             everyone logs in, as before

"Arrived over Tailscale" is only believed when ALL of these hold, otherwise the request simply needs the login like any other:
  * the connection came from loopback or a Tailscale address (a LAN address cannot pretend to be either)
  * it did not come in through Tailscale Funnel (Funnel adds a Tailscale-Funnel-Request header)
  * the Host header is a name this machine is known by, or an IP address (defeats DNS rebinding)
  * the browser did not mark it cross-site (Sec-Fetch-Site), so a web page you merely visit cannot drive the API
CORS is limited to the same host (the UI on one port talking to the API on another) instead of open to every website.
"""
import ipaddress
from urllib.parse import urlparse

from flask import request

import config

TAILNET_V4 = ipaddress.ip_network("100.64.0.0/10")
TAILNET_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")


def mode():
    return "always" if str(config.get("AUTH_MODE", "tailnet")).strip().lower() == "always" else "tailnet"


def _peer_ok(addr):
    try:
        ip = ipaddress.ip_address((addr or "").split("%")[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip in TAILNET_V4 or ip in TAILNET_V6


def host_of(value):
    """Hostname from a Host header ('pi.local:5050', '[::1]:5050') or an Origin URL."""
    v = (value or "").strip()
    if "://" in v:
        return (urlparse(v).hostname or "").lower()
    if v.startswith("["):
        return v[1:].split("]")[0].lower()
    return v.rsplit(":", 1)[0].lower() if v.count(":") == 1 else v.lower()


def host_ok(host):
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return True                                  # an IP literal cannot be a rebinding hostname
    except ValueError:
        pass
    extra = {h.strip().lower() for h in str(config.get("API_ALLOWED_HOSTS", "")).split(",") if h.strip()}
    own = (config.HOSTNAME or "").lower()
    return host == "localhost" or host.endswith(".ts.net") or host in extra or (own and host in (own, own + ".local"))


def trusted(req=None):
    """True when this request may skip the login."""
    req = req or request
    if mode() != "tailnet":
        return False
    if not _peer_ok(req.remote_addr) or req.headers.get("Tailscale-Funnel-Request"):
        return False
    if not host_ok(host_of(req.headers.get("Host"))):
        return False
    if (req.headers.get("Sec-Fetch-Site") or "").lower() == "cross-site":
        return False
    origin = req.headers.get("Origin")
    return not origin or origin_ok(origin, req)


def origin_ok(origin, req=None):
    """An Origin is fine if it is the same host as the one being addressed (any port), or localhost."""
    req = req or request
    h = host_of(origin)
    return bool(h) and (h == host_of(req.headers.get("Host")) or h in ("localhost", "127.0.0.1", "::1"))


def init(app):
    """Replace the wide-open CORS with same-host-only CORS."""
    @app.after_request
    def cors(resp):
        origin = request.headers.get("Origin")
        if origin and origin_ok(origin):
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
            resp.headers["Vary"] = "Origin"
        return resp

    @app.before_request
    def refuse_cross_site_changes():
        """A request that changes something (anything but GET/HEAD/OPTIONS) is refused when the browser says it came from another
        site, whether or not it carries the login: a page you merely visit must not be able to press Reboot with a saved password."""
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return None
        origin = request.headers.get("Origin")
        if (request.headers.get("Sec-Fetch-Site") or "").lower() == "cross-site" or (origin and not origin_ok(origin)):
            return {"status": "error", "output": "Refused: request came from another website."}, 403
        return None

    @app.get("/auth/status")
    def auth_status():
        return {"required": not trusted(), "mode": mode()}
