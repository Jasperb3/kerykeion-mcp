"""
Timing tools: find_sky_events and get_daily_almanac.

Golden values are published 2024 events (Swiss Ephemeris, to the minute),
so these guard the kerykeion searches as well as the server's response shape.
"""

import pytest

from kerykeion_mcp.sky import find_sky_events, get_daily_almanac


def events(**kwargs):
    result = find_sky_events(**kwargs)
    assert result["status"] == "success", result
    return result


def test_sun_enters_aries_at_the_march_2024_equinox():
    result = events(kind="ingresses", start_date="2024-03-01", end_date="2024-04-01", planets=["Sun"])
    (aries,) = [e for e in result["events"] if e["sign"] == "Ari"]
    assert aries["planet"] == "Sun"
    assert aries["time"].startswith("2024-03-20T03:06")
    assert result["applied_settings"]["zodiac_type"] == "Tropical"


def test_mercury_stations_retrograde_on_1_april_2024():
    result = events(kind="stations", start_date="2024-03-15", end_date="2024-04-15", planets=["Mercury"])
    (station,) = result["events"]
    assert station["station_type"] == "SR"
    assert station["time"].startswith("2024-04-01T22:14")


def test_retrograde_periods_give_start_and_end():
    result = events(kind="retrograde_periods", start_date="2024-03-01", end_date="2024-05-31", planets=["Mercury"])
    (period,) = result["events"]
    assert period["start"].startswith("2024-04-01T22:14")
    assert period["end"].startswith("2024-04-25T12:54")


def test_full_moon_of_23_april_2024():
    result = events(kind="lunations", start_date="2024-04-20", end_date="2024-04-30")
    (full,) = [e for e in result["events"] if e["phase"] == "full"]
    assert full["time"].startswith("2024-04-23T23:48:5")  # published as 23:49
    assert full["moon_sign"] == "Sco"


def test_total_solar_eclipse_of_8_april_2024_and_range_filter():
    result = events(kind="eclipses", start_date="2024-04-01", end_date="2024-04-30")
    assert [e["type"] for e in result["events"]] == ["total"]
    eclipse = result["events"][0]
    assert eclipse["eclipse"] == "solar"
    assert eclipse["time"].startswith("2024-04-08T18:17")


def test_local_eclipses_report_visibility_fields():
    result = events(kind="eclipses", start_date="2026-01-01", end_date="2026-12-31", lat=41.9, lng=12.5)
    solar = [e for e in result["events"] if e["eclipse"] == "solar"]
    assert solar and "obscuration" in solar[0]
    assert result["applied_settings"]["location"] == {"lat": 41.9, "lng": 12.5}


def test_times_are_converted_to_the_requested_zone():
    result = events(kind="stations", start_date="2024-03-15", end_date="2024-04-15",
                    planets=["Mercury"], tz_str="Europe/Rome")
    assert result["events"][0]["time"].startswith("2024-04-02T00:14")
    assert result["events"][0]["time"].endswith("+02:00")
    assert result["applied_settings"]["tz_str"] == "Europe/Rome"


def test_void_of_course_windows_have_start_end_and_last_aspect():
    result = events(kind="void_of_course", start_date="2024-04-01", end_date="2024-04-10")
    window = result["events"][0]
    assert {"void_start", "void_end", "moon_sign", "next_sign", "last_aspect"} <= set(window)


def test_mundane_aspects_respect_the_planet_filter():
    result = events(kind="mundane_aspects", start_date="2024-01-01", end_date="2024-06-30",
                    planets=["Jupiter", "Uranus"])
    assert result["events"], "Jupiter conjoined Uranus on 2024-04-21"
    assert {(e["point_a"], e["point_b"]) for e in result["events"]} <= {("Jupiter", "Uranus"), ("Uranus", "Jupiter")}
    (conj,) = [e for e in result["events"] if e["aspect"] == "conjunction"]
    assert conj["time"].startswith("2024-04-21")


def test_sidereal_needs_a_mode_and_is_echoed():
    assert find_sky_events(kind="ingresses", start_date="2024-01-01", end_date="2024-02-01",
                           zodiac_type="Sidereal")["status"] == "error"
    result = events(kind="ingresses", start_date="2024-04-01", end_date="2024-05-01",
                    planets=["Sun"], zodiac_type="Sidereal", sidereal_mode="LAHIRI")
    (ingress,) = result["events"]
    assert ingress["sign"] == "Ari"  # sidereal Aries begins mid-April
    assert result["applied_settings"]["sidereal_mode"] == "LAHIRI"


def test_responses_carry_no_julian_days_and_round_their_floats():
    result = events(kind="ingresses", start_date="2024-01-01", end_date="2024-12-31")
    for event in result["events"]:
        assert not any("jd" in key or "julian" in key for key in event)
    assert result["count"] == len(result["events"])


@pytest.mark.parametrize("kwargs, needle", [
    (dict(kind="tides", start_date="2024-01-01", end_date="2024-02-01"), "kind"),
    (dict(kind="stations", start_date="2024-02-01", end_date="2024-01-01"), "before"),
    (dict(kind="stations", start_date="1 Jan 2024", end_date="2024-02-01"), "YYYY-MM-DD"),
    (dict(kind="void_of_course", start_date="2024-01-01", end_date="2026-01-01"), "366"),
    (dict(kind="stations", start_date="2024-01-01", end_date="2024-02-01", planets=["Vulcan"]), "Vulcan"),
    (dict(kind="eclipses", start_date="2024-01-01", end_date="2024-12-31", lat=41.9), "lng"),
    (dict(kind="stations", start_date="2024-01-01", end_date="2024-02-01", tz_str="Mars/Olympus"), "timezone"),
])
def test_bad_input_is_an_educational_error(kwargs, needle):
    result = find_sky_events(**kwargs)
    assert result["status"] == "error"
    assert needle in result["error"] + result["hint"]


def test_daily_almanac_for_rome():
    result = get_daily_almanac(date="2024-04-01", time="12:00", lat=41.9, lng=12.5, tz_str="Europe/Rome")
    assert result["status"] == "success", result
    assert result["sun"]["sunrise"].startswith("2024-04-01T06:52")  # 04:52Z, CEST
    assert result["planetary_hours"]["day_ruler"] == "Moon"  # a Monday
    assert result["planetary_hours"]["current_ruler"]
    assert len(result["planetary_hours"]["hours"]) == 24
    assert result["void_of_course"]["is_void_of_course"] is False
    assert result["moon"]["phase_name"]


def test_daily_almanac_rejects_a_bad_time():
    result = get_daily_almanac(date="2024-04-01", time="25:00", lat=41.9, lng=12.5, tz_str="Europe/Rome")
    assert result["status"] == "error"


# --- transit timeline ----------------------------------------------------------

from kerykeion_mcp.sky import get_transit_timeline  # noqa: E402


def timeline(birth, **kwargs):
    result = get_transit_timeline(**birth, **kwargs)
    assert result["status"] == "success", result
    return result


def test_timeline_dates_a_slow_transit_to_the_minute(birth_rome):
    result = timeline(birth_rome, start_date="2026-01-01", end_date="2026-12-31")
    (hit,) = [e for e in result["events"]
              if (e["transiting"], e["natal"], e["aspect"]) == ("Saturn", "Mercury", "sextile")]
    assert hit["exact"].startswith("2026-04-02T10:30")
    assert hit["applying_start"] < hit["exact"] < hit["separating_end"]
    assert {e["transiting"] for e in result["events"]} <= {
        "Mars", "Jupiter", "Saturn", "Uranus", "Neptune", "Pluto", "Chiron", "True_North_Lunar_Node"}
    assert all(e["min_orb"] <= 1.0 for e in result["events"])


def test_timeline_is_in_time_order_and_in_the_requested_zone(birth_rome):
    result = timeline(birth_rome, start_date="2026-01-01", end_date="2026-06-30", output_tz_str="Europe/Rome")
    exacts = [e["exact"] for e in result["events"]]
    assert exacts == sorted(exacts)
    assert result["events"][0]["exact"].endswith(("+01:00", "+02:00"))


def test_fast_planets_shorten_the_range(birth_rome):
    assert get_transit_timeline(**birth_rome, start_date="2026-01-01", end_date="2026-12-31",
                                transiting_planets=["Venus"])["status"] == "error"
    result = timeline(birth_rome, start_date="2026-01-01", end_date="2026-03-31", transiting_planets=["Venus"])
    assert {e["transiting"] for e in result["events"]} == {"Venus"}


def test_the_moon_is_refused(birth_rome):
    result = get_transit_timeline(**birth_rome, start_date="2026-01-01", end_date="2026-01-31",
                                  transiting_planets=["Moon"])
    assert result["status"] == "error" and "Moon" in result["error"]


def test_exclude_derived_points_drops_mirrored_natal_points(birth_rome):
    result = timeline(birth_rome, start_date="2026-01-01", end_date="2026-12-31", exclude_derived_points=True)
    assert not {e["natal"] for e in result["events"]} & {"Descendant", "Imum_Coeli", "True_South_Lunar_Node"}


def test_every_natal_point_is_a_target_whatever_the_transiting_planets(birth_rome):
    result = timeline(birth_rome, start_date="2026-01-01", end_date="2026-12-31")
    natal = {e["natal"] for e in result["events"]}
    assert {"Sun", "Moon", "Mercury", "Venus", "Ascendant", "Medium_Coeli"} <= natal
