"""Shared pure public timestamp validation before timezone normalization."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import re

# Explicit ASCII timestamp grammar: full date, time, optional fractional
# seconds and an explicit UTC or minute-precision numeric timezone offset.
ISO_DATE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|(?P<sign>[+-])(?P<hours>[0-9]{2}):(?P<minutes>[0-9]{2}))\Z"
)
# RSS public evidence supports the ordinary RFC822 time/zone suffix, with
# an optional terminal comment. Do not certify a recovered/ambiguous zone.
RSS_ZONE = re.compile(
    r"(?:^|[ \t])[0-9]{1,2}:[0-9]{2}(?::[0-9]{2})?[ \t]+"
    r"(?P<zone>[+-][0-9]{4}|[A-Za-z]{1,3})(?:[ \t]+\([^()\r\n]*\))?[ \t]*\Z"
)


def _offset_minutes(hours, minutes):
    hour, minute = int(hours), int(minutes)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("invalid public timezone offset")
    return hour * 60 + minute


def _utc(dt):
    if dt.utcoffset() is None:
        raise ValueError("public date lacks explicit timezone")
    return dt.astimezone(timezone.utc)


def parse_public_iso(value):
    match = ISO_DATE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("invalid public ISO date")
    if match["sign"] is not None:
        # datetime.fromisoformat may normalize overflowing offset components.
        _offset_minutes(match["hours"], match["minutes"])
    return _utc(datetime.fromisoformat(value.replace("Z", "+00:00")))


def parse_public_rss(value):
    match = RSS_ZONE.search(value) if isinstance(value, str) and len(value) <= 128 else None
    if match is None:
        raise ValueError("invalid public RSS timezone")
    zone = match["zone"]
    expected = None
    if zone[0] in "+-":
        expected = _offset_minutes(zone[1:3], zone[3:5]) * (1 if zone[0] == "+" else -1)
    dt = parsedate_to_datetime(value)
    if expected is not None and (dt.utcoffset() is None or dt.utcoffset().total_seconds() != expected * 60):
        raise ValueError("public RSS timezone normalization mismatch")
    return _utc(dt)
