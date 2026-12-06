from datetime import datetime, timezone

import outage_diag


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_narrowed_drops_give_the_same_answer_as_the_whole_history():
    base = 1_700_000_000
    blips = [{"t": base + i * 37, "seconds": 1 + (i * 7) % 90, "target": "internet"} for i in range(400)]
    blips.reverse()                                                   # order in the file must not matter
    pick = outage_diag.near(blips)
    for n in range(0, 15000, 311):
        entry = {"start": iso(base + n), "end": iso(base + n + 120)}
        near = pick(entry)
        assert len(near) < len(blips)
        assert outage_diag.offline(entry, near) == outage_diag.offline(entry, blips)


def test_narrowing_copes_with_bad_entries_and_no_drops():
    assert outage_diag.near([])({"start": iso(0), "end": iso(1)}) == []
    assert outage_diag.near([])({"start": "bad"}) == []
