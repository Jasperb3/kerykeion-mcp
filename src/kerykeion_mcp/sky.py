"""
Timing tools: when things happen in the sky, for anyone.

find_sky_events searches a date range for one kind of event (ingresses,
stations, lunations, eclipses, void-of-course Moons, planet-to-planet
aspects); get_daily_almanac describes one day at one place. Neither needs a
birth chart. Every time is given in the caller's zone (tz_str, default UTC).
"""

import logging
from datetime import date, datetime, timedelta
from typing import Literal, Optional

import pytz
from kerykeion import (
    EclipseFactory,
    EphemerisDataFactory,
    LunationFinderFactory,
    MoonPhaseDetailsFactory,
    MundaneAspectFactory,
    PlanetaryHoursFactory,
    RetrogradeStationFactory,
    SignIngressFactory,
    SunTimesFactory,
    TransitsTimeRangeFactory,
    VoidOfCourseMoonFactory,
)
from email.utils import parsedate_to_datetime

from .payload import compact
from .server import (
    ACTIVE_POINTS,
    ASPECT_SETTINGS,
    DERIVED_POINTS,
    SubjectFactory,
    build_applied_settings,
    handle_chart_errors,
    mcp,
    natal_subject,
    report_ephemeris_omissions,
    report_polar_fallback,
)
from .validation import (
    ChartInputError,
    validate_clock_time,
    validate_coordinates,
    validate_date,
    validate_date_range,
    validate_sidereal_mode,
    validate_timezone,
    validate_zodiac_type,
)

logger = logging.getLogger(__name__)

SkyEventKind = Literal[
    "ingresses", "sign_periods", "stations", "retrograde_periods",
    "lunations", "eclipses", "void_of_course", "mundane_aspects",
]

# The longest range (days, inclusive) each kind may search: each keeps a
# response to a few tens of KB (searches take well under a second).
MAX_SPAN_DAYS = {
    "ingresses": 1100,
    "sign_periods": 732,
    "stations": 3660,
    "retrograde_periods": 3660,
    "lunations": 1100,
    "eclipses": 7320,
    "void_of_course": 366,
    "mundane_aspects": 366,
}

# kerykeion names the moment of an event iso_utc (or datestamp for eclipses).
_TIME_KEYS = ("iso_utc", "datestamp")


def _with_time(event: dict) -> dict:
    """The event with its moment under one key, "time"."""
    for key in _TIME_KEYS:
        if key in event:
            event = {"time": event[key], **{k: v for k, v in event.items() if k != key}}
    return event


def _lunation(event: dict) -> dict:
    """A lunation without the two full point models: the signs and the Moon's degree."""
    return {
        "phase": event["phase"],
        "time": event["iso_utc"],
        "sun_sign": event["sun"]["sign"],
        "moon_sign": event["moon"]["sign"],
        "moon_degree": event["moon"]["position"],
    }


def _eclipses(start: date, end: date, lat, lng, zodiac_type, sidereal_mode) -> list[dict]:
    """Solar and lunar eclipses with their maximum in [start, end], in time order."""
    # The factory searches forward from a year for `count` of each type; at
    # most five of a type fall in a year, so this reaches past the range.
    count = (end.year - start.year + 1) * 5
    if lat is None:
        found = EclipseFactory.search_global(start.year, count, zodiac_type, sidereal_mode)
    else:
        found = EclipseFactory.search_from_location(lat, lng, start.year, count, zodiac_type, sidereal_mode)
    events = []
    for which, eclipses in (("solar", found.solar_eclipses), ("lunar", found.lunar_eclipses)):
        for eclipse in eclipses:
            event = {"eclipse": which, **_with_time(eclipse.model_dump(mode="json", exclude_none=True))}
            if start <= date.fromisoformat(event["time"][:10]) <= end:
                events.append(event)
    return sorted(events, key=lambda e: e["time"])


@mcp.tool()
@handle_chart_errors
def find_sky_events(
    kind: SkyEventKind,
    start_date: str,
    end_date: str,
    planets: Optional[list[str]] = None,
    phases: Optional[list[str]] = None,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    tz_str: str = "UTC",
    zodiac_type: str = "Tropical",
    sidereal_mode: Optional[str] = None,
) -> dict:
    """
    Find every event of one kind in the sky between two dates (inclusive),
    with exact times. No birth chart needed: use this to date ingresses,
    retrogrades, lunations, eclipses and void-of-course Moons, e.g. to verify
    a forecast or build a calendar.

    Args:
        kind: What to find:
            "ingresses" - a planet entering a sign (max range 1100 days)
            "sign_periods" - each planet's stay in each sign (732 days)
            "stations" - a planet stationing retrograde (SR) or direct (SD) (3660 days)
            "retrograde_periods" - each retrograde from station to station (3660 days)
            "lunations" - new, first quarter, full and last quarter Moons (1100 days)
            "eclipses" - solar and lunar eclipses; give lat and lng for those
                visible from a place, with magnitude and obscuration there (7320 days)
            "void_of_course" - each void-of-course Moon from last aspect to
                ingress (366 days)
            "mundane_aspects" - exact aspects between two planets in the sky
                (366 days)
        start_date: First day, YYYY-MM-DD
        end_date: Last day, YYYY-MM-DD (included)
        planets: Limit to these planets (ingresses, sign_periods, stations,
            retrograde_periods, mundane_aspects). Default: all the kind supports
            (stations: Mercury to Pluto and Chiron; ingresses: Sun to Pluto and Moon)
        phases: Limit lunations to some of "new", "first_quarter", "full", "last_quarter"
        lat, lng: Place for local eclipses (both or neither)
        tz_str: IANA timezone for every time in the response (default "UTC")
        zodiac_type: "Tropical" or "Sidereal" (sign boundaries move with it)
        sidereal_mode: Ayanamsha, required if zodiac_type is "Sidereal" (e.g. "LAHIRI")

    Returns:
        dict: status, applied_settings, count and events (each with "time")
    """
    if kind not in MAX_SPAN_DAYS:
        raise ChartInputError(
            f"Unknown kind '{kind}'.", hint=f"Valid kinds are: {', '.join(MAX_SPAN_DAYS)}")
    start, end = validate_date_range(start_date, end_date, MAX_SPAN_DAYS[kind], kind)
    validate_timezone(tz_str)
    zodiac_type = validate_zodiac_type(zodiac_type)
    sidereal_mode = validate_sidereal_mode(zodiac_type, sidereal_mode)
    if (lat is None) != (lng is None):
        raise ChartInputError("Give both lat and lng for local eclipses, or neither.",
                              hint="Without them the search is global.")
    if lat is not None:
        validate_coordinates(lat, lng)
    logger.info(f"Finding {kind} from {start} to {end}")

    # kerykeion's ranges end at the start of end_date; one more day includes it.
    span = (start.isoformat(), (end + timedelta(days=1)).isoformat())
    zodiac = dict(zodiac_type=zodiac_type, sidereal_mode=sidereal_mode)
    if kind == "ingresses":
        events = [_with_time(e) for e in compact(SignIngressFactory.from_iso_range(*span, planets, **zodiac))["ingresses"]]
    elif kind == "sign_periods":
        events = compact(SignIngressFactory.sign_periods_from_iso_range(*span, planets, **zodiac))["periods"]
    elif kind == "stations":
        events = [_with_time(e) for e in compact(RetrogradeStationFactory.from_iso_range(*span, planets, **zodiac))["stations"]]
    elif kind == "retrograde_periods":
        events = compact(RetrogradeStationFactory.retrograde_periods_from_iso_range(*span, planets, **zodiac))["periods"]
    elif kind == "lunations":
        found = LunationFinderFactory.from_iso_range(*span, phases, **zodiac)
        events = [_lunation(e) for e in found.model_dump(mode="json")["lunations"]]
    elif kind == "eclipses":
        events = _eclipses(start, end, lat, lng, zodiac_type, sidereal_mode)
    elif kind == "void_of_course":
        events = compact(VoidOfCourseMoonFactory.from_iso_range(*span, **zodiac))["windows"]
    else:
        events = [_with_time(e) for e in compact(MundaneAspectFactory.from_iso_range(*span, planets, **zodiac))["aspects"]]

    applied = {"kind": kind, "start_date": start.isoformat(), "end_date": end.isoformat(),
               "tz_str": tz_str, "zodiac_type": zodiac_type, "sidereal_mode": sidereal_mode}
    if planets:
        applied["planets"] = planets
    if phases:
        applied["phases"] = phases
    if lat is not None:
        applied["location"] = {"lat": lat, "lng": lng}
    return {
        "status": "success",
        "applied_settings": applied,
        "count": len(events),
        "events": compact(events, pytz.timezone(tz_str)),
    }


def _next_phase(detailed: dict, phase: str, tz) -> Optional[str]:
    """The next `phase` (new_moon, full_moon...) from MoonPhaseOverview's RFC 2822 datestamps."""
    upcoming = (detailed.get("upcoming_phases") or {}).get(phase) or {}
    stamp = (upcoming.get("next") or {}).get("datestamp")
    return parsedate_to_datetime(stamp).astimezone(tz).isoformat(timespec="seconds") if stamp else None


@mcp.tool()
@handle_chart_errors
def get_daily_almanac(
    date: str,
    lat: float,
    lng: float,
    tz_str: str,
    time: str = "12:00",
    zodiac_type: str = "Tropical",
    sidereal_mode: Optional[str] = None,
) -> dict:
    """
    The sky for one day at one place: sunrise, sunset and twilight, the 24
    planetary hours (and which one is running at `time`), the Moon's phase,
    sign, rise and set, and whether the Moon is void of course at `time`.
    Use it for electional questions ("is the Moon void at 3pm?", "when is
    the next Venus hour?") and day planning.

    Args:
        date: The day, YYYY-MM-DD
        lat: Latitude (positive=North)
        lng: Longitude (positive=East)
        tz_str: IANA timezone of the place; every time is given in it
        time: Local time of day for the "current" planetary hour, the Moon
            and the void-of-course check, HH:MM (default "12:00")
        zodiac_type: "Tropical" or "Sidereal" (the Moon's sign and void periods)
        sidereal_mode: Ayanamsha, required if zodiac_type is "Sidereal"

    Returns:
        dict: status, applied_settings, sun, planetary_hours, moon, void_of_course
    """
    day = validate_date(date, "date")
    hour, minute = validate_clock_time(time)
    validate_coordinates(lat, lng)
    validate_timezone(tz_str)
    zodiac_type = validate_zodiac_type(zodiac_type)
    sidereal_mode = validate_sidereal_mode(zodiac_type, sidereal_mode)
    tz = pytz.timezone(tz_str)
    place = dict(latitude=lat, longitude=lng, tz_str=tz_str)
    logger.info(f"Almanac for {day}")

    sun = compact(SunTimesFactory.from_date(day.year, day.month, day.day, **place), tz)
    hours = compact(PlanetaryHoursFactory.from_datetime(day.year, day.month, day.day, hour, minute, **place), tz)
    void = compact(VoidOfCourseMoonFactory.from_datetime(
        day.year, day.month, day.day, hour, minute,
        tz_str=tz_str, zodiac_type=zodiac_type, sidereal_mode=sidereal_mode), tz)
    moment = SubjectFactory.from_birth_data(
        name="Almanac", year=day.year, month=day.month, day=day.day, hour=hour, minute=minute,
        lat=lat, lng=lng, tz_str=tz_str, city="", nation="", online=False,
        zodiac_type=zodiac_type, sidereal_mode=sidereal_mode, active_points=ACTIVE_POINTS,
    )
    overview = MoonPhaseDetailsFactory.from_subject(moment).model_dump(mode="json", exclude_none=True)
    moon = overview["moon"]
    detailed = moon.get("detailed", {})

    for key in ("date", "timezone", "latitude", "longitude"):
        sun.pop(key, None)
        hours.pop(key, None)
    return {
        "status": "success",
        "applied_settings": {"date": day.isoformat(), "time": f"{hour:02d}:{minute:02d}",
                             "lat": lat, "lng": lng, "tz_str": tz_str,
                             "zodiac_type": zodiac_type, "sidereal_mode": sidereal_mode},
        "sun": sun,
        "planetary_hours": hours,
        "moon": compact({
            "phase_name": moon.get("phase_name"),
            "stage": moon.get("stage"),
            "illumination": moon.get("illumination"),
            "age_days": moon.get("age_days"),
            "sign": moment.moon.sign,
            "degree": moment.moon.position,
            "moonrise": moon.get("moonrise"),
            "moonset": moon.get("moonset"),
            "next_new_moon": _next_phase(detailed, "new_moon", tz),
            "next_full_moon": _next_phase(detailed, "full_moon", tz),
        }, tz),
        "void_of_course": void,
    }


# Transiting planets a timeline follows by default: the ones a forecast
# reads. The Sun, Mercury and Venus perfect several hundred aspects a year.
SLOW_TRANSITS = ["Mars", "Jupiter", "Saturn", "Uranus", "Neptune", "Pluto", "Chiron", "True_North_Lunar_Node"]
FAST_TRANSITS = ["Sun", "Mercury", "Venus"]
TIMELINE_MAX_DAYS = {"slow": 366, "fast": 92}


@mcp.tool()
@handle_chart_errors
def get_transit_timeline(
    name: str,
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    lat: float,
    lng: float,
    tz_str: str,
    start_date: str,
    end_date: str,
    transiting_planets: Optional[list[str]] = None,
    max_orb: float = 1.0,
    output_tz_str: str = "UTC",
    exclude_derived_points: bool = False,
    city: str = "",
    nation: str = "",
    house_system: str = "P",
    zodiac_type: str = "Tropical",
    sidereal_mode: Optional[str] = None,
) -> dict:
    """
    Every transit to a birth chart over a date range, with when it comes
    into orb, its exact moment (to the minute) and when it leaves orb. A
    retrograde planet that crosses a point three times gives three events.
    Use it for "when does Saturn square my Sun?" and to plan a year;
    generate_transit_chart shows the transits at a single moment.

    Args:
        name, year, month, day, hour, minute, lat, lng, tz_str: Birth data
        start_date: First day, YYYY-MM-DD
        end_date: Last day, YYYY-MM-DD (included); at most 366 days, or 92
            when the Sun, Mercury or Venus are among transiting_planets
        transiting_planets: Default Mars, Jupiter, Saturn, Uranus, Neptune,
            Pluto, Chiron and the North Node; add "Sun", "Mercury", "Venus"
            for a shorter range. The Moon is refused (a daily ephemeris
            can't time it; use generate_transit_chart for a moment)
        max_orb: Report contacts that come within this orb, 0-5 degrees
            (default 1); a contact that only grazes its wider orb is left out
        output_tz_str: IANA timezone for the times (default "UTC")
        exclude_derived_points: Drop transits to the Descendant, IC and South Node
        city, nation, house_system, zodiac_type, sidereal_mode: As for
            generate_natal_chart

    Returns:
        dict: status, applied_settings, count and events in time order
        (transiting, natal, aspect, applying_start, exact, separating_end, min_orb)
    """
    planets = list(transiting_planets or SLOW_TRANSITS)
    if "Moon" in planets:
        raise ChartInputError(
            "The Moon can't be in a transit timeline: it moves about 13 degrees a day, "
            "faster than the daily ephemeris the timeline samples.",
            hint="Use generate_transit_chart for the Moon at a moment, or find_sky_events.")
    unknown = [planet for planet in planets if planet not in SLOW_TRANSITS + FAST_TRANSITS]
    if unknown:
        raise ChartInputError(f"Unknown transiting planet(s): {', '.join(unknown)}.",
                              hint=f"Valid: {', '.join(FAST_TRANSITS + SLOW_TRANSITS)}")
    speed = "fast" if set(planets) & set(FAST_TRANSITS) else "slow"
    start, end = validate_date_range(start_date, end_date, TIMELINE_MAX_DAYS[speed],
                                     "transit timeline" + (" with the Sun, Mercury or Venus" if speed == "fast" else ""))
    if not 0 < max_orb <= 5:
        raise ChartInputError(f"max_orb {max_orb:g} is outside 0-5 degrees.")
    validate_timezone(output_tz_str)
    subject, house_system, zodiac_type, sidereal_mode = natal_subject(
        name, year, month, day, hour, minute, lat, lng, tz_str, city, nation,
        house_system, zodiac_type, sidereal_mode)
    logger.info(f"Transit timeline from {start} to {end}")

    # The ephemeris carries every point, not just the transiting planets:
    # kerykeion pairs only points active in both charts, so leaving Mercury
    # out of the transits would also drop every transit *to* natal Mercury.
    # The transiting side is filtered below instead.
    ephemeris = EphemerisDataFactory(
        datetime(start.year, start.month, start.day), datetime(end.year, end.month, end.day) + timedelta(days=1),
        step_type="days", step=1, lat=lat, lng=lng, tz_str="UTC", max_days=None,
        zodiac_type=zodiac_type, sidereal_mode=sidereal_mode, active_points=ACTIVE_POINTS,
    ).get_ephemeris_data_as_astrological_subjects()
    found = TransitsTimeRangeFactory(
        subject, ephemeris, active_points=ACTIVE_POINTS, active_aspects=ASPECT_SETTINGS["active_aspects"],
    ).get_transit_events(refine_exact_moments=True).events

    events = []
    for event in found:
        if event.p1_name not in planets or event.min_orb > max_orb:
            continue
        if exclude_derived_points and event.p2_name in DERIVED_POINTS:
            continue
        record = {"transiting": event.p1_name, "natal": event.p2_name, "aspect": event.aspect,
                  "applying_start": event.applying_start, "exact": event.exact_moment,
                  "separating_end": event.separating_end, "min_orb": event.min_orb}
        events.append({k: v for k, v in record.items() if v is not None})
    events = compact(events, pytz.timezone(output_tz_str))
    events.sort(key=lambda e: e["exact"])

    settings = build_applied_settings(house_system, zodiac_type, sidereal_mode)
    settings.update(start_date=start.isoformat(), end_date=end.isoformat(), transiting_planets=planets,
                    max_orb=max_orb, output_tz_str=output_tz_str)
    if exclude_derived_points:
        settings["exclude_derived_points"] = True
    result = {"status": "success", "subject_name": name, "applied_settings": settings,
              "count": len(events), "events": events}
    report_polar_fallback(result, house_system, {"natal": subject})
    report_ephemeris_omissions(result, {"natal": subject})
    return result
