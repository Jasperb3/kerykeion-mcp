"""
Natal-based techniques: time lords, directions, chart analysis, location.

birth_rome (15 June 1990, 14:30 CEST, Rome) is a day birth with a Libra
Ascendant; target dates are fixed so the values don't drift with "today".
"""

import pytest

from kerykeion_mcp.techniques import (
    analyze_chart,
    generate_relocated_chart,
    get_astrocartography,
    get_directions,
    get_time_lords,
)

TARGET = "2026-12-03"


def ok(result):
    assert result["status"] == "success", result
    return result


# --- time lords ---------------------------------------------------------------

def test_profections_at_36_activate_the_first_house(birth_rome):
    result = ok(get_time_lords(technique="profections", target_date=TARGET, **birth_rome))
    current = result["data"]["current"]
    assert current["age"] == 36
    assert current["house"] == 36 % 12 + 1
    assert current["sign"] == "Lib" and current["lord"] == "Venus"
    assert result["applied_settings"]["technique"] == "profections"
    assert result["applied_settings"]["target_date"] == TARGET


def test_firdaria_of_a_day_birth_starts_with_the_sun(birth_rome):
    result = ok(get_time_lords(technique="firdaria", target_date=TARGET, **birth_rome))
    data = result["data"]
    assert data["is_diurnal"] is True
    assert data["periods"][0]["lord"] == "Sun"
    assert data["current"]["lord"] == "Moon"
    assert data["current_sub"]["lord"] == "Sun"
    assert all("sub_periods" not in period for period in data["periods"])


def test_zodiacal_releasing_keeps_only_the_current_branch(birth_rome):
    result = ok(get_time_lords(technique="zodiacal_releasing", target_date=TARGET, levels=3, **birth_rome))
    data = result["data"]
    assert data["lot"] == "fortune" and data["lot_sign"] == "Can"
    assert [p["level"] for p in data["current_path"]] == [1, 2, 3]
    assert all("subperiods" not in p for p in data["current_path"])
    with_subperiods = [p for p in data["periods"] if "subperiods" in p]
    assert len(with_subperiods) == 1 and with_subperiods[0]["sign"] == "Leo"
    assert result["applied_settings"]["lot"] == "fortune"


@pytest.mark.parametrize("kwargs, needle", [
    (dict(technique="decennials"), "technique"),
    (dict(technique="zodiacal_releasing", lot="eros"), "lot"),
    (dict(technique="zodiacal_releasing", levels=7), "levels"),
    (dict(technique="profections", target_date="next year"), "YYYY-MM-DD"),
])
def test_time_lord_input_errors(birth_rome, kwargs, needle):
    result = get_time_lords(**kwargs, **birth_rome)
    assert result["status"] == "error"
    assert needle in result["error"] + result["hint"]


# --- directions ---------------------------------------------------------------

def test_solar_arc_moves_every_point_by_the_arc(birth_rome):
    result = ok(get_directions(technique="solar_arc", target_date=TARGET, **birth_rome))
    data = result["data"]
    assert 34 < data["solar_arc"] < 36  # about a degree a year for 36.5 years
    sun = next(p for p in data["directed_points"] if p["name"] == "Sun")
    assert sun["directed_abs_pos"] == pytest.approx((sun["natal_abs_pos"] + data["solar_arc"]) % 360, abs=1e-3)
    assert all(a["orb"] <= 1.0 for a in data["directed_to_natal_aspects"])
    assert "<solar_arc" in result["text"] or "solar_arc" in result["text"].lower()


def test_secondary_progressions_use_the_day_for_a_year(birth_rome):
    result = ok(get_directions(technique="secondary_progressions", target_date=TARGET, **birth_rome))
    data = result["data"]
    # 36.47 years after birth -> 36.47 days after 15 June 1990
    assert data["ephemeris_datetime"].startswith("1990-07-21") or data["ephemeris_datetime"].startswith("1990-07-22")
    names = {p["name"] for p in data["progressed_points"]}
    assert {"Sun", "Moon", "Ascendant"} <= names
    assert "progressed_subject" not in data


def test_primary_directions_fall_in_the_age_window(birth_rome):
    result = ok(get_directions(technique="primary_directions", target_date=TARGET, from_age=35, to_age=40,
                               **birth_rome))
    directions = result["data"]["directions"]
    assert directions
    assert all(35 <= d["direction_years"] <= 40 for d in directions)
    assert all(d["date"][:4] in {str(y) for y in range(2025, 2031)} for d in directions)
    assert result["applied_settings"]["rate_key"] == "ptolemy"


@pytest.mark.parametrize("kwargs, needle", [
    (dict(technique="tertiary"), "technique"),
    (dict(technique="primary_directions", rate_key="cardan"), "rate_key"),
    (dict(technique="solar_arc", orb=0), "orb"),
    (dict(technique="primary_directions", from_age=50, to_age=40), "from_age"),
])
def test_direction_input_errors(birth_rome, kwargs, needle):
    result = get_directions(**kwargs, **birth_rome)
    assert result["status"] == "error"
    assert needle in result["error"] + result["hint"]


# --- chart analysis -----------------------------------------------------------

def test_default_analyses(birth_rome):
    result = ok(analyze_chart(**birth_rome))
    assert set(result) >= {"dominants", "receptions", "midpoints", "fixed_stars"}
    assert result["dominants"]["planets"][0]["rank"] == 1
    assert {"first_planet": "Moon", "second_planet": "Jupiter", "reception_type": "domicile"} in \
        result["receptions"]["receptions"]
    assert all(m["aspects_to_midpoint"] for m in result["midpoints"])
    assert any(star["name"] == "Achernar" for star in result["fixed_stars"]["stars"])
    assert "horary" not in result


def test_horary_and_phenomena_on_request(birth_rome):
    result = ok(analyze_chart(analyses=["horary", "phenomena"], **birth_rome))
    assert result["horary"]["querent"]["ruler"] == "Venus"
    assert any(p["name"] == "Moon" for p in result["phenomena"]["phenomena"])
    assert "dominants" not in result


def test_dominants_method_is_echoed(birth_rome):
    result = ok(analyze_chart(analyses=["dominants"], dominants_method="almuten_figuris", **birth_rome))
    assert result["applied_settings"]["dominants_method"] == "almuten_figuris"


@pytest.mark.parametrize("kwargs, needle", [
    (dict(analyses=["numerology"]), "numerology"),
    (dict(analyses=["dominants"], dominants_method="loudest"), "dominants_method"),
])
def test_analysis_input_errors(birth_rome, kwargs, needle):
    result = analyze_chart(**kwargs, **birth_rome)
    assert result["status"] == "error"
    assert needle in result["error"] + result["hint"]


# --- location -----------------------------------------------------------------

def test_astrocartography_summarises_every_line(birth_rome):
    result = ok(get_astrocartography(**birth_rome))
    lines = result["lines"]
    sun_mc = next(line for line in lines if line["planet"] == "Sun" and line["line_type"] == "MC")
    assert sun_mc["longitude"] == pytest.approx(-7.4048, abs=1e-3)
    sun_asc = next(line for line in lines if line["planet"] == "Sun" and line["line_type"] == "ASC")
    assert set(sun_asc["longitude_at_latitude"]) == {"-60", "-45", "-30", "-15", "0", "15", "30", "45", "60"}
    assert len({(line["planet"], line["line_type"]) for line in lines}) == 40


def test_astrocartography_finds_lines_near_a_place(birth_rome):
    # The Sun's MC line runs down 7.40 W: Lisbon (9.14 W) is about 151 km from it.
    result = ok(get_astrocartography(locations=[{"name": "Lisbon", "lat": 38.72, "lng": -9.14}],
                                     planets=["Sun", "Moon"], **birth_rome))
    (lisbon,) = result["locations"]
    near = {(n["planet"], n["line_type"]): n["distance_km"] for n in lisbon["nearby_lines"]}
    assert near[("Sun", "MC")] == pytest.approx(151, abs=10)
    assert all(distance <= 800 for distance in near.values())
    assert {line["planet"] for line in result["lines"]} == {"Sun", "Moon"}


def test_astrocartography_rejects_a_bad_location(birth_rome):
    result = get_astrocartography(locations=[{"name": "Nowhere", "lat": 120, "lng": 0}], **birth_rome)
    assert result["status"] == "error"


def test_relocated_chart_keeps_the_moment_and_moves_the_houses(birth_rome):
    result = ok(generate_relocated_chart(new_lat=40.71, new_lng=-74.01, new_tz_str="America/New_York",
                                         new_city="New York", output_format="text", **birth_rome))
    assert result["chart_type"] == "Relocated"
    assert result["relocated_to"]["city"] == "New York"
    assert 'chart_analysis type="Relocated"' in result["text"]
    assert 'date="1990-06-15 08:30"' in result["text"]  # 14:30 in Rome is 08:30 in New York
    assert result["applied_settings"]["house_system"] == "P (Placidus)"


def test_relocation_into_the_arctic_reports_the_polar_fallback(birth_rome):
    result = ok(generate_relocated_chart(new_lat=78.22, new_lng=15.63, new_tz_str="Arctic/Longyearbyen",
                                         output_format="text", **birth_rome))
    assert "polar fallback" in result["applied_settings"]["house_system"]
    assert result["warnings"]


def test_midpoints_use_the_hard_aspects(birth_rome):
    result = ok(analyze_chart(analyses=["midpoints"], **birth_rome))
    aspects = {a["aspect"] for m in result["midpoints"] for a in m["aspects_to_midpoint"]}
    assert aspects <= {"conjunction", "opposition", "square", "semi-square", "sesquiquadrate"}


def test_primary_directions_window_is_at_most_30_years(birth_rome):
    result = get_directions(technique="primary_directions", from_age=0, to_age=60, **birth_rome)
    assert result["status"] == "error" and "30" in result["error"]


def test_progressed_sun_is_the_sun_on_the_progressed_day(birth_rome):
    from kerykeion_mcp.server import SubjectFactory
    result = ok(get_directions(technique="secondary_progressions", target_date=TARGET, **birth_rome))
    data = result["data"]
    day = SubjectFactory.from_iso_utc_time(
        name="day", iso_utc_time=data["ephemeris_datetime"], lat=birth_rome["lat"], lng=birth_rome["lng"],
        tz_str="UTC", online=False)
    sun = next(p for p in data["progressed_points"] if p["name"] == "Sun")
    assert sun["progressed_abs_pos"] == pytest.approx(day.sun.abs_pos, abs=1e-3)
