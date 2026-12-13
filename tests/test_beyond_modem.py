"""Beyond the modem: did the modem answer while the internet was down?"""
from datetime import datetime, timezone

import beyond_modem
import outage_diag

FIRST = 1000.0


def fake_query(rows, first=FIRST):
    """Answers the two queries beyond_modem makes, with no network."""
    def query(sql):
        if "first(value)" in sql:
            return [{"time": first, "v": 1}] if first is not None else []
        return [{"time": t, "value": v} for t, v in rows]
    return query


def test_modem_answering_throughout_is_beyond():
    assert beyond_modem.classify(2000, 2060, [(1990, 1), (2030, 1), (2070, 1)], FIRST) == "beyond"


def test_one_failed_modem_reading_inside_the_window_is_modem_down():
    assert beyond_modem.classify(2000, 2060, [(2000, 1), (2030, 0)], FIRST) == "modem_down"


def test_no_reading_nearby_and_before_the_check_began():
    assert beyond_modem.classify(2000, 2005, [(1500, 1), (2500, 1)], FIRST) == "no_reading"     # outside the 30 s pad
    assert beyond_modem.classify(500, 520, [(510, 1)], FIRST) == "before"
    assert beyond_modem.classify(2000, 2005, [], None) == "no_reading"                          # never any modem reading


def test_a_reading_just_inside_the_pad_counts():
    assert beyond_modem.classify(2000, 2010, [(1975, 0)], FIRST) == "modem_down"
    assert beyond_modem.classify(2000, 2010, [(1960, 0)], FIRST) == "no_reading"


def test_analyze_and_headline():
    rows = [(t, 1) for t in range(1990, 5000, 60)] + [(4010, 0)]
    outages = [{"start": 2000, "end": 2100}]
    drops = [{"t": 3000, "seconds": 5}, {"t": 4005, "seconds": 8}, {"t": 2050, "seconds": 4},     # the last sits inside the outage
             {"t": 900, "seconds": 3}, {"t": 9000, "seconds": 3}]
    res = beyond_modem.analyze("n", outages, drops, fake_query(rows))
    assert [(e["kind"], e["modem"]) for e in res["events"]] == [
        ("drop", "before"), ("outage", "beyond"), ("drop", "beyond"), ("drop", "modem_down"), ("drop", "no_reading")]
    s = beyond_modem.summarize(res)
    assert (s["counted"], s["beyond"], s["modem_down"], s["no_reading"], s["before"]) == (4, 2, 1, 1, 1)
    assert s["headline"] == ("2 of 4 outages and drops (50%): the modem answered at the time while the internet did not (outages 1 of 1, short drops 1 of 3); "
                             "the modem itself was unreachable in 1; no modem reading fell inside 1.")


def test_table_events_keeps_every_modem_down_event():
    ev = [{"kind": "drop", "t": i, "seconds": 5, "modem": "beyond"} for i in range(100)]
    ev[3]["modem"] = "modem_down"
    rows = beyond_modem.table_events(ev)
    assert len(rows) == beyond_modem.TABLE_ROWS and ev[3] in rows and ev[99] in rows
    assert [e["t"] for e in rows] == sorted(e["t"] for e in rows)


def test_nothing_to_report_gives_no_section():
    assert beyond_modem.section("n", [], [], fake_query([])) is None
    only_old = beyond_modem.section("n", [{"start": 10, "end": 20}], [], fake_query([]))
    assert only_old["headline"] == "No outage or drop yet has a modem reading to compare against."


def test_section_never_raises():
    def broken(sql):
        raise OSError("db down")
    assert beyond_modem.section("n", [{"start": 2000, "end": 2010}], [], broken) is None


def test_a_logged_outage_records_the_modem_verdict(monkeypatch):
    start = datetime(2026, 12, 9, 15, 0, 0)
    end = datetime(2026, 12, 9, 15, 2, 0)
    t0 = start.replace(tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(beyond_modem, "first_reading", lambda nid, query=None: t0 - 3600)
    monkeypatch.setattr(beyond_modem, "readings", lambda nid, a, b, query=None: [(t0 + 10, 1), (t0 + 70, 1)])
    entry = outage_diag.finish(start, end, 120, network_id="n")
    assert entry["modem"] == "beyond"


def test_no_modem_data_leaves_the_outage_entry_unchanged():
    entry = outage_diag.finish(datetime(2026, 12, 9, 15, 0), datetime(2026, 12, 9, 15, 2), 120, network_id="n")
    assert "modem" not in entry


BEYOND = {"headline": "3 of 4 outages and drops (75%): the modem answered throughout while the internet did not; the modem itself was unreachable in 1.",
          "counted": 4, "beyond": 3, "modem_down": 1, "no_reading": 0, "before": 2, "first": 1000.0,
          "events": [{"kind": "drop", "t": 2000.0, "seconds": 6, "modem": "beyond"}, {"kind": "outage", "t": 3000.0, "seconds": 120, "modem": "modem_down"}]}


def test_evidence_pdf_has_the_beyond_the_modem_section(tmp_path, monkeypatch):
    import evidence
    d = evidence.gather(7)
    d["beyond"] = BEYOND
    seen = []
    monkeypatch.setattr(beyond_modem, "method_note", lambda ip=None: seen.append(1) or "note")
    assert open(evidence.build_pdf(tmp_path / "ev.pdf", d), "rb").read(5) == b"%PDF-" and seen


def test_case_pdf_has_the_beyond_the_modem_section(tmp_path, register_networks, net, monkeypatch):
    import time

    import case
    import incidents
    register_networks(net)
    inc = incidents.create("Test", time.time() - 7200, None)
    c = case.gather(inc["id"])
    c["beyond"] = BEYOND
    seen = []
    monkeypatch.setattr(beyond_modem, "method_note", lambda ip=None: seen.append(1) or "note")
    assert open(case.build_pdf(tmp_path / "case.pdf", c), "rb").read(5) == b"%PDF-" and seen
