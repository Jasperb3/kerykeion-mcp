"""
Natal-based techniques: time lords, directions, chart analysis and location.

Each tool casts the birth chart the way generate_natal_chart does
(natal_subject: the 5.x points, the angles without motion, offline) and hands
it to one of kerykeion's factories. `data` is the factory's model, compacted
(payload.compact) and trimmed to what a reading uses; `text` is kerykeion's
own to_context output where kerykeion has one for the model.
"""

import logging
import math
from datetime import date, datetime, timedelta, timezone
from typing import Literal, Optional

from kerykeion import (
    AstroCartographyFactory,
    DominantsFactory,
    FirdariaFactory,
    FixedStarDiscoveryFactory,
    HoraryIndicatorsFactory,
    MidpointFactory,
    MutualReceptionsFactory,
    PlanetaryPhenomenaFactory,
    PrimaryDirectionsFactory,
    ProfectionsFactory,
    SecondaryProgressionFactory,
    SolarArcFactory,
    ZodiacalReleasingFactory,
    to_context,
)

from .payload import compact
from .server import (
    ACTIVE_POINTS,
    SubjectFactory,
    build_applied_settings,
    handle_chart_errors,
    mcp,
    natal_subject,
    report_ephemeris_omissions,
    report_polar_fallback,
    resolve_location,
    single_chart_response,
)
from .validation import (
    ChartInputError,
    validate_chart_style,
    validate_coordinates,
    validate_date,
    validate_language,
    validate_theme,
    validate_timezone,
)

logger = logging.getLogger(__name__)

YEAR_DAYS = 365.2422
# Primary directions: about 60 perfect per decade, so 30 years is ~16 KB.
MAX_DIRECTION_YEARS = 30


def _choice(value, valid, field: str):
    if value not in valid:
        raise ChartInputError(f"Unknown {field} '{value}'.", hint=f"Valid values are: {', '.join(valid)}")
    return value


def _target_date(target_date: Optional[str]) -> date:
    """The target date as given, or today (UTC)."""
    if target_date is None:
        return datetime.now(timezone.utc).date()
    return validate_date(target_date, "target_date")


def _response(subject, house_system, zodiac_type, sidereal_mode, extra_settings: dict, **fields) -> dict:
    """A success response for one natal subject, with its fallbacks and omissions reported."""
    settings = build_applied_settings(house_system, zodiac_type, sidereal_mode)
    settings.update(extra_settings)
    result = {"status": "success", "subject_name": subject.name, "applied_settings": settings, **fields}
    report_polar_fallback(result, house_system, {"natal": subject})
    report_ephemeris_omissions(result, {"natal": subject})
    return result


# =============================================================================
# Time lords
# =============================================================================

TimeLordTechnique = Literal["profections", "firdaria", "zodiacal_releasing"]
TIME_LORD_TECHNIQUES = ("profections", "firdaria", "zodiacal_releasing")


def _without(record: dict, key: str) -> dict:
    return {k: v for k, v in record.items() if k != key}


def _releasing(model: dict) -> dict:
    """
    Zodiacal releasing with only the current branch expanded: every level 1
    period, the level 2 periods of the current one, and the current path
    (one period per level) without their nested subperiods.
    """
    path = model.get("current_path") or []
    current_l1 = path[0] if path else None
    periods = []
    for period in model["periods"]:
        if current_l1 and (period["start"], period["sign"]) == (current_l1["start"], current_l1["sign"]):
            period = {**period, "subperiods": [_without(sub, "subperiods") for sub in period.get("subperiods", [])]}
            if not period["subperiods"]:
                del period["subperiods"]
            periods.append(period)
        else:
            periods.append(_without(period, "subperiods"))
    return {**model, "periods": periods, "current_path": [_without(p, "subperiods") for p in path]}


@mcp.tool()
@handle_chart_errors
def get_time_lords(
    technique: TimeLordTechnique,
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
    target_date: Optional[str] = None,
    lot: Literal["fortune", "spirit"] = "fortune",
    levels: int = 2,
    years_before: int = 3,
    years_after: int = 4,
    house_system: str = "P",
    zodiac_type: str = "Tropical",
    sidereal_mode: Optional[str] = None,
) -> dict:
    """
    Hellenistic and Persian time-lord periods for a birth chart: which planet
    "rules" a year or a chapter of life at a target date. The immanuel server
    has no time lords; use this for "what is my year about?" questions,
    together with transits.

    Args:
        technique:
            "profections" - annual profections: each year of life activates the
                next house (whole sign from the Ascendant) and its lord
            "firdaria" - Persian planetary periods (day and night births differ)
                with their sub-periods
            "zodiacal_releasing" - Valens' releasing from a lot, by sign periods;
                peaks (angular to the lot) and loosing of the bond are flagged
        name, year, month, day, hour, minute, lat, lng, tz_str: Birth data
            (hour 0-23; lat positive=North, lng positive=East; IANA timezone)
        city, nation: Birth place labels (optional, not used in calculation)
        target_date: Date to report the current period for, YYYY-MM-DD (default today)
        lot: Zodiacal releasing lot: "fortune" (body, health, circumstances) or
            "spirit" (career, action, purpose)
        levels: Zodiacal releasing depth, 1-4 (default 2)
        years_before, years_after: Profection years listed around the target (0-20)
        house_system, zodiac_type, sidereal_mode: As for generate_natal_chart

    Returns:
        dict: status, applied_settings, data (current period first-class:
        profections.current, firdaria.current/current_sub, releasing.current_path)
    """
    _choice(technique, TIME_LORD_TECHNIQUES, "technique")
    _choice(lot, ("fortune", "spirit"), "lot")
    if not 1 <= levels <= 4:
        raise ChartInputError(f"levels {levels} is outside 1-4.", hint="Zodiacal releasing goes 1 to 4 levels deep.")
    for field, value in (("years_before", years_before), ("years_after", years_after)):
        if not 0 <= value <= 20:
            raise ChartInputError(f"{field} {value} is outside 0-20.")
    target = _target_date(target_date)
    subject, house_system, zodiac_type, sidereal_mode = natal_subject(
        name, year, month, day, hour, minute, lat, lng, tz_str, city, nation,
        house_system, zodiac_type, sidereal_mode)
    logger.info(f"Time lords: {technique}")

    settings = {"technique": technique, "target_date": target.isoformat()}
    if technique == "profections":
        data = compact(ProfectionsFactory.from_subject(
            subject, target_date=target.isoformat(), years_before=years_before, years_after=years_after))
        settings.update(years_before=years_before, years_after=years_after)
    elif technique == "firdaria":
        data = compact(FirdariaFactory.from_subject(subject, target_date=target.isoformat()))
        data["periods"] = [_without(period, "sub_periods") for period in data["periods"]]
    else:
        data = _releasing(compact(ZodiacalReleasingFactory.from_subject(
            subject, lot=lot, levels=levels, target_date=target.isoformat())))
        settings.update(lot=lot, levels=levels)
    return _response(subject, house_system, zodiac_type, sidereal_mode, settings, data=data)


# =============================================================================
# Directions
# =============================================================================

DirectionTechnique = Literal["solar_arc", "primary_directions", "secondary_progressions"]
DIRECTION_TECHNIQUES = ("solar_arc", "primary_directions", "secondary_progressions")


def _primary_directions(subject, target: date, rate_key: str, from_age, to_age) -> tuple[dict, float, float]:
    birth = datetime.fromisoformat(subject.iso_formatted_utc_datetime)
    age = (datetime(target.year, target.month, target.day, tzinfo=timezone.utc) - birth).days / YEAR_DAYS
    from_age = max(0.0, age - 1) if from_age is None else from_age
    to_age = age + 5 if to_age is None else to_age
    if not 0 <= from_age < to_age <= 120:
        raise ChartInputError(
            f"from_age {from_age:g} and to_age {to_age:g} must satisfy 0 <= from_age < to_age <= 120.",
            hint="Leave both out for one year before the target date to five after.")
    if to_age - from_age > MAX_DIRECTION_YEARS:
        raise ChartInputError(
            f"A primary directions window covers at most {MAX_DIRECTION_YEARS} years; "
            f"{from_age:g} to {to_age:g} is {to_age - from_age:g}.",
            hint="Split the lifetime into several calls (about 60 directions perfect per decade).")
    directions = []
    for direction in PrimaryDirectionsFactory.compute(subject, max_years=to_age, rate_key=rate_key):
        if direction.direction_years >= from_age:
            record = compact(direction)
            record["date"] = (birth + timedelta(days=direction.direction_years * YEAR_DAYS)).date().isoformat()
            directions.append(record)
    return {"directions": directions}, from_age, to_age


@mcp.tool()
@handle_chart_errors
def get_directions(
    technique: DirectionTechnique,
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
    target_date: Optional[str] = None,
    orb: float = 1.0,
    rate_key: Literal["ptolemy", "naibod"] = "ptolemy",
    from_age: Optional[float] = None,
    to_age: Optional[float] = None,
    house_system: str = "P",
    zodiac_type: str = "Tropical",
    sidereal_mode: Optional[str] = None,
) -> dict:
    """
    Directed and progressed charts: where the natal points have moved by a
    target date and which natal points they now aspect. The immanuel server
    has progressions but no solar arc or primary directions.

    Args:
        technique:
            "solar_arc" - every point moved by the progressed Sun's arc
                (about 1 degree a year); directed-to-natal aspects within `orb`
            "secondary_progressions" - a day after birth for each year of life;
                progressed points and progressed-to-natal aspects within `orb`
            "primary_directions" - the diurnal rotation (Placidian semi-arc),
                arcs converted to years with `rate_key`; lists each direction
                perfecting between from_age and to_age, with its date
        name, year, month, day, hour, minute, lat, lng, tz_str: Birth data
        city, nation: Birth place labels (optional)
        target_date: YYYY-MM-DD (default today); for primary directions it sets
            the default age window
        orb: Aspect orb in degrees for solar arc and progressions, 0-5 (default 1)
        rate_key: Primary directions: "ptolemy" (1 degree = 1 year) or "naibod"
        from_age, to_age: Primary directions window in years of age, at most
            30 years wide (default: one year before the target date to five after)
        house_system, zodiac_type, sidereal_mode: As for generate_natal_chart

    Returns:
        dict: status, applied_settings, data, and text (solar arc only:
        kerykeion's own summary)
    """
    _choice(technique, DIRECTION_TECHNIQUES, "technique")
    _choice(rate_key, ("ptolemy", "naibod"), "rate_key")
    if not 0 < orb <= 5:
        raise ChartInputError(f"orb {orb:g} is outside 0-5 degrees.", hint="Directions are usually read within 1 degree.")
    target = _target_date(target_date)
    subject, house_system, zodiac_type, sidereal_mode = natal_subject(
        name, year, month, day, hour, minute, lat, lng, tz_str, city, nation,
        house_system, zodiac_type, sidereal_mode)
    target_iso = f"{target.isoformat()}T00:00:00Z"
    logger.info(f"Directions: {technique}")

    settings = {"technique": technique, "target_date": target.isoformat()}
    fields = {}
    if technique == "solar_arc":
        model = SolarArcFactory.compute(
            subject, target_iso_utc_datetime=target_iso, active_points=ACTIVE_POINTS, aspect_orb=orb)
        fields["data"] = compact(model)
        fields["text"] = to_context(model)
        settings["orb"] = orb
    elif technique == "secondary_progressions":
        model = SecondaryProgressionFactory.compute_full(
            subject, target_iso_utc_datetime=target_iso, active_points=ACTIVE_POINTS, aspect_orb=orb)
        fields["data"] = compact({
            "target_datetime": model.target_iso_utc_datetime,
            "ephemeris_datetime": model.ephemeris_iso_utc_datetime,
            "progressed_points": model.progressed_points,
            "progressed_to_natal_aspects": model.progressed_to_natal_aspects,
        })
        settings["orb"] = orb
    else:
        fields["data"], from_age, to_age = _primary_directions(subject, target, rate_key, from_age, to_age)
        settings.update(rate_key=rate_key, from_age=round(from_age, 2), to_age=round(to_age, 2))
    return _response(subject, house_system, zodiac_type, sidereal_mode, settings, **fields)


# =============================================================================
# Chart analysis
# =============================================================================

ANALYSES = ("dominants", "receptions", "midpoints", "fixed_stars", "horary", "phenomena")
DEFAULT_ANALYSES = ["dominants", "receptions", "midpoints", "fixed_stars"]
DOMINANT_METHODS = ("modern", "almuten_figuris", "elemental")
# Midpoint work (Ebertin, Uranian) reads the 8th-harmonic aspects.
MIDPOINT_ASPECTS = ["conjunction", "opposition", "square", "semi-square", "sesquiquadrate"]
STAR_FIELDS = ("name", "sign", "position", "house", "magnitude", "near_point", "aspect", "orb")


@mcp.tool()
@handle_chart_errors
def analyze_chart(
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
    analyses: Optional[list[str]] = None,
    dominants_method: str = "modern",
    midpoint_orb: float = 1.0,
    star_orb: float = 1.0,
    house_system: str = "P",
    zodiac_type: str = "Tropical",
    sidereal_mode: Optional[str] = None,
) -> dict:
    """
    Structural analyses of one chart, beyond the wheel: what dominates it,
    which planets receive each other, the occupied midpoints, prominent
    fixed stars, and (for a chart cast at the moment of a question) the
    traditional horary indicators.

    Args:
        name, year, month, day, hour, minute, lat, lng, tz_str: Birth (or
            question/event) data
        city, nation: Place labels (optional)
        analyses: Any of:
            "dominants" - planet, sign, element, quality and house scores
            "receptions" - mutual receptions by domicile and exaltation
            "midpoints" - planetary midpoints a natal point aspects within midpoint_orb,
                by the 8th-harmonic aspects (conjunction, opposition, square,
                semi-square, sesquiquadrate) as in Ebertin's midpoint work
            "fixed_stars" - bright stars conjunct or opposite a chart point within star_orb
            "horary" - querent and quesited significators and the classic
                considerations before judgement (cast the chart for the question)
            "phenomena" - phase angle, elongation and magnitude of each planet
            Default: dominants, receptions, midpoints, fixed_stars
        dominants_method: "modern", "almuten_figuris" or "elemental"
        midpoint_orb: Degrees, 0-3 (default 1)
        star_orb: Degrees, 0-3 (default 1)
        house_system, zodiac_type, sidereal_mode: As for generate_natal_chart

    Returns:
        dict: status, applied_settings, and one key per analysis requested
    """
    analyses = list(analyses or DEFAULT_ANALYSES)
    for analysis in analyses:
        _choice(analysis, ANALYSES, "analysis")
    _choice(dominants_method, DOMINANT_METHODS, "dominants_method")
    for field, value in (("midpoint_orb", midpoint_orb), ("star_orb", star_orb)):
        if not 0 < value <= 3:
            raise ChartInputError(f"{field} {value:g} is outside 0-3 degrees.")
    subject, house_system, zodiac_type, sidereal_mode = natal_subject(
        name, year, month, day, hour, minute, lat, lng, tz_str, city, nation,
        house_system, zodiac_type, sidereal_mode)
    logger.info(f"Analyses: {', '.join(analyses)}")

    fields = {}
    settings = {"analyses": analyses}
    if "dominants" in analyses:
        fields["dominants"] = compact(DominantsFactory.from_subject(subject, strategy=dominants_method))
        settings["dominants_method"] = dominants_method
    if "receptions" in analyses:
        fields["receptions"] = compact(MutualReceptionsFactory.from_subject(subject))
    if "midpoints" in analyses:
        midpoints = compact(MidpointFactory.compute(subject, aspect_orb=midpoint_orb, aspects=MIDPOINT_ASPECTS))
        fields["midpoints"] = [
            {k: m[k] for k in ("point_a", "point_b", "midpoint_sign", "midpoint_position", "aspects_to_midpoint")}
            for m in midpoints if m.get("aspects_to_midpoint")
        ]
        settings["midpoint_orb"] = midpoint_orb
    if "fixed_stars" in analyses:
        stars = compact(FixedStarDiscoveryFactory.find_prominent_stars(subject, orb=star_orb))
        fields["fixed_stars"] = {
            "stars": [{k: star[k] for k in STAR_FIELDS if k in star} for star in stars],
            "note": ("Stars come from the Swiss Ephemeris catalogue (sefstars.txt); "
                     "stars it knows only by Bayer designation are not searched."),
        }
        settings["star_orb"] = star_orb
    if "horary" in analyses:
        fields["horary"] = compact(HoraryIndicatorsFactory.from_subject(subject))
    if "phenomena" in analyses:
        fields["phenomena"] = compact(PlanetaryPhenomenaFactory.from_subject(subject))
    return _response(subject, house_system, zodiac_type, sidereal_mode, settings, **fields)


# =============================================================================
# Location
# =============================================================================

EARTH_RADIUS_KM = 6371.0
# Latitudes at which an Ascendant/Descendant line's longitude is reported.
SAMPLE_LATITUDES = (-60, -45, -30, -15, 0, 15, 30, 45, 60)
# kerykeion's lines stop here: the Ascendant is undefined at the poles.
ACG_LATITUDE_LIMIT = 66


def _distance_km(lat1, lng1, lat2, lng2) -> float:
    """Great-circle (haversine) distance."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def _line_distance_km(points, lat, lng) -> float:
    """Shortest distance from a place to a line sampled every half degree of latitude."""
    best = math.inf
    for a, b in zip(points, points[1:]):
        steps = 1 if abs(b.longitude - a.longitude) > 180 else 10  # don't interpolate across the date line
        for i in range(steps + 1):
            t = i / steps
            best = min(best, _distance_km(lat, lng, a.latitude + t * (b.latitude - a.latitude),
                                          a.longitude + t * (b.longitude - a.longitude)))
    return best


def _line_summary(line) -> dict:
    summary = {"planet": line.planet, "line_type": line.line_type}
    if line.line_type in ("MC", "IC"):
        summary["longitude"] = round(line.points[0].longitude, 4)  # a meridian: the same at every latitude
    else:
        by_lat = {round(p.latitude, 1): p.longitude for p in line.points}
        summary["longitude_at_latitude"] = {
            str(lat): round(by_lat[lat], 2) for lat in SAMPLE_LATITUDES if lat in by_lat}
    return summary


@mcp.tool()
@handle_chart_errors
def get_astrocartography(
    name: str,
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    lat: float,
    lng: float,
    tz_str: str,
    planets: Optional[list[str]] = None,
    locations: Optional[list[dict]] = None,
    max_distance_km: float = 800,
) -> dict:
    """
    Astrocartography (A*C*G): where on Earth each planet was rising (ASC),
    setting (DSC), culminating (MC) or anti-culminating (IC) at the birth
    moment. Give `locations` to ask which lines pass near particular places
    (cities being considered for a move or trip); follow up with
    generate_relocated_chart for the full chart at a place.

    Args:
        name, year, month, day, hour, minute, lat, lng, tz_str: Birth data
        planets: Limit to these planets (default Sun to Pluto)
        locations: Places to check, e.g. [{"name": "Lisbon", "lat": 38.72, "lng": -9.14}]
        max_distance_km: Report lines within this distance of each location
            (default 800 km; 0-5000)

    Returns:
        dict: status, applied_settings, lines (MC/IC: their longitude; ASC/DSC:
        their longitude at latitudes 60S to 60N), and with locations, each
        location's nearby_lines sorted by distance_km
    """
    if not 0 < max_distance_km <= 5000:
        raise ChartInputError(f"max_distance_km {max_distance_km:g} is outside 0-5000.")
    places = []
    for place in locations or []:
        try:
            place_lat, place_lng = float(place["lat"]), float(place["lng"])
        except (KeyError, TypeError, ValueError) as e:
            raise ChartInputError(f"Location {place!r} needs numeric lat and lng.",
                                  hint='e.g. {"name": "Lisbon", "lat": 38.72, "lng": -9.14}') from e
        label = str(place.get("name") or f"{place_lat:g}, {place_lng:g}")
        validate_coordinates(place_lat, place_lng, label=label)
        places.append((label, place_lat, place_lng))
    subject, *_ = natal_subject(name, year, month, day, hour, minute, lat, lng, tz_str)
    logger.info("Astrocartography")

    lines = AstroCartographyFactory.compute(subject, step=0.5, planets=planets)
    result = {
        "status": "success",
        "subject_name": name,
        "applied_settings": {
            "planets": planets or sorted({line.planet for line in lines}),
            "max_distance_km": max_distance_km,
            "line_latitudes": [-ACG_LATITUDE_LIMIT, ACG_LATITUDE_LIMIT],
        },
        "lines": [_line_summary(line) for line in lines],
    }
    if places:
        result["locations"] = []
        for label, place_lat, place_lng in places:
            nearby = []
            for line in lines:
                distance = _line_distance_km(line.points, place_lat, place_lng)
                if distance <= max_distance_km:
                    nearby.append({"planet": line.planet, "line_type": line.line_type,
                                   "distance_km": round(distance)})
            result["locations"].append({"name": label, "lat": place_lat, "lng": place_lng,
                                        "nearby_lines": sorted(nearby, key=lambda n: n["distance_km"])})
        beyond = [label for label, place_lat, _ in places if abs(place_lat) > ACG_LATITUDE_LIMIT]
        if beyond:
            result["warnings"] = [
                f"{', '.join(beyond)} lies beyond {ACG_LATITUDE_LIMIT} degrees of latitude, where the "
                "Ascendant and Descendant lines are not drawn; only MC and IC distances there are complete."]
    return result


@mcp.tool()
@handle_chart_errors
def generate_relocated_chart(
    name: str,
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    lat: float,
    lng: float,
    tz_str: str,
    new_lat: float,
    new_lng: float,
    new_tz_str: str,
    city: str = "",
    nation: str = "",
    new_city: str = "",
    new_nation: str = "",
    theme: str = "classic",
    language: str = "EN",
    house_system: str = "P",
    zodiac_type: str = "Tropical",
    sidereal_mode: Optional[str] = None,
    exclude_derived_points: bool = False,
    output_format: Literal["text", "images", "all"] = "all",
    output_dir: Optional[str] = None,
    chart_style: Literal["full", "wheel_only", "aspect_grid"] = "full",
) -> dict:
    """
    A relocated chart: the birth moment cast for another place. The planets'
    signs and aspects stay the same; the Ascendant, MC and houses (and so
    the houses each planet falls in) change. Use it for "how would my chart
    work in <city>?", with get_astrocartography for which places to look at.

    Args:
        name, year, month, day, hour, minute, lat, lng, tz_str: Birth data
            (time and timezone of the birth place)
        new_lat, new_lng: Place to relocate to
        new_tz_str: IANA timezone of that place (the chart's local times use it)
        city, nation: Birth place labels (optional)
        new_city, new_nation: Labels for the new place (optional)
        theme, language, house_system, zodiac_type, sidereal_mode,
        exclude_derived_points, output_format, output_dir, chart_style:
            As for generate_natal_chart

    Returns:
        dict: as generate_natal_chart, chart_type "Relocated", plus relocated_to
    """
    theme = validate_theme(theme)
    language = validate_language(language)
    chart_style = validate_chart_style(chart_style)
    natal, house_system, zodiac_type, sidereal_mode = natal_subject(
        name, year, month, day, hour, minute, lat, lng, tz_str, city, nation,
        house_system, zodiac_type, sidereal_mode)
    validate_coordinates(new_lat, new_lng, label="new location")
    validate_timezone(new_tz_str, label="new location")
    label_city, label_nation = resolve_location(new_city, new_nation, new_lat, new_lng)
    logger.info("Generating relocated chart")

    relocated = SubjectFactory.from_iso_utc_time(
        name=name,
        iso_utc_time=natal.iso_formatted_utc_datetime,
        city=label_city, nation=label_nation,
        tz_str=new_tz_str, lat=new_lat, lng=new_lng,
        online=False,
        houses_system_identifier=house_system,
        zodiac_type=zodiac_type,
        sidereal_mode=sidereal_mode,
        active_points=ACTIVE_POINTS,
    )
    result = single_chart_response(
        relocated, "Relocated", house_system, zodiac_type, sidereal_mode, theme, language,
        chart_style, exclude_derived_points, output_format, output_dir)
    result["relocated_to"] = {"lat": new_lat, "lng": new_lng, "tz_str": new_tz_str,
                              "city": new_city, "nation": new_nation}
    return result
