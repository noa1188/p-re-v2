"""纯逻辑单测：python3 -m pytest checks/ 或 python3 checks/test_renew.py"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from renew import (is_action_button, parse_expiry, remaining_text,
                   safe_host, summarize)


def test_parse_expiry_iso():
    dt = parse_expiry({"expires_at": "2026-12-31T00:00:00Z"})
    assert dt == datetime(2026, 12, 31, tzinfo=timezone.utc)


def test_parse_expiry_epoch_ms():
    dt = parse_expiry({"expiry": 1798761600000})
    assert dt.year == 2027


def test_parse_expiry_missing():
    assert parse_expiry({"name": "x"}) is None
    assert "未知" in remaining_text(None)


def test_remaining_text():
    now = datetime(2026, 12, 29, tzinfo=timezone.utc)
    text = remaining_text(now + timedelta(days=1, hours=2, minutes=30), now)
    assert "1 天 2 小时 30 分钟" in text


def test_summarize_counts():
    servers = [{
        "name": "pella-node",
        "expires_at": "2027-01-05T00:00:00Z",
        "renew_links": [
            {"link": "https://srnky.com/a", "claimed": True},
            {"link": "https://srnky.com/b", "claimed": False},
        ],
    }]
    pending, lines = summarize(servers)
    assert len(pending) == 1 and pending[0][1].endswith("/b")
    assert "共 2 条，已领 1，待领 1" in lines[0]


def test_summarize_no_links():
    pending, lines = summarize([{"name": "s", "renew_links": []}])
    assert pending == [] and "待领 0" in lines[0]


def test_buttons():
    assert is_action_button("Continue")
    assert is_action_button("Get Link")
    assert is_action_button("Claim 16 Hours")
    assert not is_action_button("Continue with Google")
    assert not is_action_button("Download now")


def test_safe_host():
    assert safe_host("https://srnky.com/abc?x=1") == "srnky.com"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(name, "OK")
