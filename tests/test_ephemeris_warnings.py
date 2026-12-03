"""
Points kerykeion leaves out are reported, never silently dropped.

The Swiss Ephemeris asteroid file covers 1800-2400 (Chiron's own ephemeris
675-4650 AD); outside it kerykeion omits Chiron and records why in the
subject's ephemeris_warnings. The response says so in `warnings` and text.
"""

from kerykeion_mcp.server import generate_natal_chart, generate_synastry_chart, get_aspects


def chart(year, **kwargs):
    return dict(name=f"Y{year}", year=year, month=1, day=1, hour=12, minute=0,
                lat=41.9, lng=12.5, tz_str="UTC", **kwargs)


def test_an_omitted_point_is_a_warning():
    result = generate_natal_chart(**chart(2900), output_format="text")
    assert result["status"] == "success"
    (warning,) = result["warnings"]
    assert "Chiron" in warning and "omits" in warning
    assert result["text"].startswith(f"Warning: {warning}")


def test_a_chart_inside_the_files_has_no_warnings():
    result = generate_natal_chart(**chart(1990), output_format="text")
    assert "warnings" not in result


def test_each_subject_is_named_in_a_two_chart_response():
    first = chart(1990)
    second = chart(500)
    result = generate_synastry_chart(
        **{f"{k}1": v for k, v in first.items()}, **{f"{k}2": v for k, v in second.items()},
        output_format="text")
    (warning,) = result["warnings"]
    assert "person2" in warning and "Chiron" in warning


def test_aspect_tools_report_it_too():
    result = get_aspects(**chart(2900))
    assert any("Chiron" in w for w in result["warnings"])
