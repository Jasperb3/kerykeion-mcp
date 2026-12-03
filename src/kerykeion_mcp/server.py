"""
Kerykeion MCP Server

A Model Context Protocol server providing astrological chart generation 
capabilities using the Kerykeion library. Works with Claude Desktop and
ChatGPT Desktop via standard MCP transport.
"""

import time

# Start-up timings in the log are measured from here, before the heavy imports.
_STARTED = time.perf_counter()

import functools
import logging
import re
import sys
from datetime import datetime
from typing import Optional, Literal

import pytz
import swisseph as swe

# `python -m kerykeion_mcp.server` (how Claude Desktop launches it) runs this
# file as __main__. The tool modules imported at the end register on this
# module's `mcp`; without the alias their `from .server import mcp` would load
# a second copy of this file and register on a server that never runs.
if __name__ == "__main__":
    sys.modules.setdefault("kerykeion_mcp.server", sys.modules[__name__])

from mcp.server.fastmcp import FastMCP
from kerykeion import (
    AstrologicalSubjectFactory,
    ChartDataFactory,
    ChartDrawer,
    CompositeSubjectFactory,
    PlanetaryReturnFactory,
    AspectsFactory,
    KerykeionException,
    to_context,
)
from kerykeion.relationship_score.v2 import RelationshipScoreFactoryV2
from kerykeion.settings.config_constants import V5_DEFAULT_ACTIVE_POINTS

from . import engine
from .chart_utils import (
    generate_and_save_images,
    HAS_CAIROSVG,
)
from .patterns import (
    PATTERN_PLANETS,
    detect_patterns,
    element_balance,
    mode_balance,
)
from .validation import (
    ChartInputError,
    validate_theme,
    validate_language,
    validate_house_system,
    validate_sidereal_mode,
    validate_chart_style,
    validate_zodiac_type,
    validate_coordinates,
    validate_datetime_fields,
    validate_timezone,
    validate_relationship_score_version,
    VALID_HOUSE_SYSTEMS,
)

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Refuse to run on anything but the Swiss Ephemeris with its data files: one
# readable line on stderr (what an MCP client's log shows), not a traceback.
try:
    engine.check()
except RuntimeError as e:
    logger.error(f"Cannot start: {e}")
    raise SystemExit(1)
_IMPORTED = time.perf_counter()

# kerykeion 6 narrowed its defaults to 14 points (no Lilith, South Node,
# Descendant or IC), five aspects at 5-6 degree orbs (no quintile) and +1.5
# degrees for the Sun and Moon. These are meaning-bearing, so every subject and
# aspect calculation passes the 5.x set this server has always computed.
ACTIVE_POINTS = list(V5_DEFAULT_ACTIVE_POINTS)
ASPECT_SETTINGS = dict(
    active_points=ACTIVE_POINTS,
    active_aspects=[
        {"name": "conjunction", "orb": 10},
        {"name": "opposition", "orb": 10},
        {"name": "trine", "orb": 8},
        {"name": "sextile", "orb": 6},
        {"name": "square", "orb": 5},
        {"name": "quintile", "orb": 1},
    ],
    point_orb_adjustments={},
)


ANGLES = ("ascendant", "descendant", "medium_coeli", "imum_coeli")


def fix_axis_motion(subject):
    """
    Give the angles no motion flag.

    The angles turn with the sky (about 360 degrees a day) rather than move as
    planets do, so "direct" or "retrograde" on them reads as planetary motion
    that isn't there -- and inside the polar circles, where the Ascendant runs
    backwards for part of the day, kerykeion's speed would make it read as
    retrograde. The flag is cleared (no motion attribute in the text, no
    retrograde glyph on the wheel); the speed stays in the model because
    kerykeion times applying/separating aspects to an angle from it, and
    context_text drops it from the text.
    """
    for name in ANGLES:
        angle = getattr(subject, name, None)
        if angle is not None:
            angle.retrograde = None
    return subject


class SubjectFactory(AstrologicalSubjectFactory):
    """AstrologicalSubjectFactory whose subjects' angles carry no motion flag."""

    @classmethod
    def from_birth_data(cls, *args, **kwargs):
        return fix_axis_motion(super().from_birth_data(*args, **kwargs))

    @classmethod
    def from_current_time(cls, *args, **kwargs):
        return fix_axis_motion(super().from_current_time(*args, **kwargs))

    @classmethod
    def from_iso_utc_time(cls, *args, **kwargs):
        return fix_axis_motion(super().from_iso_utc_time(*args, **kwargs))

_WALL_TIME = re.compile(r"wall time (\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}):\d{2} .* in ([\w/+\-]+)")


def clock_change_error(message: str) -> Optional[dict]:
    """
    A structured error for a local time that happened twice (the clocks went
    back) or never (they went forward), or None if `message` isn't one.

    kerykeion's message tells the caller to "specify is_dst", which no tool
    accepts. What a caller can do is cast the reading it means in UTC, so the
    hint gives the UTC time of each reading.
    """
    twice = "Ambiguous time error" in message
    never = "Non-existent time error" in message
    match = _WALL_TIME.search(message)
    if not (twice or never) or not match:
        return None
    day, clock, zone = match.groups()
    tz = pytz.timezone(zone)
    naive = datetime.strptime(f"{day} {clock}", "%Y-%m-%d %H:%M")

    def reading(is_dst: bool) -> str:
        local = tz.localize(naive, is_dst=is_dst)
        offset = local.utcoffset().total_seconds() / 3600
        utc = local.astimezone(pytz.utc)
        return f"{clock} {local.tzname()} (UTC{offset:+g}) is {utc:%Y-%m-%d %H:%M} UTC"

    if twice:
        return {
            "status": "error",
            "type": "AmbiguousTimeError",
            "error": f"{clock} on {day} occurred twice in {zone}: the clocks went back across it.",
            "hint": (
                "Ask which reading is meant, then pass that one in UTC with "
                f'tz_str="UTC" and the same coordinates: {reading(True)}; {reading(False)}.'
            ),
        }
    return {
        "status": "error",
        "type": "NonexistentTimeError",
        "error": f"{clock} on {day} never occurred in {zone}: the clocks went forward across it.",
        "hint": (
            "Check the time. If it was read from a clock that had not yet been "
            f'put forward, pass it in UTC with tz_str="UTC" and the same coordinates: {reading(False)}.'
        ),
    }


def handle_chart_errors(func):
    """
    Catch input/library errors and return a structured error response instead
    of letting a raw traceback reach the MCP client. Unknown exceptions are
    still logged with a full traceback server-side.
    """

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except ChartInputError as e:
            response = {"status": "error", "error": e.message, "hint": e.hint}
            if e.error_type:
                response["type"] = e.error_type
            return response
        except pytz.exceptions.UnknownTimeZoneError as e:
            return {"status": "error", "error": f"Unknown timezone: {e}", "hint": ""}
        except KerykeionException as e:
            return clock_change_error(str(e)) or {"status": "error", "error": str(e), "hint": ""}
        except swe.Error as e:
            # The Swiss Ephemeris backend's own errors (e.g. a date beyond the
            # data files) are about this chart's input.
            return {
                "status": "error",
                "error": f"The Swiss Ephemeris could not calculate this chart: {e}",
                "hint": (
                    "Check the date and coordinates. Dates far outside 1800-2400 "
                    "may lie beyond the bundled ephemeris files; if the message "
                    "mentions houses, try house_system=\"W\"."
                ),
            }
        except ValueError as e:
            return {"status": "error", "error": str(e), "hint": ""}
        except Exception as e:
            logger.exception(f"Internal error in {func.__name__}")
            return {
                "status": "error",
                "error": f"Internal error generating chart: {type(e).__name__}",
                "hint": "Check server logs.",
            }

    return wrapper


# Points that sit exactly opposite another (their aspects mirror that point's)
# and the angles, whose aspects to each other are fixed by the house frame.
DERIVED_POINTS = frozenset({"Descendant", "Imum_Coeli", "True_South_Lunar_Node", "Mean_South_Lunar_Node"})
AXIS_POINTS = frozenset({"Ascendant", "Descendant", "Medium_Coeli", "Imum_Coeli"})


def drop_derived_aspects(aspects):
    """
    The aspects without the ones that repeat others (exclude_derived_points).

    An aspect to the Descendant, IC or South Node is the mirror of one to the
    Ascendant, MC or North Node (a trine to one end is a sextile to the other),
    and an aspect between two angles follows from the house frame. kerykeion
    already skips a chart's own opposite pairs (Asc-Desc, MC-IC, the nodes);
    across two charts it keeps them all. The one loss: a quintile to a derived
    point mirrors a 108-degree aspect this server doesn't compute.
    """
    return [
        a for a in aspects
        if not ({a.p1_name, a.p2_name} & DERIVED_POINTS or {a.p1_name, a.p2_name} <= AXIS_POINTS)
    ]


def build_applied_settings(
    house_system: str,
    zodiac_type: str = "Tropical",
    sidereal_mode: Optional[str] = None,
    theme: Optional[str] = None,
    language: Optional[str] = None,
    chart_style: Optional[str] = None,
) -> dict:
    """Build the applied_settings block echoing exactly what was computed."""
    settings = {
        "house_system": f"{house_system} ({VALID_HOUSE_SYSTEMS[house_system]})",
        "zodiac_type": zodiac_type,
        "sidereal_mode": sidereal_mode,
    }
    if theme is not None:
        settings["theme"] = theme
    if language is not None:
        settings["language"] = language
    if chart_style is not None:
        settings["chart_style"] = chart_style
    return settings



def composite_subject(person1, person2):
    """
    The midpoint composite of two subjects, its houses hung from the Ascendant.

    Every composite cusp is a midpoint of the two cusps of its number; which of
    the two midpoints (near or far) is decided by the angle held. kerykeion's
    default ("auto") holds whichever angle pair sits closer, so for some pairs
    it holds the Midheaven and the ring -- Ascendant included -- comes out half
    a circle from the immanuel server's, which always holds the Ascendant
    (cusp n = Asc midpoint + mean of each chart's (cusp n - Asc) mod 360).
    Holding the Ascendant here makes the two engines agree.
    """
    return CompositeSubjectFactory(
        person1, person2, house_anchor="ascendant"
    ).get_midpoint_composite_subject_model()

PORPHYRY = "O"


def fell_back(subject, requested: str) -> bool:
    """True if kerykeion cast this subject's houses with another system (the polar fallback)."""
    return subject.effective_houses_system_identifier != requested


POLAR_WARNING = (
    "A chart in this response lies inside a polar circle, where {name} houses "
    "are undefined, so the Swiss Ephemeris used Porphyry cusps instead. The "
    "Ascendant and MC are unaffected. Pass house_system=\"W\" (or another "
    "non-polar system) to avoid the fallback."
)


def _house_system_label(house_system: str, fallback: bool) -> str:
    if fallback:
        return (f"{PORPHYRY} ({VALID_HOUSE_SYSTEMS[PORPHYRY]}, polar fallback from "
                f"{house_system} {VALID_HOUSE_SYSTEMS[house_system]})")
    return f"{house_system} ({VALID_HOUSE_SYSTEMS[house_system]})"


def report_polar_fallback(
    result: dict,
    house_system: str,
    subjects: dict,
    matched: Optional[tuple[str, str]] = None,
) -> None:
    """
    Report a Placidus/Koch -> Porphyry polar fallback on `result`, in place.

    `subjects` maps a label to each subject whose houses the response uses.
    `matched` is (label, source_label) when a non-polar subject was also cast
    with Porphyry so a composite could midpoint like with like. A response
    with no fallback is left untouched, so ordinary responses are unchanged.
    """
    fallen = {label for label, subject in subjects.items() if fell_back(subject, house_system)}
    if not fallen:
        return
    settings = result["applied_settings"]
    settings["house_system"] = _house_system_label(house_system, True)
    warnings = [POLAR_WARNING.format(name=VALID_HOUSE_SYSTEMS[house_system])]
    if len(subjects) > 1:
        by_subject = {label: _house_system_label(house_system, label in fallen) for label in subjects}
        if matched:
            by_subject[matched[0]] = f"{PORPHYRY} ({VALID_HOUSE_SYSTEMS[PORPHYRY]}, to match {matched[1]})"
        settings["house_system_by_subject"] = by_subject
        if len(set(by_subject.values())) > 1 and not matched:
            # Synastry and transits keep each chart's own houses (each overlay
            # reads the houses of the chart it lands in), so the two systems
            # really differ. A composite has one set of houses and is
            # `matched` instead.
            settings["house_system"] = "mixed: " + "; ".join(
                f"{label} {system}" for label, system in by_subject.items())
            for label in fallen:
                kept = "; ".join(f"{other}'s are {system}" for other, system in by_subject.items()
                                 if other not in fallen)
                warnings.append(
                    f"{label}'s houses are {by_subject[label]}, while {kept}. Each chart keeps "
                    "its own houses, so a house overlay uses the houses of the chart it lands in."
                )
    if matched:
        warnings.append(
            f"A composite needs one house system for both people, so {matched[0]} "
            f"was also cast with Porphyry to match {matched[1]}."
        )
    result["warnings"] = warnings
    if "text" in result:
        prefix = "".join(f"Warning: {warning}\n\n" for warning in warnings)
        result["text"] = prefix + result["text"]


def report_ephemeris_omissions(result: dict, subjects: dict) -> None:
    """
    Report points kerykeion left out of a chart on `result`, in place.

    Outside the Swiss Ephemeris files' range (the asteroid file covers
    1800-2400) kerykeion omits an optional point such as Chiron and records
    it in the subject's ephemeris_warnings; the chart is otherwise complete.
    Each omission becomes a warning (naming its subject when there are two)
    and a "Warning:" line before the text. Nothing changes when none occurred.
    """
    warnings = []
    for label, subject in subjects.items():
        for omitted in getattr(subject, "ephemeris_warnings", None) or []:
            whose = f"{label}'s chart" if len(subjects) > 1 else "The chart"
            warnings.append(
                f"{whose} omits {omitted.point_name}: the Swiss Ephemeris could not calculate it "
                "for this date (it lies outside the ephemeris files' range). Every other point "
                "is calculated as usual."
            )
    if not warnings:
        return
    result.setdefault("warnings", []).extend(warnings)
    if "text" in result:
        result["text"] = "".join(f"Warning: {warning}\n\n" for warning in warnings) + result["text"]

def resolve_location(city: str, nation: str, lat: float, lng: float) -> tuple[str, str]:
    """
    Resolve the city/nation label passed to kerykeion.

    kerykeion defaults blank city/nation to "Greenwich, GB" -- truthful only
    for charts actually cast there -- and prints them as "{city}, {nation}"
    in both the wheel and the text. Fill whatever the caller left blank with
    coordinates instead:
    "Rome, IT" / "Rome, 41.90N 12.50E" / "41.90N, 12.50E, IT" / "41.90N, 12.50E".
    """
    lat_label = f"{abs(lat):.2f}{'N' if lat >= 0 else 'S'}"
    lng_label = f"{abs(lng):.2f}{'E' if lng >= 0 else 'W'}"
    if city:
        return city, nation or f"{lat_label} {lng_label}"
    if nation:
        return f"{lat_label}, {lng_label}", nation
    return lat_label, lng_label



def natal_subject(
    name: str,
    year: int, month: int, day: int, hour: int, minute: int,
    lat: float, lng: float, tz_str: str,
    city: str = "", nation: str = "",
    house_system: str = "P",
    zodiac_type: str = "Tropical",
    sidereal_mode: Optional[str] = None,
):
    """
    Validate birth data and cast the subject as every natal-based tool does
    (the 5.x points, angles without motion, offline).

    Returns (subject, house_system, zodiac_type, sidereal_mode), the last
    three as validated, for build_applied_settings and report_polar_fallback.
    """
    validate_coordinates(lat, lng)
    validate_datetime_fields(year, month, day, hour, minute)
    validate_timezone(tz_str)
    house_system = validate_house_system(house_system)
    zodiac_type = validate_zodiac_type(zodiac_type)
    sidereal_mode = validate_sidereal_mode(zodiac_type, sidereal_mode)
    city, nation = resolve_location(city, nation, lat, lng)
    subject = SubjectFactory.from_birth_data(
        name=name,
        year=year, month=month, day=day,
        hour=hour, minute=minute,
        lat=lat, lng=lng, tz_str=tz_str,
        city=city, nation=nation,
        houses_system_identifier=house_system,
        zodiac_type=zodiac_type,
        sidereal_mode=sidereal_mode,
        online=False,
        active_points=ACTIVE_POINTS,
    )
    return subject, house_system, zodiac_type, sidereal_mode

_LAT = r"\d+\.\d{2}[NS]"
_LNG = r"\d+\.\d{2}[EW]"
# The coordinate fill-ins resolve_location makes: city "LAT, LNG" or "LAT",
# nation "LAT LNG" or "LNG".
_FILLED_CITY = re.compile(rf'(<(?:birth|transit)_data [^>]*?)city="(?:{_LAT}, {_LNG}|{_LAT})"')
_FILLED_NATION = re.compile(rf'(<(?:birth|transit)_data [^>]*?)nation="(?:{_LAT} {_LNG}|{_LNG})"')


# The four angles' <point> elements: their motion and speed are dropped.
_ANGLE_POINT = re.compile(r'<point name="(?:Ascendant|Descendant|Medium_Coeli|Imum_Coeli)" [^>]*>')
_MOTION_ATTRS = re.compile(r' (?:motion|speed)="[^"]*"')


def context_text(chart, chart_type: Optional[str] = None, data_tag: Optional[str] = None) -> str:
    """
    kerykeion's to_context text for `chart`, with the structured place fields
    left as the caller gave them.

    resolve_location fills a blank city/nation with coordinates so the wheel
    label never reads "Greenwich, GB"; in the text those fill-ins would sit in
    the city and nation fields ("78.22N", "15.63E"). They are emptied there --
    the element's lat/lng attributes already carry the coordinates.

    The angles' motion and speed are dropped from every chart (returns
    included, whose subjects kerykeion builds itself): see fix_axis_motion.

    `chart_type` names a single-wheel chart that kerykeion can only build as
    natal chart data (returns, events): it replaces the type of the
    <chart_analysis> element, and nothing else. `data_tag` renames the
    <birth_data> element of a chart that has no birth (current positions).
    """
    text = to_context(chart)
    text = _FILLED_CITY.sub(r'\1city=""', text)
    text = _FILLED_NATION.sub(r'\1nation=""', text)
    text = _ANGLE_POINT.sub(lambda m: _MOTION_ATTRS.sub("", m.group(0)), text)
    if chart_type:
        text = text.replace('<chart_analysis type="Natal">', f'<chart_analysis type="{chart_type}">', 1)
    if data_tag:
        text = text.replace("<birth_data ", f"<{data_tag} ", 1)
    return text

# Server instructions for AI assistants
SERVER_INSTRUCTIONS = """
Kerykeion MCP Server - Astrological Chart Generation

This server provides tools to generate astrological charts including:
- Natal (birth) charts
- Synastry (relationship compatibility) charts  
- Transit charts (current transits to natal positions)
- Composite charts (relationship charts)
- Planetary return charts (Solar, Lunar returns)
- Current planetary positions

And techniques beyond the wheel (which tool for which question):
- find_sky_events: when something happens in the sky, for everyone -- sign
  ingresses, retrograde stations and periods, lunations, eclipses,
  void-of-course Moons, planet-to-planet aspects -- with exact times in the
  caller's timezone. Use it to date or verify any forecast or calendar entry
  rather than recalling dates from memory.
- get_daily_almanac: one day at one place -- sunrise/sunset, planetary
  hours, the Moon's phase and sign, and whether it is void of course.
- get_transit_timeline: when transits to a birth chart begin, perfect and
  end over a date range. (For the transits at a single moment use
  generate_transit_chart; the immanuel server's transit-to-natal tools
  cover the same moment-in-time question.)
- get_time_lords: profections, firdaria and zodiacal releasing -- which
  planet and sign "rule" a year or chapter of life.
- get_directions: solar arc, secondary progressions and primary directions.
- analyze_chart: dominants, mutual receptions, midpoints, fixed stars,
  horary indicators, planetary phenomena.
- get_astrocartography and generate_relocated_chart: which planetary lines
  run near a place, and the birth chart cast for that place.
For a year ahead, combine get_time_lords (profections, zodiacal releasing),
get_transit_timeline and find_sky_events (stations, eclipses). Time lords,
directions and relocation all depend on an accurate birth time.

All tools operate in OFFLINE mode - you must provide:
- Latitude (lat): Positive for North, negative for South
- Longitude (lng): Positive for East, negative for West
- Timezone (tz_str): IANA timezone format (e.g., "Europe/Rome", "America/New_York")

Output formats (output_format parameter):
- "text": AI-readable text description only
- "images": text plus SVG/PNG files saved to disk (paths returned as svg_path/png_path)
- "all": text and images

Every response includes a "status" field ("success" or "error") and, on
success, an "applied_settings" block reporting exactly which house system,
zodiac type, and sidereal mode were used -- never assume a requested setting
was honored without checking it there. On error, the response includes an
educational "error" message and "hint" instead of a raw exception.

A response may also carry a "warnings" list; act on every entry. Inside the
polar circles (beyond about 66.56 deg N/S) Placidus and Koch houses do not
exist, so those charts use Porphyry cusps instead: applied_settings.house_system
then reads e.g. "O (Porphyry, polar fallback from P Placidus)" and a warning
says so. Tell the user which house system was actually used. Every other
house system is cast as asked at the true latitude. Synastry and transit
charts keep each chart's own houses (an overlay uses the houses of the chart
it lands in), so with one polar person house_system reads "mixed: ..." and
names each person's system; a composite has one set of houses, so both
people are cast with Porphyry. Exactly at a pole (latitude +/-90) there is
no horizon: timed charts are refused with type "PoleError".

The angles (Ascendant, Descendant, MC, IC) carry no motion or speed: they
turn with the sky, so "retrograde" does not apply to them. Every tool that
lists aspects takes exclude_derived_points=True for a shorter list without the
mirrored aspects to the Descendant, IC and South Node and without
angle-to-angle aspects; without it, a synastry lists each contact up to
four times (to both ends of an axis in each chart).

Common timezones: UTC, Europe/London, Europe/Paris, Europe/Rome,
America/New_York, America/Los_Angeles, Asia/Tokyo, Australia/Sydney

Interpretation framing: present challenging aspects and hard placements as
developmental invitations, not verdicts or predictions of doom. Never offer
medical, legal, or fatalistic ("you will die/divorce/fail") predictions from
a chart. House-dependent claims (Ascendant, house placements, angles) require
a confident birth time -- flag uncertainty when the birth time is approximate
or unknown rather than presenting house-based claims as fact.
"""

# Create MCP server instance
mcp = FastMCP(
    name="Kerykeion Charts",
    instructions=SERVER_INSTRUCTIONS,
)


def single_chart_response(
    subject,
    chart_type: str,
    house_system: str,
    zodiac_type: str,
    sidereal_mode: Optional[str],
    theme: str,
    language: str,
    chart_style: str,
    exclude_derived_points: bool,
    output_format: str,
    output_dir: Optional[str],
) -> dict:
    """
    The response for a one-wheel chart of `subject` (natal, relocated): its
    text, applied_settings, warnings and, if asked, the wheel images.

    `chart_type` labels the response, the text's <chart_analysis> element
    (kerykeion builds both as natal chart data) and the image file names.
    """
    chart_data = ChartDataFactory.create_natal_chart_data(subject, **ASPECT_SETTINGS)
    if exclude_derived_points:
        chart_data.aspects = drop_derived_aspects(chart_data.aspects)

    label = chart_type.lower()
    result = {
        "status": "success",
        "chart_type": chart_type,
        "chart_style": chart_style,
        "subject_name": subject.name,
        "applied_settings": build_applied_settings(
            house_system, zodiac_type, sidereal_mode, theme=theme, language=language, chart_style=chart_style
        ),
        "text": context_text(chart_data, chart_type=None if chart_type == "Natal" else chart_type),
    }
    if exclude_derived_points:
        result["applied_settings"]["exclude_derived_points"] = True
    report_polar_fallback(result, house_system, {label: subject})
    report_ephemeris_omissions(result, {label: subject})

    if output_format in ("images", "all"):
        drawer = ChartDrawer(
            chart_data=chart_data,
            theme=theme,
            chart_language=language,
        )
        svg_string = get_svg_by_style(drawer, chart_style)
        result.update(generate_and_save_images(
            svg_string=svg_string,
            chart_name=f"{label}_{chart_style}_{subject.name}",
            output_dir=output_dir,
        ))
    return result

def relationship_score_v2(person1, person2) -> dict:
    """The relationship score v2 block: kerykeion 6.1's opt-in Discepolo rewrite."""
    score = RelationshipScoreFactoryV2(person1, person2).get_relationship_score()
    return {
        "version": "v2",
        "value": score.score_value,
        "description": score.score_description,
        "is_destiny_sign": score.is_destiny_sign,
        "destiny_bonus_awarded": score.destiny_bonus_awarded,
        "contacts": [
            {k: getattr(contact, k) for k in ("p1_name", "p2_name", "aspect", "orbit", "rule", "points")}
            for contact in score.contacts
        ],
        "scale": "0-44+ (Discepolo method, v2)",
        "note": (
            "Counts specific aspect contacts per Ciro Discepolo's method; "
            "one lens among many, not a verdict on relationship viability."
        ),
    }


# =============================================================================
# PROMPTS - Pre-defined conversation starters
# =============================================================================

@mcp.prompt()
def natal_chart_prompt() -> str:
    """Prompt template for creating a natal chart."""
    return """I'd like to generate a natal (birth) chart. Please ask me for:
1. Name (or identifier)
2. Birth date (year, month, day)
3. Birth time (hour, minute) - as accurate as possible
4. Birth location coordinates (latitude, longitude) or city name to look up
5. Timezone (IANA format like "Europe/Rome" or "America/New_York")

Then use the generate_natal_chart tool to create the chart and provide 
an interpretation of the key placements."""


@mcp.prompt()
def synastry_prompt() -> str:
    """Prompt template for creating a synastry/compatibility chart."""
    return """I'd like to analyze relationship compatibility with a synastry chart. 
Please ask me for birth data for both people:
- Name, birth date, birth time, location coordinates, and timezone

Then use the generate_synastry_chart tool to create the chart and analyze 
the key aspects between the two charts."""


@mcp.prompt()
def transit_prompt() -> str:
    """Prompt template for analyzing current transits."""
    return """I'd like to see my current planetary transits. Please ask me for:
1. My birth data (name, date, time, location coordinates, timezone)
2. My current location coordinates and timezone (for transit calculations)

Then use the generate_transit_chart tool to show which transiting planets 
are making aspects to my natal positions."""


@mcp.prompt()
def year_ahead_prompt() -> str:
    """Prompt template for a year-ahead forecast from time lords, transits and sky events."""
    return """I'd like a forecast for my year ahead. Please ask me for:
1. My birth data (name, date, time, location coordinates, timezone), and how
   sure I am of the birth time
2. The start date of the year I want covered (default: today)

Then:
- get_time_lords with technique "profections" for the year's house and lord,
  and "zodiacal_releasing" (lot "spirit" for career, "fortune" for body and
  circumstances) for the larger chapter and any peak period
- get_transit_timeline for the year, focusing on transits to the profected
  lord and the angles
- find_sky_events with kind "stations" and "eclipses" for the year, and note
  any that fall on my natal points
Weave these into one narrative by season, with dates, and say which parts
rely on the birth time."""


@mcp.prompt()
def relocation_prompt() -> str:
    """Prompt template for comparing places through astrocartography and relocated charts."""
    return """I'd like to know how different places might feel for me astrologically.
Please ask me for:
1. My birth data (name, date, time, location coordinates, timezone)
2. The places I'm considering (names, or coordinates and timezones)

Then use get_astrocartography with those places as locations to find the
planetary lines near each, and generate_relocated_chart for the most
interesting ones to see which houses the planets move into and what rises
there. Compare the places side by side."""


# =============================================================================
# TOOLS - Chart Generation
# =============================================================================

OutputFormat = Literal["text", "images", "all"]
ChartStyle = Literal["full", "wheel_only", "aspect_grid"]


def get_svg_by_style(drawer: ChartDrawer, chart_style: str) -> str:
    """Generate SVG string based on chart style."""
    if chart_style == "wheel_only":
        return drawer.generate_wheel_only_svg_string()
    elif chart_style == "aspect_grid":
        return drawer.generate_aspect_grid_only_svg_string()
    else:
        return drawer.generate_svg_string()


@mcp.tool()
@handle_chart_errors
def generate_natal_chart(
    name: str,
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    lat: float,
    lng: float,
    tz_str: str,
    city: str = "",
    nation: str = "",
    theme: str = "classic",
    language: str = "EN",
    house_system: str = "P",
    zodiac_type: str = "Tropical",
    sidereal_mode: Optional[str] = None,
    exclude_derived_points: bool = False,
    output_format: OutputFormat = "all",
    output_dir: Optional[str] = None,
    chart_style: ChartStyle = "full",
) -> dict:
    """
    Generate a natal (birth) chart for an individual.

    Args:
        name: Name or identifier for the chart subject
        year: Birth year (e.g., 1990)
        month: Birth month (1-12)
        day: Birth day (1-31)
        hour: Birth hour (0-23, 24-hour format)
        minute: Birth minute (0-59)
        lat: Latitude of birth location (positive=North, negative=South)
        lng: Longitude of birth location (positive=East, negative=West)
        tz_str: IANA timezone (e.g., "Europe/Rome", "America/New_York")
        city: Birth city name (optional; used only for chart labeling, not calculation)
        nation: Birth country/nation code (optional; used only for chart labeling)
        theme: Chart theme - "classic", "dark" or "black-and-white" (any other name gives "classic")
        language: Chart language - "EN", "IT", "FR", "ES", "PT", "CN", "RU", "TR", "DE", "HI"
        house_system: House system - "P" (Placidus), "W" (Whole Sign), "K" (Koch), etc.
        zodiac_type: "Tropical" (Western) or "Sidereal" (requires sidereal_mode, e.g. 'LAHIRI' for Vedic)
        sidereal_mode: Ayanamsha, required if zodiac_type is "Sidereal" (e.g. "LAHIRI")
        exclude_derived_points: Drop aspects that repeat others: any aspect to the
            Descendant, IC or South Node (each mirrors one to the Ascendant, MC or
            North Node) and any aspect between two angles. Default False.
        output_format: "text" (text only), "images" (text + save images), or "all"
        output_dir: Directory to save chart images (optional)
        chart_style: "full" (complete chart), "wheel_only" (just the wheel), "aspect_grid" (just aspects table)

    Returns:
        dict: status, applied_settings (settings actually used), text analysis, and file paths
    """
    logger.info("Generating natal chart")
    logger.debug(f"Subject: {name}")

    theme = validate_theme(theme)
    language = validate_language(language)
    chart_style = validate_chart_style(chart_style)
    subject, house_system, zodiac_type, sidereal_mode = natal_subject(
        name, year, month, day, hour, minute, lat, lng, tz_str, city, nation,
        house_system, zodiac_type, sidereal_mode)

    result = single_chart_response(
        subject, "Natal", house_system, zodiac_type, sidereal_mode, theme, language,
        chart_style, exclude_derived_points, output_format, output_dir)
    logger.info("Natal chart generated")
    return result


@mcp.tool()
@handle_chart_errors
def generate_synastry_chart(
    name1: str,
    year1: int, month1: int, day1: int,
    hour1: int, minute1: int,
    lat1: float, lng1: float, tz_str1: str,
    name2: str,
    year2: int, month2: int, day2: int,
    hour2: int, minute2: int,
    lat2: float, lng2: float, tz_str2: str,
    city1: str = "", nation1: str = "",
    city2: str = "", nation2: str = "",
    theme: str = "classic",
    language: str = "EN",
    house_system: str = "P",
    zodiac_type: str = "Tropical",
    sidereal_mode: Optional[str] = None,
    exclude_derived_points: bool = False,
    include_relationship_score: bool = True,
    relationship_score_version: Literal["v1", "v2"] = "v1",
    output_format: OutputFormat = "all",
    output_dir: Optional[str] = None,
    chart_style: ChartStyle = "full",
) -> dict:
    """
    Generate a synastry chart comparing two people for compatibility analysis.

    Each person keeps their own houses, because each house overlay places one
    person's planets in the other's houses. If one person was born inside a
    polar circle (Placidus/Koch fall back to Porphyry there), the two charts'
    house systems differ: applied_settings.house_system reads "mixed: ..." and
    names each person's system. (A composite, with one set of houses, casts
    both people with Porphyry instead.)

    Response contains 'svg_path'/'png_path' (local file paths) when
    output_format includes images -- read the SVG file directly to embed it.

    Args:
        name1: Name of first person
        year1, month1, day1: Birth date of first person
        hour1, minute1: Birth time of first person
        lat1, lng1: Birth coordinates of first person
        tz_str1: Timezone of first person's birth
        city1, nation1: Birth city/nation of first person (optional, chart labeling only)
        name2: Name of second person
        year2, month2, day2: Birth date of second person
        hour2, minute2: Birth time of second person
        lat2, lng2: Birth coordinates of second person
        tz_str2: Timezone of second person's birth
        city2, nation2: Birth city/nation of second person (optional, chart labeling only)
        theme: Chart theme
        language: Chart language (default: EN)
        house_system: House system identifier
        zodiac_type: "Tropical" or "Sidereal" (requires sidereal_mode, e.g. 'LAHIRI' for Vedic)
        sidereal_mode: Ayanamsha, required if zodiac_type is "Sidereal"
        exclude_derived_points: Drop aspects that repeat others: any aspect to the
            Descendant, IC or South Node (each mirrors one to the Ascendant, MC or
            North Node) and any aspect between two angles. Default False.
        include_relationship_score: Include compatibility score calculation
        relationship_score_version: "v1" (default) or "v2", kerykeion 6.1's
            rewrite of Discepolo's score: all nine luminary pairs, Venus-Mars
            contacts in both directions, and each scoring contact listed with
            its orb and points. v2 needs zodiac_type "Tropical".
        output_format: "text", "images", or "all"
        output_dir: Directory to save chart images (optional)
        chart_style: "full", "wheel_only", or "aspect_grid"

    Returns:
        dict: Synastry analysis with status, applied_settings, and file paths
    """
    logger.info("Generating synastry chart")
    logger.debug(f"Subjects: {name1}, {name2}")

    validate_coordinates(lat1, lng1, label="Person 1")
    validate_datetime_fields(year1, month1, day1, hour1, minute1, label="Person 1")
    validate_timezone(tz_str1, label="Person 1")
    validate_coordinates(lat2, lng2, label="Person 2")
    validate_datetime_fields(year2, month2, day2, hour2, minute2, label="Person 2")
    validate_timezone(tz_str2, label="Person 2")
    theme = validate_theme(theme)
    language = validate_language(language)
    house_system = validate_house_system(house_system)
    chart_style = validate_chart_style(chart_style)
    zodiac_type = validate_zodiac_type(zodiac_type)
    sidereal_mode = validate_sidereal_mode(zodiac_type, sidereal_mode)
    validate_relationship_score_version(relationship_score_version, zodiac_type)
    city1, nation1 = resolve_location(city1, nation1, lat1, lng1)
    city2, nation2 = resolve_location(city2, nation2, lat2, lng2)

    # Create both subjects
    person1 = SubjectFactory.from_birth_data(
        name=name1, year=year1, month=month1, day=day1,
        hour=hour1, minute=minute1,
        lat=lat1, lng=lng1, tz_str=tz_str1,
        city=city1, nation=nation1,
        houses_system_identifier=house_system,
        zodiac_type=zodiac_type,
        sidereal_mode=sidereal_mode,
        online=False,
        active_points=ACTIVE_POINTS,
    )

    person2 = SubjectFactory.from_birth_data(
        name=name2, year=year2, month=month2, day=day2,
        hour=hour2, minute=minute2,
        lat=lat2, lng=lng2, tz_str=tz_str2,
        city=city2, nation=nation2,
        houses_system_identifier=house_system,
        zodiac_type=zodiac_type,
        sidereal_mode=sidereal_mode,
        online=False,
        active_points=ACTIVE_POINTS,
    )

    # Create synastry chart data
    synastry_data = ChartDataFactory.create_synastry_chart_data(
        first_subject=person1,
        second_subject=person2,
        include_house_comparison=True,
        include_relationship_score=include_relationship_score and relationship_score_version == "v1",
        **ASPECT_SETTINGS,
    )

    if exclude_derived_points:
        synastry_data.aspects = drop_derived_aspects(synastry_data.aspects)

    result = {
        "status": "success",
        "chart_type": "Synastry",
        "subjects": [name1, name2],
        "applied_settings": build_applied_settings(
            house_system, zodiac_type, sidereal_mode, theme=theme, language=language, chart_style=chart_style
        ),
        "text": context_text(synastry_data),
    }
    if exclude_derived_points:
        result["applied_settings"]["exclude_derived_points"] = True
    report_polar_fallback(result, house_system, {"person1": person1, "person2": person2})
    report_ephemeris_omissions(result, {"person1": person1, "person2": person2})
    
    # Add relationship score if available
    if include_relationship_score and relationship_score_version == "v2":
        result["relationship_score"] = relationship_score_v2(person1, person2)
        result["applied_settings"]["relationship_score_version"] = "v2"
    elif include_relationship_score and synastry_data.relationship_score:
        score = synastry_data.relationship_score
        result["relationship_score"] = {
            "version": "v1",
            "value": score.score_value,
            "description": score.score_description,
            # Sun signs in the same quadruplicity, per Discepolo
            "is_destiny_sign": score.is_destiny_sign,
            "breakdown": [item.model_dump() for item in score.score_breakdown],
            "scale": "0-44+ (Discepolo method)",
            "note": (
                "Counts specific aspect contacts per Ciro Discepolo's method; "
                "one lens among many, not a verdict on relationship viability."
            ),
        }
    
    # Generate and save images if requested
    if output_format in ("images", "all"):
        drawer = ChartDrawer(
            chart_data=synastry_data,
            theme=theme,
            chart_language=language,
        )
        svg_string = get_svg_by_style(drawer, chart_style)
        
        image_paths = generate_and_save_images(
            svg_string=svg_string,
            chart_name=f"synastry_{name1}_{name2}",
            output_dir=output_dir,
        )
        result.update(image_paths)
    
    logger.info("Synastry chart generated")
    return result


@mcp.tool()
@handle_chart_errors
def generate_transit_chart(
    natal_name: str,
    natal_year: int, natal_month: int, natal_day: int,
    natal_hour: int, natal_minute: int,
    natal_lat: float, natal_lng: float, natal_tz_str: str,
    transit_lat: float,
    transit_lng: float,
    transit_tz_str: str,
    natal_city: str = "", natal_nation: str = "",
    transit_year: Optional[int] = None,
    transit_month: Optional[int] = None,
    transit_day: Optional[int] = None,
    transit_hour: Optional[int] = None,
    transit_minute: Optional[int] = None,
    theme: str = "classic",
    language: str = "EN",
    house_system: str = "P",
    zodiac_type: str = "Tropical",
    sidereal_mode: Optional[str] = None,
    exclude_derived_points: bool = False,
    output_format: OutputFormat = "all",
    output_dir: Optional[str] = None,
    chart_style: ChartStyle = "full",
) -> dict:
    """
    Generate a transit chart showing current (or specified) planetary transits to a natal chart.

    Response contains 'svg_path'/'png_path' (local file paths) when
    output_format includes images -- read the SVG file directly to embed it.

    If transit date/time is not specified, uses current time.

    Args:
        natal_name: Name of the natal chart subject
        natal_year, natal_month, natal_day: Birth date
        natal_hour, natal_minute: Birth time
        natal_lat, natal_lng: Birth coordinates
        natal_tz_str: Birth timezone
        natal_city, natal_nation: Birth city/nation (optional, chart labeling only)
        transit_lat, transit_lng: Current/transit location coordinates
        transit_tz_str: Current/transit timezone
        transit_year, transit_month, transit_day: Transit date (optional, defaults to now)
        transit_hour, transit_minute: Transit time (optional, defaults to now)
        theme: Chart theme
        language: Chart language (default: EN)
        house_system: House system identifier -- applied to both the natal and transit subjects
        zodiac_type: "Tropical" or "Sidereal" (requires sidereal_mode, e.g. 'LAHIRI' for Vedic)
        sidereal_mode: Ayanamsha, required if zodiac_type is "Sidereal"
        exclude_derived_points: Drop aspects that repeat others: any aspect to the
            Descendant, IC or South Node (each mirrors one to the Ascendant, MC or
            North Node) and any aspect between two angles. Default False.
        output_format: "text", "images", or "all"
        output_dir: Directory to save chart images (optional)
        chart_style: "full", "wheel_only", or "aspect_grid"

    Returns:
        dict: Transit analysis with status, applied_settings, and file paths
    """
    logger.info("Generating transit chart")
    logger.debug(f"Natal subject: {natal_name}")

    validate_coordinates(natal_lat, natal_lng, label="Natal location")
    validate_datetime_fields(natal_year, natal_month, natal_day, natal_hour, natal_minute, label="Natal date")
    validate_timezone(natal_tz_str, label="Natal timezone")
    validate_coordinates(transit_lat, transit_lng, label="Transit location")
    validate_timezone(transit_tz_str, label="Transit timezone")
    if all(v is not None for v in [transit_year, transit_month, transit_day, transit_hour, transit_minute]):
        validate_datetime_fields(transit_year, transit_month, transit_day, transit_hour, transit_minute, label="Transit date")
    theme = validate_theme(theme)
    language = validate_language(language)
    house_system = validate_house_system(house_system)
    chart_style = validate_chart_style(chart_style)
    zodiac_type = validate_zodiac_type(zodiac_type)
    sidereal_mode = validate_sidereal_mode(zodiac_type, sidereal_mode)
    natal_city, natal_nation = resolve_location(natal_city, natal_nation, natal_lat, natal_lng)
    transit_city, transit_nation = resolve_location("", "", transit_lat, transit_lng)

    # Create natal subject
    natal = SubjectFactory.from_birth_data(
        name=natal_name,
        year=natal_year, month=natal_month, day=natal_day,
        hour=natal_hour, minute=natal_minute,
        lat=natal_lat, lng=natal_lng, tz_str=natal_tz_str,
        city=natal_city, nation=natal_nation,
        houses_system_identifier=house_system,
        zodiac_type=zodiac_type,
        sidereal_mode=sidereal_mode,
        online=False,
        active_points=ACTIVE_POINTS,
    )

    # Create transit subject - either current time or specified time
    if all(v is not None for v in [transit_year, transit_month, transit_day, transit_hour, transit_minute]):
        transit = SubjectFactory.from_birth_data(
            name="Transits",
            year=transit_year, month=transit_month, day=transit_day,
            hour=transit_hour, minute=transit_minute,
            lat=transit_lat, lng=transit_lng, tz_str=transit_tz_str,
            city=transit_city, nation=transit_nation,
            houses_system_identifier=house_system,
            zodiac_type=zodiac_type,
            sidereal_mode=sidereal_mode,
            online=False,
            active_points=ACTIVE_POINTS,
        )
    else:
        transit = SubjectFactory.from_current_time(
            name="Current Transits",
            lat=transit_lat, lng=transit_lng, tz_str=transit_tz_str,
            city=transit_city, nation=transit_nation,
            houses_system_identifier=house_system,
            zodiac_type=zodiac_type,
            sidereal_mode=sidereal_mode,
            online=False,
            active_points=ACTIVE_POINTS,
        )

    # Create transit chart data
    transit_data = ChartDataFactory.create_transit_chart_data(
        natal_subject=natal,
        transit_subject=transit,
        **ASPECT_SETTINGS,
    )

    if exclude_derived_points:
        transit_data.aspects = drop_derived_aspects(transit_data.aspects)

    result = {
        "status": "success",
        "chart_type": "Transit",
        "natal_subject": natal_name,
        # The moment actually cast, in the transit zone (kerykeion 6 has no
        # utc_time, so this used to read "current" even for explicit dates).
        "transit_time": transit.iso_formatted_local_datetime,
        "applied_settings": build_applied_settings(
            house_system, zodiac_type, sidereal_mode, theme=theme, language=language, chart_style=chart_style
        ),
        "text": context_text(transit_data),
    }
    if exclude_derived_points:
        result["applied_settings"]["exclude_derived_points"] = True
    report_polar_fallback(result, house_system, {"natal": natal, "transit": transit})
    report_ephemeris_omissions(result, {"natal": natal, "transit": transit})
    
    # Generate and save images if requested
    if output_format in ("images", "all"):
        drawer = ChartDrawer(
            chart_data=transit_data,
            theme=theme,
            chart_language=language,
        )
        svg_string = get_svg_by_style(drawer, chart_style)
        
        image_paths = generate_and_save_images(
            svg_string=svg_string,
            chart_name=f"transit_{natal_name}",
            output_dir=output_dir,
        )
        result.update(image_paths)
    
    logger.info("Transit chart generated")
    return result


@mcp.tool()
@handle_chart_errors
def generate_composite_chart(
    name1: str,
    year1: int, month1: int, day1: int,
    hour1: int, minute1: int,
    lat1: float, lng1: float, tz_str1: str,
    name2: str,
    year2: int, month2: int, day2: int,
    hour2: int, minute2: int,
    lat2: float, lng2: float, tz_str2: str,
    city1: str = "", nation1: str = "",
    city2: str = "", nation2: str = "",
    theme: str = "classic",
    language: str = "EN",
    house_system: str = "P",
    zodiac_type: str = "Tropical",
    sidereal_mode: Optional[str] = None,
    exclude_derived_points: bool = False,
    output_format: OutputFormat = "all",
    output_dir: Optional[str] = None,
    chart_style: ChartStyle = "full",
) -> dict:
    """
    Generate a composite chart (midpoint composite) for two people.

    Response contains 'svg_path'/'png_path' (local file paths) when
    output_format includes images -- read the SVG file directly to embed it.

    A composite chart creates a single chart representing the relationship
    by calculating the midpoints of each planet between two charts.

    Args:
        name1: Name of first person
        year1, month1, day1: Birth date of first person
        hour1, minute1: Birth time of first person
        lat1, lng1: Birth coordinates of first person
        tz_str1: Timezone of first person's birth
        city1, nation1: Birth city/nation of first person (optional, chart labeling only)
        name2: Name of second person
        year2, month2, day2: Birth date of second person
        hour2, minute2: Birth time of second person
        lat2, lng2: Birth coordinates of second person
        tz_str2: Timezone of second person's birth
        city2, nation2: Birth city/nation of second person (optional, chart labeling only)
        theme: Chart theme
        language: Chart language (default: EN)
        house_system: House system identifier
        zodiac_type: "Tropical" or "Sidereal" (requires sidereal_mode, e.g. 'LAHIRI' for Vedic)
        sidereal_mode: Ayanamsha, required if zodiac_type is "Sidereal"
        exclude_derived_points: Drop aspects that repeat others: any aspect to the
            Descendant, IC or South Node (each mirrors one to the Ascendant, MC or
            North Node) and any aspect between two angles. Default False.
        output_format: "text", "images", or "all"
        output_dir: Directory to save chart images (optional)
        chart_style: "full", "wheel_only", or "aspect_grid"

    Returns:
        dict: Composite chart with status, applied_settings, and file paths
    """
    logger.info("Generating composite chart")
    logger.debug(f"Subjects: {name1}, {name2}")

    validate_coordinates(lat1, lng1, label="Person 1")
    validate_datetime_fields(year1, month1, day1, hour1, minute1, label="Person 1")
    validate_timezone(tz_str1, label="Person 1")
    validate_coordinates(lat2, lng2, label="Person 2")
    validate_datetime_fields(year2, month2, day2, hour2, minute2, label="Person 2")
    validate_timezone(tz_str2, label="Person 2")
    theme = validate_theme(theme)
    language = validate_language(language)
    house_system = validate_house_system(house_system)
    chart_style = validate_chart_style(chart_style)
    zodiac_type = validate_zodiac_type(zodiac_type)
    sidereal_mode = validate_sidereal_mode(zodiac_type, sidereal_mode)
    city1, nation1 = resolve_location(city1, nation1, lat1, lng1)
    city2, nation2 = resolve_location(city2, nation2, lat2, lng2)

    # Create both subjects
    person1_args = dict(
        name=name1, year=year1, month=month1, day=day1,
        hour=hour1, minute=minute1,
        lat=lat1, lng=lng1, tz_str=tz_str1,
        city=city1, nation=nation1,
        houses_system_identifier=house_system,
        zodiac_type=zodiac_type,
        sidereal_mode=sidereal_mode,
        online=False,
        active_points=ACTIVE_POINTS,
    )
    person1 = SubjectFactory.from_birth_data(**person1_args)

    person2_args = dict(
        name=name2, year=year2, month=month2, day=day2,
        hour=hour2, minute=minute2,
        lat=lat2, lng=lng2, tz_str=tz_str2,
        city=city2, nation=nation2,
        houses_system_identifier=house_system,
        zodiac_type=zodiac_type,
        sidereal_mode=sidereal_mode,
        online=False,
        active_points=ACTIVE_POINTS,
    )
    person2 = SubjectFactory.from_birth_data(**person2_args)

    # CompositeSubjectFactory refuses two different *requested* house systems,
    # so if only one person fell back to Porphyry, cast both with Porphyry
    # explicitly. (The polar one still reports its fallback: its effective
    # system differs from the one the caller asked for.)
    matched = None
    fallen1, fallen2 = fell_back(person1, house_system), fell_back(person2, house_system)
    if fallen1 != fallen2:
        person1 = SubjectFactory.from_birth_data(
            **{**person1_args, "houses_system_identifier": PORPHYRY})
        person2 = SubjectFactory.from_birth_data(
            **{**person2_args, "houses_system_identifier": PORPHYRY})
        matched = ("person2", "person1") if fallen1 else ("person1", "person2")

    # Create composite subject
    composite = composite_subject(person1, person2)
    
    # Create composite chart data
    composite_data = ChartDataFactory.create_composite_chart_data(composite, **ASPECT_SETTINGS)
    
    if exclude_derived_points:
        composite_data.aspects = drop_derived_aspects(composite_data.aspects)

    result = {
        "status": "success",
        "chart_type": "Composite",
        "subjects": [name1, name2],
        "applied_settings": build_applied_settings(
            house_system, zodiac_type, sidereal_mode, theme=theme, language=language, chart_style=chart_style
        ),
        "text": context_text(composite_data),
    }
    if exclude_derived_points:
        result["applied_settings"]["exclude_derived_points"] = True
    report_polar_fallback(result, house_system, {"person1": person1, "person2": person2}, matched)
    report_ephemeris_omissions(result, {"person1": person1, "person2": person2})

    # Generate and save images if requested
    if output_format in ("images", "all"):
        drawer = ChartDrawer(
            chart_data=composite_data,
            theme=theme,
            chart_language=language,
        )
        svg_string = get_svg_by_style(drawer, chart_style)
        
        image_paths = generate_and_save_images(
            svg_string=svg_string,
            chart_name=f"composite_{name1}_{name2}",
            output_dir=output_dir,
        )
        result.update(image_paths)
    
    logger.info("Composite chart generated")
    return result


@mcp.tool()
@handle_chart_errors
def generate_planetary_return(
    name: str,
    year: int, month: int, day: int,
    hour: int, minute: int,
    lat: float, lng: float, tz_str: str,
    city: str = "", nation: str = "",
    return_type: str = "Solar",
    return_year: Optional[int] = None,
    return_month: Optional[int] = None,
    return_day: Optional[int] = None,
    return_lat: Optional[float] = None,
    return_lng: Optional[float] = None,
    return_tz_str: Optional[str] = None,
    return_city: str = "", return_nation: str = "",
    theme: str = "classic",
    language: str = "EN",
    house_system: str = "P",
    zodiac_type: str = "Tropical",
    sidereal_mode: Optional[str] = None,
    exclude_derived_points: bool = False,
    output_format: OutputFormat = "all",
    output_dir: Optional[str] = None,
    chart_style: ChartStyle = "full",
) -> dict:
    """
    Generate a planetary return chart (Solar Return, Lunar Return)

    Response contains 'svg_path'/'png_path' (local file paths) when
    output_format includes images -- read the SVG file directly to embed it.

    A return chart is calculated for when a planet returns to its natal position.
    Solar returns occur yearly, lunar returns monthly. Standard convention casts
    a return chart for wherever the person actually is at the time of the return
    (relocation) -- pass return_lat/return_lng/return_tz_str to do that; if
    omitted, the return is cast for the birth location.

    Args:
        name: Name of the chart subject
        year, month, day: Birth date
        hour, minute: Birth time
        lat, lng: Birth coordinates
        tz_str: Birth timezone
        city, nation: Birth city/nation (optional, chart labeling only)
        return_type: "Solar" (yearly) or "Lunar" (monthly)
        return_year: Year to start searching for the return from (defaults to today's year)
        return_month, return_day: Month/day to start searching from (defaults to today,
            unless only return_year is given, in which case defaults to Jan 1 for
            backward compatibility)
        return_lat, return_lng, return_tz_str: Location to cast the return chart for
            (defaults to birth location if omitted)
        return_city, return_nation: Label for the return location (optional, chart
            labeling only). If omitted, a relocated return is labeled with its
            coordinates; a non-relocated return keeps the birth location label.
        theme: Chart theme
        language: Chart language (default: EN)
        house_system: House system identifier
        zodiac_type: "Tropical" only. Sidereal return charts are rejected with an
            explanatory error -- the underlying return search is not sidereal-aware.
        sidereal_mode: Not supported for returns (see zodiac_type)
        exclude_derived_points: Drop aspects that repeat others: any aspect to the
            Descendant, IC or South Node (each mirrors one to the Ascendant, MC or
            North Node) and any aspect between two angles. Default False.
        output_format: "text", "images", or "all"
        output_dir: Directory to save chart images (optional)
        chart_style: "full", "wheel_only", or "aspect_grid"

    Returns:
        dict: Return chart with status, applied_settings, and file paths
    """
    if return_type not in ("Solar", "Lunar"):
        raise ChartInputError(
            f"Invalid return_type '{return_type}'.",
            hint="Valid return types are: Solar, Lunar",
        )
    zodiac_type = validate_zodiac_type(zodiac_type)
    if zodiac_type == "Sidereal":
        # kerykeion's return search compares the natal subject's stored
        # (sidereal) longitude against transiting *tropical* longitudes, so a
        # sidereal return lands ~an ayanamsha of solar motion off (verified
        # by probe: 2030 LAHIRI solar return found 25 days early). Reject
        # rather than ship a silently wrong chart.
        raise ChartInputError(
            "Sidereal return charts are not yet supported by the underlying search.",
            hint=(
                "Generate the return tropically, or use a sidereal transit "
                "chart at the known return moment."
            ),
        )
    sidereal_mode = validate_sidereal_mode(zodiac_type, sidereal_mode)

    logger.info(f"Generating {return_type} return")
    logger.debug(f"Subject: {name}")

    validate_coordinates(lat, lng)
    validate_datetime_fields(year, month, day, hour, minute)
    validate_timezone(tz_str)
    theme = validate_theme(theme)
    language = validate_language(language)
    house_system = validate_house_system(house_system)
    chart_style = validate_chart_style(chart_style)
    city, nation = resolve_location(city, nation, lat, lng)

    search_lat = return_lat if return_lat is not None else lat
    search_lng = return_lng if return_lng is not None else lng
    search_tz_str = return_tz_str if return_tz_str is not None else tz_str
    if return_lat is not None or return_lng is not None:
        validate_coordinates(search_lat, search_lng, label="Return location")
    if return_tz_str is not None:
        validate_timezone(search_tz_str, label="Return timezone")

    # Label the return chart with the *return* location: an explicit
    # return_city wins; a relocated return without one gets a coordinate
    # label; a non-relocated return keeps the birth label.
    if not return_city and return_lat is None and return_lng is None:
        return_city_label, return_nation_label = city, nation
    else:
        return_city_label, return_nation_label = resolve_location(
            return_city, return_nation, search_lat, search_lng
        )

    # Default to today's date (needed for lunar returns, which recur every
    # ~27.3 days -- searching from Jan 1 would return January's lunar return
    # for a caller in July). Jan-1 default is preserved when only return_year
    # is given, for backward compatibility.
    if return_year is None and return_month is None and return_day is None:
        today = datetime.now()
        return_year, return_month, return_day = today.year, today.month, today.day
    else:
        if return_year is None:
            return_year = datetime.now().year
        if return_month is None:
            return_month = 1
        if return_day is None:
            return_day = 1

    # Create natal subject
    natal = SubjectFactory.from_birth_data(
        name=name,
        year=year, month=month, day=day,
        hour=hour, minute=minute,
        lat=lat, lng=lng, tz_str=tz_str,
        city=city, nation=nation,
        houses_system_identifier=house_system,
        zodiac_type=zodiac_type,
        sidereal_mode=sidereal_mode,
        online=False,
        active_points=ACTIVE_POINTS,
    )

    # Create return factory and get return subject
    return_factory = PlanetaryReturnFactory(
        subject=natal,
        lat=search_lat,
        lng=search_lng,
        tz_str=search_tz_str,
        online=False,
    )
    # Use next_return_from_date (next_return_from_year is deprecated)
    return_model = return_factory.next_return_from_date(
        year=return_year,
        month=return_month,
        day=return_day,
        return_type=return_type,
    )

    # The factory only locates the moment of exactitude -- the subject it
    # builds ignores the requested house system (always Placidus). Rebuild
    # the return subject at that moment with the settings actually requested,
    # so applied_settings stays truthful by construction.
    return_subject = SubjectFactory.from_iso_utc_time(
        name=f"{name} {return_type} Return",
        iso_utc_time=return_model.iso_formatted_utc_datetime,
        lat=search_lat, lng=search_lng, tz_str=search_tz_str,
        city=return_city_label, nation=return_nation_label,
        houses_system_identifier=house_system,
        zodiac_type=zodiac_type,
        sidereal_mode=sidereal_mode,
        online=False,
        active_points=ACTIVE_POINTS,
    )
    return_data = ChartDataFactory.create_natal_chart_data(return_subject, **ASPECT_SETTINGS)

    if exclude_derived_points:
        return_data.aspects = drop_derived_aspects(return_data.aspects)

    result = {
        "status": "success",
        "chart_type": f"{return_type} Return",
        "subject_name": name,
        "return_year": return_year,
        "return_date": return_model.iso_formatted_local_datetime if hasattr(return_model, 'iso_formatted_local_datetime') else None,
        "applied_settings": build_applied_settings(
            house_system, zodiac_type, sidereal_mode, theme=theme, language=language, chart_style=chart_style
        ),
        "text": context_text(return_data, chart_type=f"{return_type} Return"),
    }
    if exclude_derived_points:
        result["applied_settings"]["exclude_derived_points"] = True
    report_polar_fallback(result, house_system, {"return": return_subject})
    report_ephemeris_omissions(result, {"return": return_subject})
    
    # Generate and save images if requested
    if output_format in ("images", "all"):
        drawer = ChartDrawer(
            chart_data=return_data,
            theme=theme,
            chart_language=language,
        )
        svg_string = get_svg_by_style(drawer, chart_style)
        
        image_paths = generate_and_save_images(
            svg_string=svg_string,
            chart_name=f"{return_type.lower()}_return_{name}",
            output_dir=output_dir,
        )
        result.update(image_paths)
    
    logger.info(f"{return_type} return chart generated")
    return result


@mcp.tool()
@handle_chart_errors
def generate_event_chart(
    event_name: str,
    year: int, month: int, day: int,
    hour: int, minute: int,
    lat: float, lng: float, tz_str: str,
    city: str = "", nation: str = "",
    theme: str = "classic",
    language: str = "EN",
    house_system: str = "P",
    zodiac_type: str = "Tropical",
    sidereal_mode: Optional[str] = None,
    exclude_derived_points: bool = False,
    output_format: OutputFormat = "all",
    output_dir: Optional[str] = None,
    chart_style: ChartStyle = "full",
) -> dict:
    """
    Generate an event chart for a specific moment in time (electional, horary, event).

    Response contains 'svg_path'/'png_path' (local file paths) when
    output_format includes images -- read the SVG file directly to embed it.

    Use this for analyzing the astrological conditions at any specific moment,
    such as the start of a business, a question asked, or an important event.

    Args:
        event_name: Name/description of the event
        year, month, day: Event date
        hour, minute: Event time
        lat, lng: Event location coordinates
        tz_str: Event timezone
        city, nation: Event city/nation (optional, chart labeling only)
        theme: Chart theme
        language: Chart language (default: EN)
        house_system: House system identifier
        zodiac_type: "Tropical" or "Sidereal" (requires sidereal_mode, e.g. 'LAHIRI' for Vedic)
        sidereal_mode: Ayanamsha, required if zodiac_type is "Sidereal"
        exclude_derived_points: Drop aspects that repeat others: any aspect to the
            Descendant, IC or South Node (each mirrors one to the Ascendant, MC or
            North Node) and any aspect between two angles. Default False.
        output_format: "text", "images", or "all"
        output_dir: Directory to save chart images (optional)
        chart_style: "full", "wheel_only", or "aspect_grid"

    Returns:
        dict: Event chart with status, applied_settings, and file paths
    """
    logger.info("Generating event chart")
    logger.debug(f"Event: {event_name}")

    validate_coordinates(lat, lng)
    validate_datetime_fields(year, month, day, hour, minute)
    validate_timezone(tz_str)
    theme = validate_theme(theme)
    language = validate_language(language)
    house_system = validate_house_system(house_system)
    chart_style = validate_chart_style(chart_style)
    zodiac_type = validate_zodiac_type(zodiac_type)
    sidereal_mode = validate_sidereal_mode(zodiac_type, sidereal_mode)
    city, nation = resolve_location(city, nation, lat, lng)

    # Create subject for the event moment
    event_subject = SubjectFactory.from_birth_data(
        name=event_name,
        year=year, month=month, day=day,
        hour=hour, minute=minute,
        lat=lat, lng=lng, tz_str=tz_str,
        city=city, nation=nation,
        houses_system_identifier=house_system,
        zodiac_type=zodiac_type,
        sidereal_mode=sidereal_mode,
        online=False,
        active_points=ACTIVE_POINTS,
    )

    chart_data = ChartDataFactory.create_natal_chart_data(event_subject, **ASPECT_SETTINGS)

    if exclude_derived_points:
        chart_data.aspects = drop_derived_aspects(chart_data.aspects)

    result = {
        "status": "success",
        "chart_type": "Event",
        "event_name": event_name,
        "applied_settings": build_applied_settings(
            house_system, zodiac_type, sidereal_mode, theme=theme, language=language, chart_style=chart_style
        ),
        "text": context_text(chart_data, chart_type="Event"),
    }
    if exclude_derived_points:
        result["applied_settings"]["exclude_derived_points"] = True
    report_polar_fallback(result, house_system, {"event": event_subject})
    report_ephemeris_omissions(result, {"event": event_subject})
    
    # Generate and save images if requested
    if output_format in ("images", "all"):
        drawer = ChartDrawer(
            chart_data=chart_data,
            theme=theme,
            chart_language=language,
        )
        svg_string = get_svg_by_style(drawer, chart_style)
        
        image_paths = generate_and_save_images(
            svg_string=svg_string,
            chart_name=f"event_{event_name}",
            output_dir=output_dir,
        )
        result.update(image_paths)
    
    logger.info("Event chart generated")
    return result


@mcp.tool()
@handle_chart_errors
def get_current_positions(
    lat: float,
    lng: float,
    tz_str: str,
    city: str = "",
    nation: str = "",
    language: str = "EN",
    house_system: str = "P",
    zodiac_type: str = "Tropical",
    sidereal_mode: Optional[str] = None,
) -> dict:
    """
    Get current planetary positions for a specific location.

    Returns a text description of current planetary positions without generating a chart image.
    Useful for quick lookups of where planets currently are.

    Args:
        lat: Latitude of location (positive=North, negative=South)
        lng: Longitude of location (positive=East, negative=West)
        tz_str: IANA timezone (e.g., "America/New_York")
        city, nation: Location city/nation (optional, chart labeling only)
        language: Output language (default: EN)
        house_system: House system identifier
        zodiac_type: "Tropical" or "Sidereal" (requires sidereal_mode, e.g. 'LAHIRI' for Vedic)
        sidereal_mode: Ayanamsha, required if zodiac_type is "Sidereal"

    Returns:
        Dictionary with current planetary positions as text
    """
    logger.info(f"Getting current positions for lat={lat}, lng={lng}")

    validate_coordinates(lat, lng)
    validate_timezone(tz_str)
    language = validate_language(language)
    house_system = validate_house_system(house_system)
    zodiac_type = validate_zodiac_type(zodiac_type)
    sidereal_mode = validate_sidereal_mode(zodiac_type, sidereal_mode)
    city, nation = resolve_location(city, nation, lat, lng)

    # Create subject for current time
    now = SubjectFactory.from_current_time(
        name="Current Positions",
        lat=lat, lng=lng, tz_str=tz_str,
        city=city, nation=nation,
        houses_system_identifier=house_system,
        zodiac_type=zodiac_type,
        sidereal_mode=sidereal_mode,
        online=False,
        active_points=ACTIVE_POINTS,
    )

    result = {
        "status": "success",
        "chart_type": "Current Positions",
        "timestamp": now.iso_formatted_local_datetime,
        "applied_settings": build_applied_settings(
            house_system, zodiac_type, sidereal_mode, language=language
        ),
        "text": context_text(now, data_tag="moment"),
    }
    report_polar_fallback(result, house_system, {"now": now})
    report_ephemeris_omissions(result, {"now": now})
    
    # Add lunar phase if available
    if now.lunar_phase:
        result["lunar_phase"] = {
            "phase_name": now.lunar_phase.moon_phase_name,
            "emoji": now.lunar_phase.moon_emoji,
        }
    
    logger.info("Current positions retrieved")
    return result


@mcp.tool()
@handle_chart_errors
def get_aspects(
    name: str,
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    lat: float,
    lng: float,
    tz_str: str,
    house_system: str = "P",
    zodiac_type: str = "Tropical",
    sidereal_mode: Optional[str] = None,
    exclude_derived_points: bool = False,
) -> dict:
    """
    Get detailed aspect list for a single chart without generating images.
    
    Returns all planetary aspects (conjunctions, trines, squares, oppositions, sextiles, etc.)
    with exact orb values. Useful for AI analysis of chart patterns.
    
    Args:
        name: Name of the chart subject
        year, month, day: Birth date
        hour, minute: Birth time
        lat, lng: Birth coordinates
        tz_str: IANA timezone
        house_system: House system identifier
        zodiac_type: "Tropical" or "Sidereal"
        sidereal_mode: Required if zodiac_type is "Sidereal" (e.g., "LAHIRI")
        exclude_derived_points: Drop aspects that repeat others: any aspect to the
            Descendant, IC or South Node (each mirrors one to the Ascendant, MC or
            North Node) and any aspect between two angles. Default False.
        
    Returns:
        dict: Contains:
        - aspects: List of aspects with planet names, type, and orb
        - aspect_count: Total count of aspects
    """
    logger.info("Getting aspects")
    logger.debug(f"Subject: {name}")

    validate_coordinates(lat, lng)
    validate_datetime_fields(year, month, day, hour, minute)
    validate_timezone(tz_str)
    house_system = validate_house_system(house_system)
    zodiac_type = validate_zodiac_type(zodiac_type)
    sidereal_mode = validate_sidereal_mode(zodiac_type, sidereal_mode)

    subject = SubjectFactory.from_birth_data(
        name=name,
        year=year, month=month, day=day,
        hour=hour, minute=minute,
        lat=lat, lng=lng, tz_str=tz_str,
        houses_system_identifier=house_system,
        zodiac_type=zodiac_type,
        sidereal_mode=sidereal_mode,
        online=False,
        active_points=ACTIVE_POINTS,
    )
    
    aspect_result = AspectsFactory.single_chart_aspects(subject, **ASPECT_SETTINGS)
    if exclude_derived_points:
        aspect_result.aspects = drop_derived_aspects(aspect_result.aspects)
    
    # Format aspects for AI consumption
    aspects_list = []
    for aspect in aspect_result.aspects:
        aspects_list.append({
            "planet1": aspect.p1_name,
            "planet2": aspect.p2_name,
            "aspect_type": aspect.aspect,
            "orb": round(aspect.orbit, 2),
            "aspect_degrees": aspect.aspect_degrees,
        })
    
    result = {
        "status": "success",
        "chart_type": "Aspects",
        "subject_name": name,
        "applied_settings": build_applied_settings(house_system, zodiac_type, sidereal_mode),
        "aspect_count": len(aspects_list),
        "aspects": aspects_list,
    }
    if exclude_derived_points:
        result["applied_settings"]["exclude_derived_points"] = True
    report_polar_fallback(result, house_system, {"subject": subject})
    report_ephemeris_omissions(result, {"subject": subject})
    
    logger.info(f"Found {len(aspects_list)} aspects")
    return result


@mcp.tool()
@handle_chart_errors
def get_synastry_aspects(
    name1: str,
    year1: int, month1: int, day1: int,
    hour1: int, minute1: int,
    lat1: float, lng1: float, tz_str1: str,
    name2: str,
    year2: int, month2: int, day2: int,
    hour2: int, minute2: int,
    lat2: float, lng2: float, tz_str2: str,
    house_system: str = "P",
    zodiac_type: str = "Tropical",
    sidereal_mode: Optional[str] = None,
    exclude_derived_points: bool = False,
) -> dict:
    """
    Get aspects between two charts (synastry aspects) without generating images.

    Returns all inter-chart aspects showing how planets in one chart aspect planets
    in the other. Useful for relationship compatibility analysis.

    Args:
        name1: Name of first person
        year1, month1, day1: Birth date of first person
        hour1, minute1: Birth time of first person
        lat1, lng1: Birth coordinates of first person
        tz_str1: Timezone of first person's birth
        name2: Name of second person
        year2, month2, day2: Birth date of second person
        hour2, minute2: Birth time of second person
        lat2, lng2: Birth coordinates of second person
        tz_str2: Timezone of second person's birth
        house_system: House system identifier
        zodiac_type: "Tropical" or "Sidereal" (requires sidereal_mode, e.g. 'LAHIRI' for Vedic)
        sidereal_mode: Ayanamsha, required if zodiac_type is "Sidereal"
        exclude_derived_points: Drop aspects that repeat others: any aspect to the
            Descendant, IC or South Node (each mirrors one to the Ascendant, MC or
            North Node) and any aspect between two angles. Default False.

    Returns:
        dict: Contains:
        - aspects: List of inter-chart aspects
        - aspect_count: Total count of aspects
    """
    logger.info("Getting synastry aspects")
    logger.debug(f"Subjects: {name1}, {name2}")

    validate_coordinates(lat1, lng1, label="Person 1")
    validate_datetime_fields(year1, month1, day1, hour1, minute1, label="Person 1")
    validate_timezone(tz_str1, label="Person 1")
    validate_coordinates(lat2, lng2, label="Person 2")
    validate_datetime_fields(year2, month2, day2, hour2, minute2, label="Person 2")
    validate_timezone(tz_str2, label="Person 2")
    house_system = validate_house_system(house_system)
    zodiac_type = validate_zodiac_type(zodiac_type)
    sidereal_mode = validate_sidereal_mode(zodiac_type, sidereal_mode)

    person1 = SubjectFactory.from_birth_data(
        name=name1, year=year1, month=month1, day=day1,
        hour=hour1, minute=minute1,
        lat=lat1, lng=lng1, tz_str=tz_str1,
        houses_system_identifier=house_system,
        zodiac_type=zodiac_type,
        sidereal_mode=sidereal_mode,
        online=False,
        active_points=ACTIVE_POINTS,
    )

    person2 = SubjectFactory.from_birth_data(
        name=name2, year=year2, month=month2, day=day2,
        hour=hour2, minute=minute2,
        lat=lat2, lng=lng2, tz_str=tz_str2,
        houses_system_identifier=house_system,
        zodiac_type=zodiac_type,
        sidereal_mode=sidereal_mode,
        online=False,
        active_points=ACTIVE_POINTS,
    )
    
    aspect_result = AspectsFactory.dual_chart_aspects(person1, person2, **ASPECT_SETTINGS)
    if exclude_derived_points:
        aspect_result.aspects = drop_derived_aspects(aspect_result.aspects)
    
    # Format aspects for AI consumption
    aspects_list = []
    for aspect in aspect_result.aspects:
        aspects_list.append({
            "planet1": f"{name1}:{aspect.p1_name}",
            "planet2": f"{name2}:{aspect.p2_name}",
            "aspect_type": aspect.aspect,
            "orb": round(aspect.orbit, 2),
            "aspect_degrees": aspect.aspect_degrees,
        })
    
    result = {
        "status": "success",
        "chart_type": "Synastry Aspects",
        "subjects": [name1, name2],
        "applied_settings": build_applied_settings(house_system, zodiac_type, sidereal_mode),
        "aspect_count": len(aspects_list),
        "aspects": aspects_list,
    }
    if exclude_derived_points:
        result["applied_settings"]["exclude_derived_points"] = True
    report_polar_fallback(result, house_system, {"person1": person1, "person2": person2})
    report_ephemeris_omissions(result, {"person1": person1, "person2": person2})
    
    logger.info(f"Found {len(aspects_list)} synastry aspects")
    return result


@mcp.tool()
@handle_chart_errors
def get_chart_patterns(
    name: str,
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    lat: float,
    lng: float,
    tz_str: str,
    house_system: str = "P",
    zodiac_type: str = "Tropical",
    sidereal_mode: Optional[str] = None,
    exclude_derived_points: bool = False,
) -> dict:
    """
    Detect chart patterns (stelliums, T-squares, grand trines, grand crosses,
    yods, kites) and element/mode balance for a single chart, without images.

    Detection runs over the ten classical-to-modern planets (Sun through
    Pluto) using the aspects kerykeion found with its own orb policy, except
    quincunxes (for yods), which are computed from longitudes with a 3-degree
    orb because kerykeion's single-chart aspect set omits them. Each pattern
    carries a neutral, growth-oriented one-line note.

    Args:
        name: Name of the chart subject
        year, month, day: Birth date
        hour, minute: Birth time
        lat, lng: Birth coordinates
        tz_str: IANA timezone
        house_system: House system identifier
        zodiac_type: "Tropical" or "Sidereal" (requires sidereal_mode, e.g. 'LAHIRI' for Vedic)
        sidereal_mode: Ayanamsha, required if zodiac_type is "Sidereal"
        exclude_derived_points: Drop aspects that repeat others: any aspect to the
            Descendant, IC or South Node (each mirrors one to the Ascendant, MC or
            North Node) and any aspect between two angles. Default False.

    Returns:
        dict: Contains:
        - patterns: List of detected patterns with type, planets, and note
        - element_balance / mode_balance: counts with missing categories flagged
    """
    logger.info("Detecting chart patterns")
    logger.debug(f"Subject: {name}")

    validate_coordinates(lat, lng)
    validate_datetime_fields(year, month, day, hour, minute)
    validate_timezone(tz_str)
    house_system = validate_house_system(house_system)
    zodiac_type = validate_zodiac_type(zodiac_type)
    sidereal_mode = validate_sidereal_mode(zodiac_type, sidereal_mode)

    subject = SubjectFactory.from_birth_data(
        name=name,
        year=year, month=month, day=day,
        hour=hour, minute=minute,
        lat=lat, lng=lng, tz_str=tz_str,
        houses_system_identifier=house_system,
        zodiac_type=zodiac_type,
        sidereal_mode=sidereal_mode,
        online=False,
        active_points=ACTIVE_POINTS,
    )

    aspect_result = AspectsFactory.single_chart_aspects(subject, **ASPECT_SETTINGS)
    if exclude_derived_points:
        aspect_result.aspects = drop_derived_aspects(aspect_result.aspects)
    aspects = [
        {"p1": a.p1_name, "p2": a.p2_name, "type": a.aspect}
        for a in aspect_result.aspects
    ]
    planets = {}
    for planet_name in PATTERN_PLANETS:
        point = getattr(subject, planet_name.lower())
        planets[planet_name] = {
            "sign": point.sign,
            "element": point.element,
            "mode": point.quality,
            "abs_pos": point.abs_pos,
        }

    patterns = detect_patterns(planets, aspects)

    result = {
        "status": "success",
        "chart_type": "Chart Patterns",
        "subject_name": name,
        "applied_settings": build_applied_settings(house_system, zodiac_type, sidereal_mode),
        "pattern_count": len(patterns),
        "patterns": patterns,
        "element_balance": element_balance(planets),
        "mode_balance": mode_balance(planets),
    }
    if exclude_derived_points:
        result["applied_settings"]["exclude_derived_points"] = True
    report_polar_fallback(result, house_system, {"subject": subject})
    report_ephemeris_omissions(result, {"subject": subject})

    logger.info(f"Found {len(patterns)} patterns")
    return result


# Tools in their own modules register on `mcp` when imported.
from . import sky, techniques  # noqa: E402,F401


# =============================================================================
# Server Entry Point
# =============================================================================

def warm_up() -> None:
    """
    Cast one chart so kerykeion's lazy imports happen before serving.

    kerykeion imports libephemeris's compiled core the first time a subject
    is built. On Windows, loading a native extension blocks while the stdio transport's reader thread has a
    read pending on stdin, so a tool call that triggered it froze the whole
    event loop until the client sent another message: a batch of calls from
    Claude Desktop then timed out together. Done here, nothing is reading yet.
    """
    subject = SubjectFactory.from_birth_data(
        name="warm-up", year=2000, month=1, day=1, hour=12, minute=0,
        lat=51.5, lng=0.0, tz_str="UTC", online=False, active_points=ACTIVE_POINTS,
    )
    to_context(ChartDataFactory.create_natal_chart_data(subject, **ASPECT_SETTINGS))


def main():
    """Start the MCP server."""
    import argparse

    parser = argparse.ArgumentParser(description="Kerykeion MCP Server")
    parser.add_argument("--sse", action="store_true", help="Serve legacy HTTP+SSE transport (deprecated)")
    parser.add_argument("--http", action="store_true", help="Serve Streamable HTTP transport")
    parser.add_argument("--host", default="127.0.0.1", help="Host to bind HTTP transports to (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="Port to bind HTTP transports to (default: 8000)")
    args = parser.parse_args()

    from kerykeion.ephemeris_backend.backend import EPHE_DATA_PATH

    from . import __version__

    logger.info(
        f"Starting Kerykeion MCP Server v{__version__} "
        f"(imports and engine check took {_IMPORTED - _STARTED:.2f}s)")
    logger.info(f"Ephemeris: {engine.BACKEND}, data files in {EPHE_DATA_PATH}")
    logger.info(f"PNG conversion available: {HAS_CAIROSVG}")
    warm_start = time.perf_counter()
    warm_up()
    logger.info(f"Warm-up done in {time.perf_counter() - warm_start:.2f}s")

    if args.host not in ("127.0.0.1", "localhost", "::1"):
        logger.warning(
            f"Binding to non-loopback host {args.host} exposes this server -- which "
            "accepts birth data (PII) and writes files -- to your network. Only do "
            "this on a trusted network, and prefer a tunnel over a public bind."
        )

    if args.sse:
        # Legacy HTTP+SSE transport, deprecated by the MCP spec (2025-03-26)
        # in favor of Streamable HTTP. Kept for backward compatibility.
        import uvicorn
        logger.warning("--sse uses the deprecated HTTP+SSE transport; prefer --http (Streamable HTTP)")
        logger.info(f"Running with HTTP+SSE transport on http://{args.host}:{args.port}")
        logger.info(f"SSE endpoint: http://{args.host}:{args.port}/sse")
        uvicorn.run(mcp.sse_app(), host=args.host, port=args.port)
    elif args.http:
        import uvicorn
        logger.info(f"Running with Streamable HTTP transport on http://{args.host}:{args.port}")
        uvicorn.run(mcp.streamable_http_app(), host=args.host, port=args.port)
    else:
        # Default: stdio transport for Claude Desktop
        logger.info(f"Ready after {time.perf_counter() - _STARTED:.2f}s: serving stdio (use --http for HTTP mode)")
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
