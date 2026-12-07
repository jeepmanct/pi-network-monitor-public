"""Tests for src/duration_fmt.py (pure helpers, no I/O)."""
import duration_fmt as d


def test_split_basic():
    assert d.split_duration(3725) == (0, 1, 2, 5)
    assert d.split_duration(90061) == (1, 1, 1, 1)


def test_split_negative_and_fraction():
    assert d.split_duration(-5) == (0, 0, 0, 0)
    assert d.split_duration(59.9) == (0, 0, 0, 59)


def test_short_duration():
    assert d.short_duration(3725) == "1h 2m"
    assert d.short_duration(59) == "59s"
    assert d.short_duration(0) == "0s"
    assert d.short_duration(-1) == "0s"
    assert d.short_duration(3600) == "1h"


def test_short_duration_max_parts():
    assert d.short_duration(90061, max_parts=4) == "1d 1h 1m 1s"
    assert d.short_duration(90061, max_parts=1) == "1d"
    assert d.short_duration(90061, max_parts=0) == "1d"


def test_clock_duration():
    assert d.clock_duration(3725) == "1:02:05"
    assert d.clock_duration(125) == "2:05"
    assert d.clock_duration(0) == "0:00"
    assert d.clock_duration(86400) == "24:00:00"


def test_is_long():
    assert d.is_long(3600)
    assert not d.is_long(3599)
    assert not d.is_long(-10)
    assert d.is_long(10, threshold=10)


def test_parse_short():
    assert d.parse_short("1h 2m") == 3720
    assert d.parse_short("1d 1h 1m 1s") == 90061
    assert d.parse_short("") == 0
    assert d.parse_short("xh 5q 30s abc") == 30


def test_round_trip():
    for n in (0, 59, 60, 3720, 90061):
        assert d.parse_short(d.short_duration(n, max_parts=4)) == n
