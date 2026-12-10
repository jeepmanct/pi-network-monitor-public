#!/usr/bin/env python3
"""Router Wi-Fi: the setup where the Pi is cabled to the modem and joins the router's Wi-Fi only to receive its log.

Everything here goes through NetworkManager (nmcli) as the normal user. The rules that keep monitoring safe:
  * the Wi-Fi connection never carries the default route or DNS, so every check still goes out over the cable
  * nothing is changed if the Pi's internet is on Wi-Fi
  * a new network is tried as a second profile; the working one is removed only after the new one has connected,
    and is brought back if it does not
  * the Wi-Fi password is handed to nmcli on stdin (never on a command line) and is never read back
"""
import fcntl
import ipaddress
import json
import logging
import os
import re
import subprocess
import threading

import config
import router_log

PROFILE = "router-log"
NEW_PROFILE = "router-log-new"
SERVICE = "netmon-routerlog.service"
CONNECT_SECONDS = 45
_busy = threading.Lock()
LOCK_FILE = config.state_file("router_wifi.lock")     # the watcher is another process


class WifiError(Exception):
    """Something the person can act on; the message is shown on the page."""


def _run(args, stdin=None, timeout=CONNECT_SECONDS + 15):
    try:
        return subprocess.run(args, input=stdin, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(args, 1, "", str(e))


def _nmcli(*args, **kwargs):
    return _run(["nmcli", *args], **kwargs)


def _fields(line):
    """Split one line of `nmcli -t` output, where ':' and '\\' inside a value are escaped."""
    parts = [""]
    for escaped, char in re.findall(r"\\(.)|(.)", line):
        if char == ":":
            parts.append("")
        else:
            parts[-1] += escaped or char
    return parts


def wifi_device():
    for line in _nmcli("-t", "-f", "DEVICE,TYPE", "device").stdout.splitlines():
        f = _fields(line)
        if len(f) == 2 and f[1] == "wifi":
            return f[0]
    return None


def _device_info(device):
    info = {"connection": "", "address": "", "gateway": ""}
    for line in _nmcli("-t", "-f", "GENERAL.CONNECTION,IP4.ADDRESS,DHCP4.OPTION", "device", "show", device).stdout.splitlines():
        key, _, value = line.partition(":")
        value = value.replace("\\:", ":")
        if key == "GENERAL.CONNECTION":
            info["connection"] = value
        elif key.startswith("IP4.ADDRESS") and not info["address"]:
            info["address"] = value
        elif key.startswith("DHCP4.OPTION") and value.startswith("routers = "):
            info["gateway"] = value.split("=", 1)[1].split()[0]
    return info


def _profile_ssid(name=PROFILE):
    r = _nmcli("-t", "-f", "802-11-wireless.ssid", "connection", "show", "id", name)
    return r.stdout.strip().partition(":")[2].replace("\\:", ":") if r.returncode == 0 else ""


def networks(rescan=False):
    """Nearby networks, strongest first. A rescan can briefly disturb the Wi-Fi link, so it is only done on request."""
    device = wifi_device()
    if not device:
        return []
    out = _nmcli("-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list", "ifname", device,
                 "--rescan", "yes" if rescan else "no").stdout
    best = {}
    for line in out.splitlines():
        f = _fields(line)
        if len(f) == 3 and f[0] and f[1].isdigit() and int(f[1]) > best.get(f[0], {}).get("signal", -1):
            best[f[0]] = {"ssid": f[0], "signal": int(f[1]), "security": f[2]}
    return sorted(best.values(), key=lambda n: -n["signal"])


def _last_line():
    try:
        tail = router_log.Store().tail(1)
    except OSError:
        return None
    return tail[0].split("\t")[0] if tail else None


def status():
    device = wifi_device()
    info = _device_info(device) if device else {"connection": "", "address": "", "gateway": ""}
    conf = config._read_conf(config.CONF_FILE)          # read fresh: this page changes it while the API is running
    return {
        "device": device,
        "wired_interface": config.default_interface(),
        "internet_on_wifi": bool(device) and config.default_interface() == device,
        "ssid": _profile_ssid(),
        "connected": info["connection"] == PROFILE,
        "other_connection": info["connection"] if info["connection"] not in ("", PROFILE) else "",
        "address": info["address"].split("/")[0],
        "gateway": info["gateway"],
        "router": os.environ.get("NETMON_ROUTERLOG_FROM", conf.get("ROUTERLOG_FROM", "")),
        "port": router_log.PORT,
        "last_line": _last_line(),
    }


def _check(ssid, password, router):
    if not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32 or not ssid.isprintable():
        raise WifiError("Enter the network name (up to 32 characters).")
    if not isinstance(password, str) or not password.isprintable() or password != password.strip():
        raise WifiError("The password cannot start or end with a space or contain control characters.")
    if password and not (8 <= len(password) <= 63 or re.fullmatch(r"[0-9a-fA-F]{64}", password)):
        raise WifiError("A Wi-Fi password is 8 to 63 characters.")
    if router:
        try:
            ok = ipaddress.IPv4Address(router).is_private
        except ValueError:
            ok = False
        if not ok:
            raise WifiError("The router address must be a home network address such as 192.168.88.1, or blank.")


def _usable_device():
    device = wifi_device()
    if not device:
        raise WifiError("This Pi has no Wi-Fi adapter that NetworkManager can use.")
    if config.default_interface() == device:
        raise WifiError("The Pi's internet is on Wi-Fi. Plug the cable into the modem first, so monitoring is not cut off.")
    return device


def _set_router(address):
    """Write ROUTERLOG_FROM and restart the receiver, only if the value changes."""
    path = config.CONF_FILE
    try:
        text = path.read_text()
    except FileNotFoundError:
        text = ""
    if config._read_conf(path).get("ROUTERLOG_FROM", "") == address:
        return
    lines = [ln for ln in text.splitlines() if not ln.strip().startswith("ROUTERLOG_FROM=")]
    tmp = path.with_name(path.name + ".tmp")
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write("\n".join(lines + [f"ROUTERLOG_FROM={address}"]) + "\n")
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    r = _run(["systemctl", "--user", "restart", SERVICE], timeout=30)
    if r.returncode != 0:
        raise WifiError("Saved, but the router log receiver did not restart. Run: netmon restart")


def _create(device, ssid, password, security):
    r = _nmcli("connection", "add", "type", "wifi", "con-name", NEW_PROFILE, "ifname", device, "ssid", ssid,
               "connection.autoconnect", "no", "ipv4.never-default", "yes", "ipv4.ignore-auto-dns", "yes",
               "ipv6.method", "disabled", "wifi-sec.key-mgmt", "sae" if security == "WPA3" else "wpa-psk")
    if r.returncode != 0:
        raise WifiError("Could not create the Wi-Fi connection: " + r.stderr.strip()[:200])
    _nmcli("connection", "edit", "id", NEW_PROFILE, stdin=f"set 802-11-wireless-security.psk {password}\nsave persistent\nquit\n",
           timeout=30)


def _overlaps_wired(router, wired):
    out = _nmcli("-t", "-f", "IP4.ADDRESS", "device", "show", wired).stdout
    for line in out.splitlines():
        try:
            if ipaddress.ip_address(router) in ipaddress.ip_interface(line.partition(":")[2]).network:
                return True
        except ValueError:
            pass
    return False


def _join(device, ssid, password, router):
    security = next((n["security"] for n in networks() if n["ssid"] == ssid), "")
    had_old = bool(_profile_ssid())
    _nmcli("connection", "delete", "id", NEW_PROFILE)               # left over if an earlier attempt was cut off
    try:
        _create(device, ssid, password, security)
        r = _nmcli("--wait", str(CONNECT_SECONDS), "connection", "up", "id", NEW_PROFILE)
        if r.returncode != 0:
            raise WifiError(f"Could not join {ssid}. Check the password and that the Pi is in range.")
        router = router or _device_info(device)["gateway"]
        if not router:
            raise WifiError("Joined, but the network did not say where its router is. Enter the router address.")
        if _overlaps_wired(router, config.default_interface()):
            raise WifiError(f"{ssid} uses the same address range as the cable side, so the Pi cannot reach its router.")
    except WifiError as e:
        _nmcli("connection", "delete", "id", NEW_PROFILE)
        if had_old and _nmcli("--wait", str(CONNECT_SECONDS), "connection", "up", "id", PROFILE).returncode != 0:
            raise WifiError(f"{e} The previous network did not reconnect yet; press Reconnect.") from None
        raise WifiError(f"{e} Nothing was changed.") from None
    if had_old:
        _nmcli("connection", "delete", "id", PROFILE)
    r = _nmcli("connection", "modify", "id", NEW_PROFILE, "connection.id", PROFILE, "connection.autoconnect", "yes")
    if r.returncode != 0:
        raise WifiError("Connected, but the connection could not be saved: " + r.stderr.strip()[:200])
    return router


def busy():
    """True while a change is running, here or in another process."""
    with open(LOCK_FILE, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def enabled():
    """True when the router Wi-Fi is saved and meant to be connected (Turn off clears this)."""
    r = _nmcli("-t", "-f", "connection.autoconnect", "connection", "show", "id", PROFILE)
    return r.returncode == 0 and r.stdout.strip().endswith(":yes")


def _exclusive(work):
    running = WifiError("A Wi-Fi change is already running. Wait for it to finish.")
    if not _busy.acquire(blocking=False):
        raise running
    try:
        with open(LOCK_FILE, "a") as lock:                       # closing the file releases it
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise running from None
            work()
    finally:
        _busy.release()
    return status()


def apply(ssid, password="", router=""):
    """Join `ssid` and accept router log lines from its router. A blank password keeps the saved network."""
    password, router = password or "", (router or "").strip() if isinstance(router, str) else router
    _check(ssid, password, router)

    def work():
        device = _usable_device()
        if not password:
            if ssid != _profile_ssid():
                raise WifiError("Enter the password for this network.")
            address = router or _device_info(device)["gateway"]
            if not address:
                raise WifiError("Enter the router address (the Pi is not connected, so it cannot be looked up).")
        else:
            address = _join(device, ssid, password, router)
        _set_router(address)
        logging.info("Router Wi-Fi saved: log lines accepted from %s", address)

    return _exclusive(work)


def reconnect(only_if_enabled=False):
    def work():
        if only_if_enabled and not enabled():       # checked under the lock, so a Turn off is never undone
            return
        _usable_device()
        if not _profile_ssid():
            raise WifiError("No router Wi-Fi is saved yet.")
        _nmcli("connection", "modify", "id", PROFILE, "connection.autoconnect", "yes")
        if _nmcli("--wait", str(CONNECT_SECONDS), "connection", "up", "id", PROFILE).returncode != 0:
            raise WifiError("Could not reconnect. Check that the router is on and in range.")

    return _exclusive(work)


def turn_off():
    """Leave the router's Wi-Fi (the saved network is kept) and go back to accepting lines from the default gateway."""
    def work():
        if _profile_ssid():
            _nmcli("connection", "modify", "id", PROFILE, "connection.autoconnect", "no")
            _nmcli("connection", "down", "id", PROFILE)
        _set_router("")
        import routerlog_watch                       # imported here: it imports this module
        routerlog_watch.turned_off()

    return _exclusive(work)


def register(app, require_auth):
    from flask import jsonify, request

    def answer(work):
        try:
            return jsonify(work())
        except WifiError as e:
            return jsonify({"error": str(e)}), 400

    def body():
        # JSON only: a form on another website cannot send it, so it cannot change the Pi's Wi-Fi.
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise WifiError("Send the settings as JSON.")
        return data

    @app.get("/router-wifi")
    @require_auth
    def router_wifi_status():
        return jsonify(status())

    @app.get("/router-wifi/networks")
    @require_auth
    def router_wifi_networks():
        return jsonify({"networks": networks(rescan=request.args.get("rescan") == "1")})

    @app.post("/router-wifi")
    @require_auth
    def router_wifi_save():
        def work():
            d = body()
            return apply(d.get("ssid"), d.get("password", ""), d.get("router", ""))
        return answer(work)

    @app.post("/router-wifi/reconnect")
    @require_auth
    def router_wifi_reconnect():
        def work():
            body()
            return reconnect()
        return answer(work)

    @app.post("/router-wifi/off")
    @require_auth
    def router_wifi_off():
        def work():
            body()
            return turn_off()
        return answer(work)


if __name__ == "__main__":
    print(json.dumps(status(), indent=2))
