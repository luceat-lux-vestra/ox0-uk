"""Shared pure public timestamp validation before timezone normalization."""
from datetime import datetime, timedelta, timezone
import re

# Explicit ASCII timestamp grammar: full date, time, optional fractional
# seconds and an explicit UTC or minute-precision numeric timezone offset.
ISO_DATE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|(?P<sign>[+-])(?P<hours>[0-9]{2}):(?P<minutes>[0-9]{2}))\Z"
)
# A bounded ordinary RFC822/RFC2822 subset, not the email parser's recovery
# grammar. Validate one complete date/time/zone rather than a suffix that
# might match a different token from the one actually consumed.
_MONTHS = {name: i for i, name in enumerate(
    ("jan","feb","mar","apr","may","jun","jul","aug","sep","oct","nov","dec"), 1)}
_WEEKDAYS = {name: i for i, name in enumerate(
    ("mon","tue","wed","thu","fri","sat","sun"))}
_NAMED_ZONES = {"ut":0,"utc":0,"gmt":0,"z":0,"est":-300,"edt":-240,
                "cst":-360,"cdt":-300,"mst":-420,"mdt":-360,"pst":-480,"pdt":-420}
RSS_DATE = re.compile(
    r"(?:(?P<weekday>[A-Za-z]{3})[ \t]*,[ \t]+)?"
    r"(?P<day>[0-9]{1,2})[ \t]+(?P<month>[A-Za-z]{3})[ \t]+"
    r"(?P<year>[0-9]{2}|[0-9]{4})[ \t]+"
    r"(?P<hour>[0-9]{1,2}):(?P<minute>[0-9]{2})(?::(?P<second>[0-9]{2}))?[ \t]+"
    r"(?P<zone>[+-][0-9]{4}|[A-Za-z]{1,3})(?:[ \t]+\([^()\r\n]*\))?[ \t]*\Z",
    flags=re.ASCII,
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
    match = RSS_DATE.fullmatch(value) if isinstance(value, str) and len(value) <= 128 else None
    if match is None:
        raise ValueError("invalid public RSS date")
    zone = match["zone"].lower()
    if zone[0] in "+-":
        if zone == "-0000":
            raise ValueError("public RSS date lacks known timezone")
        offset = _offset_minutes(zone[1:3], zone[3:5]) * (1 if zone[0] == "+" else -1)
    else:
        if zone not in _NAMED_ZONES:
            raise ValueError("unsupported public RSS timezone")
        offset = _NAMED_ZONES[zone]
    month = _MONTHS.get(match["month"].lower())
    if month is None:
        raise ValueError("invalid public RSS month")
    year = int(match["year"])
    if len(match["year"]) == 2:
        year += 2000 if year < 50 else 1900
    # Construct only the matched time and offset; datetime rejects invalid
    # calendar/time fields, with no ignored duplicate time or zone tokens.
    dt = datetime(year, month, int(match["day"]), int(match["hour"]),
                  int(match["minute"]), int(match["second"] or 0),
                  tzinfo=timezone(timedelta(minutes=offset)))
    weekday = match["weekday"]
    if weekday is not None and _WEEKDAYS.get(weekday.lower()) != dt.weekday():
        raise ValueError("public RSS weekday disagrees with date")
    return _utc(dt)
