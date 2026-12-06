"""True outage lengths, measured from the once-a-second drop log."""
from datetime import datetime, timezone

import outage_diag

START = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc).timestamp()
ENTRY = {"start": "2026-11-20T12:00:00Z", "end": "2026-11-20T12:00:52Z", "network_id": "n"}


def drop(at, seconds, **extra):
    return {"t": START + at, "seconds": seconds, "target": "internet", "network_id": "n", "confirmed": True, **extra}


def test_drops_around_the_outage_are_added_up():
    found = outage_diag.offline(ENTRY, [drop(-30, 5), drop(2, 17), drop(40, 3)])
    assert found == {"offline_seconds": 25, "longest_drop_seconds": 17, "drops": 3}


def test_only_overlapping_confirmed_internet_drops_here_count():
    outside = [drop(-200, 20), drop(60, 9), drop(5, 9, confirmed=False), drop(5, 9, target="isp"), drop(5, 9, network_id="other")]
    assert outage_diag.offline(ENTRY, outside) is None                      # nothing recorded is not zero
    old = drop(5, 4)
    del old["confirmed"]                                                    # drops from before confirmation existed still count
    assert outage_diag.offline(ENTRY, outside + [old])["offline_seconds"] == 4


def test_a_drop_that_began_earlier_counts_in_full():
    assert outage_diag.offline(ENTRY, [drop(-90, 200)])["longest_drop_seconds"] == 200
    assert outage_diag.offline({"start": "bad"}, [drop(0, 5)]) is None
