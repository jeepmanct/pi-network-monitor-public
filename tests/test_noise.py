"""The tinySA noise recorder and the Line Noise page: a made-up tinySA answers over a pseudo-terminal the way the real one does."""
import base64
import os
import pty
import threading
import time

import pytest

import noise
import noise_page
import noisemon
import tinysa

NOW = 1_800_000_000 // 60 * 60


class FakeTinySA(threading.Thread):
    """Echoes each command, answers it, prompts. cut: end the next sweep early and without a prompt, as when its screen is touched."""

    def __init__(self, version="tinySA4_v1.4-test", zero=174):
        super().__init__(daemon=True)
        self.master, slave = pty.openpty()
        self.path, self.slave = os.ttyname(slave), slave
        self.version, self.zero, self.seen, self.cut, self.level = version, zero, [], False, -100.0
        self.start()

    def run(self):
        line = b""
        try:
            while True:
                for ch in os.read(self.master, 1024):
                    if ch != 13:
                        line += bytes([ch])
                        continue
                    text, line = line.decode(), b""
                    os.write(self.master, text.encode() + b"\r\n")
                    self.answer(text)
        except OSError:
            pass

    def answer(self, text):
        self.seen.append(text)
        out = b""
        if text == "version":
            out = f"{self.version}\r\nHW Version:V0.5.4\r\n".encode()
        elif text == "zero":
            out = f"usage: zero {{level}}\r\n{self.zero}dBm\r\n".encode()
        elif text.startswith("scanraw"):
            n = int(text.split()[3])
            raw = b"".join(b"x" + int((self.level + i / 100 + self.zero) * 32).to_bytes(2, "little") for i in range(n // 2 if self.cut else n))
            out = b"{" + raw + b"}"
            if self.cut:
                self.cut = False
                os.write(self.master, out)
                return
        for i in range(0, len(out), 700):
            os.write(self.master, out[i:i + 700])
        os.write(self.master, b"ch> ")


@pytest.fixture
def fake():
    f = FakeTinySA()
    yield f
    os.close(f.slave)


def test_a_sweep_is_read_in_dbm(fake):
    d = tinysa.TinySA(fake.path)
    assert d.version == "tinySA4_v1.4-test" and d.zero == 174
    got = d.scan(5e6, 85e6, 800, 100)
    assert len(got) == 800 and got[0] == -100 and abs(got[799] - (-100 + 7.99)) < 0.04
    assert "rbw 100" in fake.seen and "scanraw 5000000 85000000 800" in fake.seen
    d.set_up(10, False)
    assert fake.seen[-4:] == ["mode low input", "attenuate 10", "lna off", "spur auto"]
    d.release()
    d.close()


def test_a_level_that_looks_like_the_prompt_or_an_end_mark_does_not_confuse_it(fake):
    d = tinysa.TinySA(fake.path)
    fake.level = 0x7D7D / 32 - 174 - 0.5                      # bytes "}}" among the levels
    assert len(d.scan(5e6, 85e6, 800, 100)) == 800
    d.close()


def test_a_sweep_cut_short_on_the_screen_is_dropped_and_the_next_one_works(fake):
    d = tinysa.TinySA(fake.path)
    fake.cut = True
    assert d.scan(5e6, 85e6, 800, 100) is None
    assert len(d.scan(5e6, 85e6, 800, 100)) == 800
    d.close()


def test_another_gadget_with_the_same_usb_ids_is_refused():
    f = FakeTinySA(version="NanoVNA-H 1.2")
    with pytest.raises(tinysa.TinySAError, match="not a tinySA"):
        tinysa.TinySA(f.path)
    os.close(f.slave)


def test_only_ports_with_the_right_usb_ids_are_tried(tmp_path):
    for name, vendor in (("ttyACM0", "2341"), ("ttyACM1", "0483")):
        usb = tmp_path / "usb" / name
        (usb / "if0").mkdir(parents=True)
        (usb / "idVendor").write_text(vendor + "\n")
        (usb / "idProduct").write_text("5740\n")
        (tmp_path / name).mkdir()
        (tmp_path / name / "device").symlink_to(usb / "if0")
    assert tinysa.ports(str(tmp_path)) == ["/dev/ttyACM1"]


def test_the_recorder_stores_each_minute_and_keeps_places_apart(fake):
    d, clock = tinysa.TinySA(fake.path), [NOW]

    def tick():
        clock[0] += 5
        if clock[0] == NOW + 90:                              # moved half way through the second minute
            noise.add_setup("At the modem", 10, True, now=clock[0])
        return clock[0]
    noisemon.run(d, clock=tick, stop=lambda: clock[0] >= NOW + 180)
    d.close()
    low, wide = noise.load(NOW - 60, NOW + 600), noise.load(NOW - 60, NOW + 600, "wide")
    assert [r["s"] == "first" for r in low][:2] == [True, True] and low[-1]["s"] == noise.setups()[-1]["id"]
    assert low[0]["n"] > 5 and len(low[0]["typ"]) == 80 and low[0]["max"][0] == round(-100 + 0.09, 1) and len(wide) == 2 and len(wide[0]["max"]) == 143
    assert "attenuate 10" in fake.seen and "lna on" in fake.seen and len(noise.read("latest.json", {})["typ"]) == 800
    assert noise.read("status.json", {})["state"] == "recording"


def test_an_unplugged_tinysa_is_reported_not_waited_for():
    f = FakeTinySA()
    d = tinysa.TinySA(f.path)
    os.close(f.slave)
    os.close(f.master)
    with pytest.raises((tinysa.TinySAError, OSError)):
        noisemon.run(d)
    d.close()


def test_the_ranges_leave_no_gap_between_points():
    for r in noise.RANGES.values():
        assert (r["stop"] - r["start"]) * 1000 / r["points"] <= r["rbw"] and r["points"] % r["slices"] == 0


def row(t, level, setup="first", kind="low"):
    n = noise.RANGES[kind]["slices"]
    return {"t": t, "r": kind, "s": setup, "n": 1, "typ": [level] * n, "max": [level + 10] * n, "b": [level] * 4, "bm": [level + 10] * 4}


def test_readings_survive_a_line_cut_short_and_old_days_are_removed():
    noise.append(row(NOW, -90))
    with open(noise.folder() / f"{noise._day(NOW)}.jsonl", "a") as f:
        f.write('{"t":1800000060,"r":"low","s":"fir\n')
    noise.append(row(NOW + 120, -91))
    noise.append(row(NOW - 400 * 86400, -92))
    assert [r["typ"][0] for r in noise.load(NOW - 60, NOW + 600)] == [-90, -91]
    noise.prune(NOW)
    assert len(list(noise.folder().glob("*.jsonl"))) == 1


def test_a_mark_compares_before_and_after_without_reaching_past_the_next_mark():
    rows = [row(NOW + i * 60, -90 if i < 20 else -100 if i < 25 else -70) for i in range(40)]
    marks = [{"id": "a", "t": NOW + 20 * 60 - 30, "text": "off"}, {"id": "b", "t": NOW + 25 * 60, "text": "on"}, {"id": "c", "t": NOW + 39 * 60, "text": "late"}]
    c, b, a = noise_page.compare_marks(marks, rows)
    assert (a["before"][0], a["after"][0]) == (-90, -100) and a["minutes"] == [10, 5]
    assert (b["before"][0], b["after"][0]) == (-100, -70) and c["after"] is None and c["minutes"][1] == 0


def test_band_levels_add_power_not_decibels():
    levels = [-100.0] * 80
    levels[0] = -60.0                                          # one strong 1 MHz among the ten of the first band
    assert noise.band_levels("low", levels) == [-70.0, -100, -100, -100]


def test_drops_are_compared_with_the_noisiest_quarter_of_the_time():
    rows = [row(NOW + i * 60, -80 if i % 4 == 0 else -100) for i in range(400)]
    drops = [NOW + i * 60 + 5 for i in range(0, 400, 8)] + [NOW + 60]
    got = noise_page.against_drops(rows, drops)
    assert got["drops"] == 51 and got["bands"][0] == {"noisy": 30.0, "rest": 0.2, "from_dbm": -70}
    assert noise_page.against_drops(rows[:100], drops)["bands"] is None
    assert noise_page.against_drops(rows, drops, [{"id": "k", "start": NOW, "end": NOW + 400 * 60}])["hours"] == 0


def test_the_page_data_comes_from_one_place_only(client):
    now = int(time.time()) // 60 * 60
    old, new = noise.add_setup("Wind generator", now=now - 7200), noise.add_setup("Modem", now=now - 1800)
    for i in range(20):
        noise.append(row(now - 6000 + i * 60, -60, old["id"]))
        noise.append(row(now - 1500 + i * 60, -20, new["id"]))
    d = client.get("/insights/noise?days=1").json
    assert d["setup"]["place"] == "Modem" and {v for r in d["columns"]["typ"] for v in r} == {-20} and d["too_strong"] is True
    d = client.get(f"/insights/noise?days=1&setup={old['id']}").json
    assert d["setup"]["place"] == "Wind generator" and {v for r in d["columns"]["typ"] for v in r} == {-60} and len(d["setups"]) == 2
    assert client.get("/insights/noise?range=wide").json["columns"]["t"] == []


@pytest.fixture
def client():
    import monitor_api
    return monitor_api.app.test_client()


def test_changes_need_the_login_and_are_checked(client):
    from werkzeug.security import generate_password_hash

    import config
    for method, url in (("post", "/noise/setup"), ("post", "/noise/marks"), ("delete", "/noise/marks/x")):
        assert getattr(client, method)(url, json={"text": "x", "place": "y"}).status_code == 401
    with open(config.API_CREDENTIALS_FILE, "w") as f:
        f.write("admin:" + generate_password_hash("pw"))
    auth = {"Authorization": "Basic " + base64.b64encode(b"admin:pw").decode()}
    assert client.post("/noise/setup", json={"place": "x", "attenuation": 7}, headers=auth).status_code == 400
    assert client.post("/noise/marks", json=["x"], headers=auth).status_code == 400
    assert client.post("/noise/setup", json={"place": " By  the pad ", "attenuation": 10, "lna": True}, headers=auth).json["saved"]["place"] == "By the pad"
    mark = client.post("/noise/marks", json={"text": "Wind generator off"}, headers=auth).json["saved"]
    assert noise.marks() == [mark] and client.delete(f"/noise/marks/{mark['id']}", headers=auth).status_code == 200 and noise.marks() == []
    assert client.delete(f"/noise/marks/{mark['id']}", headers=auth).status_code == 404
