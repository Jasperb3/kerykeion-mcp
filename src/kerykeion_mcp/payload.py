"""
Turn kerykeion's pydantic models into compact, chat-sized response data.

The models are built for programs: Julian days next to every timestamp, UTC
times to the microsecond, floats to sixteen digits. compact() keeps the
astrology and drops the rest, and gives every time in the caller's zone.
"""

import re
from datetime import datetime
from typing import Any, Optional

import pytz

# An ISO 8601 date-time that carries its zone ("Z" or an offset).
_ISO_ZONED = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")
# Keys that only a program wants: Julian days, Unix timestamps, glyphs.
_DROPPED_KEYS = re.compile(r"^(julian_day|jd|timestamp|emoji|point_type)$|_jd$|_timestamp$")


def local_time(value: str, tz: Optional[pytz.BaseTzInfo]) -> str:
    """An ISO date-time with a zone, in `tz` (or as given), to the second."""
    moment = datetime.fromisoformat(value)
    if tz is not None:
        moment = moment.astimezone(tz)
    return moment.isoformat(timespec="seconds")


def compact(value: Any, tz: Optional[pytz.BaseTzInfo] = None, digits: int = 4) -> Any:
    """
    `value` (a model, or what model_dump gives) without Julian days, Unix
    timestamps or glyphs, its zoned times in `tz` to the second and its
    floats rounded to `digits` decimals (4 is a third of an arcsecond).
    Times without a zone (e.g. firdaria's, in birth-local time) are kept.
    """
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json", exclude_none=True)
    if isinstance(value, dict):
        return {k: compact(v, tz, digits) for k, v in value.items() if not _DROPPED_KEYS.search(k)}
    if isinstance(value, (list, tuple)):
        return [compact(v, tz, digits) for v in value]
    if isinstance(value, float):
        return round(value, digits)
    if isinstance(value, str) and _ISO_ZONED.match(value):
        return local_time(value, tz)
    return value
