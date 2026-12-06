"""Router lines beside outages in the evidence PDF, the burst sentence's days, and provider names."""
from datetime import datetime, timedelta

import abuse_report
import evidence
import outage_summary


def test_router_lines_are_matched_to_the_outage_they_fall_beside(monkeypatch):
    start = datetime(2026, 12, 5, 18, 43).astimezone()
    outages = [{"start": start, "end": start + timedelta(seconds=52)},
               {"start": start - timedelta(hours=2), "end": start - timedelta(hours=2, seconds=-50)}]
    t = start.timestamp()
    events = [{"type": "wan", "t": t + 60, "text": "WAN was restored."}, {"type": "wan", "t": t + 70, "text": "WAN was restored."},
              {"type": "login", "t": t, "text": "login"}, {"type": "wan", "t": t + 3600, "text": "far away"}]
    monkeypatch.setattr(evidence.router_analysis, "key_events", lambda days, nid: events)
    assert evidence.add_router_lines(outages, 7, "net-a") == t + 60
    assert [o["router"] for o in outages] == [["WAN was restored."], []]


def test_a_router_log_problem_does_not_stop_the_report(monkeypatch):
    def broken(days, nid):
        raise OSError("unreadable")
    monkeypatch.setattr(evidence.router_analysis, "key_events", broken)
    outages = [{"start": datetime.now().astimezone(), "end": datetime.now().astimezone()}]
    evidence.add_router_lines(outages, 7, "net-a")
    assert outages[0]["router"] == []


def test_the_end_of_a_burst_names_its_day_only_when_it_differs():
    a = datetime(2026, 12, 4, 10, 54)
    same, later = datetime(2026, 12, 4, 13, 5), datetime(2026, 12, 5, 10, 53)
    assert outage_summary._when(same, a, same) == "1:05 PM"
    assert outage_summary._when(later, a, later) == "Sat 10:53 AM"
    week = datetime(2026, 12, 11, 10, 53)
    assert outage_summary._when(week, a, week) == "Fri 11 Dec 10:53 AM"


class _Reply:
    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


def test_an_address_range_gives_way_to_the_registrant_name(monkeypatch):
    data = {"name": "192.0.2.0 - 192.0.2.255", "entities": [
        {"roles": ["registrant"], "vcardArray": ["vcard", [["fn", {}, "text", "Example Hosting"]]]},
        {"roles": ["abuse"], "vcardArray": ["vcard", [["email", {}, "text", "abuse@example.test"]]]}]}
    monkeypatch.setattr(abuse_report.requests, "get", lambda *a, **k: _Reply(data))
    assert abuse_report._rdap_lookup("192.0.2.9") == ("abuse@example.test", "Example Hosting")
    assert abuse_report._is_range("192.0.2.0/24") and not abuse_report._is_range("UNMANAGED-LTD") and not abuse_report._is_range("CAFE")
    old = {"192.0.2.9": {"email": "x@example.test", "desc": "192.0.2.0 - 192.0.2.255", "t": 1000}}
    monkeypatch.setattr(abuse_report, "_write", lambda *a: None)
    assert abuse_report.lookup("192.0.2.9", cache=old, now=1001)[1] == "Example Hosting"
