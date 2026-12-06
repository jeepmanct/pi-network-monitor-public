"""Device registry and announcements, incidents, case file logic, PDFs."""
import time
from datetime import datetime

import case
import device_scan
import devices
import events
import evidence
import incidents
import mailer
import notify

A, B, C = "aa:00:00:00:00:01", "aa:00:00:00:00:02", "aa:00:00:00:00:03"


def _scan(*macs):
    return {m: {"ip": f"10.0.0.{i + 2}"} for i, m in enumerate(macs)}


def test_first_scan_adopts_devices_then_new_ones_are_flagged():
    ev, s = devices.merge_scan("n1", _scan(A, B))
    assert ev == [] and s["devices_unknown"] == 0
    ev, s = devices.merge_scan("n1", _scan(A, B, C))
    assert [(e["type"], e["device"]["mac"]) for e in ev] == [("new_device", C)] and s["devices_unknown"] == 1


def test_offline_needs_two_misses_and_return_is_announced():
    devices.merge_scan("n1", _scan(A, B))
    assert devices.merge_scan("n1", _scan(A))[0] == []
    ev, _ = devices.merge_scan("n1", _scan(A))
    assert [e["type"] for e in ev] == ["device_offline"]
    ev, _ = devices.merge_scan("n1", _scan(A, B))
    assert [e["type"] for e in ev] == ["device_online"]


def test_device_settings_and_validation():
    devices.merge_scan("n1", _scan(A))
    d = devices.update_device("n1", A, name="Guest phone", watch={"enabled": True, "grace_min": 5})
    assert d["name"] == "Guest phone" and d["watch"]["grace_min"] == 5 and d["known"]
    for bad in ({"grace_min": 0}, {"severity": "loud"}):
        try:
            devices.update_device("n1", A, watch=bad)
            raise AssertionError("accepted bad watch")
        except ValueError:
            pass
    try:
        devices.normalize_mac("zz")
        raise AssertionError
    except ValueError:
        pass


def test_announce_survives_a_new_device(monkeypatch):
    """Regression: a parameter named `events` once shadowed the events module and crashed on the first new device."""
    sent = []
    monkeypatch.setattr(notify, "wants", lambda e: True)
    monkeypatch.setattr(notify, "send", lambda t, m, p=3, tags=None: sent.append(("push", t)))
    monkeypatch.setattr(mailer, "load_config", lambda: {"new_device_alerts_enabled": True, "smtp_host": "x", "from_address": "a", "to_address": "b"})
    monkeypatch.setattr(mailer, "send_email", lambda s, b, c=None: sent.append(("mail", s)))
    dev = {"mac": A, "ip": "10.0.0.9", "vendor": "Acme", "name": None, "hostname": "phone", "first_seen": 1000}
    device_scan.announce([{"type": "new_device", "device": dev}, {"type": "device_offline", "device": dev}])
    assert ("push", "New device on your network") in sent and any(k == "mail" for k, _ in sent)
    assert [e["kind"] for e in events.list_events(10000)] == ["new_device"]


def test_incident_lifecycle_and_followups():
    now = time.time()
    inc = incidents.create("Evening drops", now - 7200, now - 3600, network_id="net-a")
    assert incidents.create("auto", now - 900, now - 300, "net-a", source="auto-outage", key="k")["id"] == \
        incidents.create("auto", now - 900, now - 300, "net-a", source="auto-outage", key="k")["id"]
    for args in (("", now), ("x", None), ("x", now, now - 10)):
        try:
            incidents.create(*args)
            raise AssertionError("accepted bad incident")
        except ValueError:
            pass
    incidents.add_note(inc["id"], "Router rebooted")
    incidents.add_contact(inc["id"], "phone", "Dana", "TKT-1001", "Escalated", followup=now - 60)
    incidents.add_contact(inc["id"], "chat", "", "TKT-1001", "Notes added", followup=now + 86400)
    assert incidents.tickets(incidents.get(inc["id"])) == ["TKT-1001"]
    assert [(i["id"], idx) for i, idx in incidents.due_followups()] == [(inc["id"], 0)]
    incidents.mark_reminded(inc["id"], 0)
    assert incidents.due_followups() == []
    incidents.update(inc["id"], status="resolved")
    assert incidents.due_followups(now + 10 ** 7) == []                 # resolved incidents stop reminding
    assert [i["status"] for i in incidents.list_all("net-a")] == ["open", "resolved"] and incidents.list_all("net-b") == []
    incidents.delete(inc["id"])
    assert incidents.get(inc["id"]) is None


def test_case_findings_flag_equipment_problems_and_good_news():
    c = {"during": {"availability": 99.2, "latency_avg": 120, "latency_max": 400, "loss_avg": 3.0, "loss_max": 20},
         "normal": {"availability": 100.0, "latency_avg": 30}, "outages": [{"seconds": 300, "cause": "provider"}], "drops": [],
         "segments": {"gateway": {"avg": 0.0}, "isp": {"avg": 2.0}, "internet": {"avg": 2.5}},
         "speed": {"tests": 0, "plan_down": 0},
         "equipment": [{"check": "Ethernet", "ok": True, "detail": "steady"}, {"check": "Pi power", "ok": False, "detail": "undervoltage"}]}
    f = case.findings(c)
    assert any("4.0x the usual" in x for x in f) and any("Check your own equipment first: Pi power" in x for x in f)
    c["equipment"] = [{"check": "Ethernet", "ok": True, "detail": "steady"}]
    assert any(x.startswith("Your own equipment checked out") for x in case.findings(c))


def _evidence_data():
    d = evidence.gather(7)         # works against the fake InfluxDB: no data, but every field present
    now = datetime.now().astimezone()
    from datetime import timedelta
    d["outages"] = [{"start": now - timedelta(hours=50, seconds=420), "end": now - timedelta(hours=50), "seconds": 420, "cause": "provider", "summary": ""}]
    return d


def test_evidence_pdf_builds(tmp_path):
    out = evidence.build_pdf(tmp_path / "ev.pdf", _evidence_data())
    head = open(out, "rb").read(5)
    assert head == b"%PDF-" and (tmp_path / "ev.pdf").stat().st_size > 2000


def test_case_pdf_builds(tmp_path, register_networks, net):
    register_networks(net)
    now = time.time()
    inc = incidents.create("Test", now - 7200, None)
    incidents.add_contact(inc["id"], "phone", "Dana", "TKT-1", "Escalated", followup=now + 100)
    out = case.build_pdf(tmp_path / "case.pdf", case.gather(inc["id"]))
    assert open(out, "rb").read(5) == b"%PDF-"
