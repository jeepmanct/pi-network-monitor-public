"""Tests for src/bytes_fmt.py (pure helpers, no I/O)."""
import bytes_fmt as b


def test_scale_bytes():
    assert b.scale_bytes(512) == (512.0, 0)
    assert b.scale_bytes(1536) == (1.5, 1)
    assert b.scale_bytes(1024 ** 2) == (1.0, 2)


def test_scale_bytes_negative_and_cap():
    assert b.scale_bytes(-5) == (0.0, 0)
    value, index = b.scale_bytes(1024 ** 6)
    assert index == 4 and value == 1024.0 ** 2


def test_scale_bytes_custom_base():
    assert b.scale_bytes(1500, base=1000) == (1.5, 1)


def test_human_bytes():
    assert b.human_bytes(0) == "0 B"
    assert b.human_bytes(512) == "512 B"
    assert b.human_bytes(1536) == "1.5 KB"
    assert b.human_bytes(1024 ** 3) == "1.0 GB"
    assert b.human_bytes(-1) == "0 B"


def test_human_bytes_digits():
    assert b.human_bytes(1536, digits=0) == "2 KB"
    assert b.human_bytes(1536, digits=2) == "1.50 KB"
    assert b.human_bytes(1536, digits=-3) == "2 KB"


def test_human_rate():
    assert b.human_rate(800) == "800 bit/s"
    assert b.human_rate(12_500_000) == "12.5 Mbit/s"
    assert b.human_rate(2_000_000_000_000) == "2000.0 Gbit/s"
    assert b.human_rate(-4) == "0 bit/s"
    assert b.human_rate(1500, digits=0) == "2 kbit/s"


def test_parse_bytes():
    assert b.parse_bytes("1.5 KB") == 1536
    assert b.parse_bytes("512 B") == 512
    assert b.parse_bytes("2 GB") == 2 * 1024 ** 3


def test_parse_bytes_invalid():
    assert b.parse_bytes("") is None
    assert b.parse_bytes("12") is None
    assert b.parse_bytes("1.5 XB") is None
    assert b.parse_bytes("abc KB") is None
    assert b.parse_bytes("1 2 KB") is None
    assert b.parse_bytes(None) is None


def test_roundtrip():
    assert b.parse_bytes(b.human_bytes(1536)) == 1536
