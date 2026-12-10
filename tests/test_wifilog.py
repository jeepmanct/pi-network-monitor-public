"""Router Wi-Fi page: no real nmcli or systemctl is run."""
import subprocess

import pytest

import wifilog


class FakeNM:
    def __init__(self, up_ok=True, profiles=("router-log",), gateway="192.168.88.1"):
        self.up_ok, self.profiles, self.gateway = up_ok, {p: "HOME" for p in profiles}, gateway
        self.calls, self.stdin = [], []

    def __call__(self, args, stdin=None, timeout=0):
        self.calls.append(args)
        self.stdin.append(stdin or "")
        out, code, a = "", 0, " ".join(args)
        if a.endswith("DEVICE,TYPE device"):
            out = "eth0:ethernet\nwlan0:wifi\n"
        elif "device show wlan0" in a:
            out = f"GENERAL.CONNECTION:router-log\nIP4.ADDRESS[1]:192.168.88.20/24\nDHCP4.OPTION[1]:routers = {self.gateway}\n"
        elif "device show eth0" in a:
            out = "IP4.ADDRESS[1]:192.168.1.222/24\n"
        elif "connection show id" in a:
            name = args[-1]
            code, out = (0, f"802-11-wireless.ssid:{self.profiles[name]}\n") if name in self.profiles else (10, "")
        elif "connection add" in a:
            self.profiles[args[args.index("con-name") + 1]] = args[args.index("ssid") + 1]
        elif "connection delete" in a:
            self.profiles.pop(args[-1], None)
        elif "connection up id router-log-new" in a:
            code = 0 if self.up_ok else 4
        elif "connection.id" in args:
            self.profiles["router-log"] = self.profiles.pop("router-log-new")
        return subprocess.CompletedProcess(args, code, out, "")


@pytest.fixture
def nm(monkeypatch, tmp_path):
    fake = FakeNM()
    conf = tmp_path / "netmon.conf"
    conf.write_text("# ROUTERLOG_FROM=\nPING_TARGET=8.8.8.8\nROUTERLOG_FROM=192.168.88.1\n")
    monkeypatch.setattr(wifilog, "_run", fake)
    monkeypatch.setattr(wifilog.config, "CONF_FILE", conf)
    monkeypatch.setattr(wifilog, "LOCK_FILE", str(tmp_path / "wifi.lock"))
    monkeypatch.setattr(wifilog.config, "default_interface", lambda: "eth0")
    monkeypatch.delenv("NETMON_ROUTERLOG_FROM", raising=False)
    fake.conf = conf
    return fake


def changes(fake):
    return [c for c in fake.calls if {"add", "delete", "up", "down", "modify", "edit", "restart"} & set(c)]


def test_status_shows_the_current_setup(nm):
    s = wifilog.status()
    assert (s["ssid"], s["connected"], s["address"], s["router"]) == ("HOME", True, "192.168.88.20", "192.168.88.1")
    assert not changes(nm)


def test_saving_the_current_setup_again_touches_nothing(nm):
    wifilog.apply("HOME", "", "192.168.88.1")
    assert not changes(nm)


def test_new_network_keeps_password_off_the_command_line(nm):
    nm.gateway = "192.168.60.1"
    wifilog.apply("OTHER", "secret pass 1", "")
    assert not any("secret" in " ".join(c) for c in nm.calls)
    assert any("secret pass 1" in s for s in nm.stdin)
    assert nm.profiles == {"router-log": "OTHER"}
    assert nm.conf.read_text() == "# ROUTERLOG_FROM=\nPING_TARGET=8.8.8.8\nROUTERLOG_FROM=192.168.60.1\n"
    add = next(c for c in nm.calls if "add" in c)
    assert add[add.index("ipv4.never-default") + 1] == "yes"


@pytest.mark.parametrize("up_ok,gateway", [(False, "192.168.88.1"), (True, "192.168.1.1")])
def test_failed_join_restores_the_old_network(nm, up_ok, gateway):
    nm.up_ok, nm.gateway = up_ok, gateway
    before = nm.conf.read_text()
    with pytest.raises(wifilog.WifiError, match="Nothing was changed"):
        wifilog.apply("OTHER", "secretpass1", "")
    assert nm.profiles == {"router-log": "HOME"} and nm.conf.read_text() == before
    assert any(c[-3:] == ["up", "id", "router-log"] for c in nm.calls)


def test_refused_when_internet_is_on_wifi(nm, monkeypatch):
    monkeypatch.setattr(wifilog.config, "default_interface", lambda: "wlan0")
    with pytest.raises(wifilog.WifiError, match="internet is on Wi-Fi"):
        wifilog.apply("OTHER", "secretpass1")
    assert not changes(nm)


@pytest.mark.parametrize("ssid,password,router", [("", "secretpass1", ""), ("A", "short", ""), ("A", "line\nbreak123", ""),
                                                  ("A", "secretpass1", "8.8.8.8"), ("A", "secretpass1", "x"), (None, "", "")])
def test_bad_input_is_refused(nm, ssid, password, router):
    with pytest.raises(wifilog.WifiError):
        wifilog.apply(ssid, password, router)
    assert not changes(nm)


def test_network_list_unescapes_and_keeps_the_strongest(monkeypatch):
    monkeypatch.setattr(wifilog, "wifi_device", lambda: "wlan0")
    monkeypatch.setattr(wifilog, "_run", lambda args, **k: subprocess.CompletedProcess(args, 0, "A\\:B:40:WPA2\nA\\:B:90:WPA2\n:50:WPA2\n", ""))
    assert wifilog.networks() == [{"ssid": "A:B", "signal": 90, "security": "WPA2"}]
