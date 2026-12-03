"""
Start-up: every lazy native import happens before the stdio transport reads.

On Windows, loading a native extension (since kerykeion 6.1, libephemeris's
compiled core, which kerykeion pulls in on the first chart) blocks
while the stdio reader thread has a read pending on stdin. A tool call that
triggered the import froze the event loop until the client sent another
message, so a batch of calls timed out. main() casts one chart first.
"""

import re
import sys

from kerykeion_mcp import server


def test_main_warms_up_before_serving(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "warm_up", lambda: calls.append("warm_up"))
    monkeypatch.setattr(server.mcp, "run", lambda **kwargs: calls.append("run"))
    monkeypatch.setattr(sys, "argv", ["kerykeion-mcp"])
    server.main()
    assert calls == ["warm_up", "run"]


def native_modules():
    import importlib.machinery
    suffixes = tuple(importlib.machinery.EXTENSION_SUFFIXES)
    return {name for name, mod in list(sys.modules.items())
            if (getattr(mod, "__file__", None) or "").endswith(suffixes)}


def test_warm_up_loads_the_lazy_native_modules():
    server.warm_up()
    assert "libephemeris._core" in sys.modules


def test_no_tool_loads_a_native_module_after_warm_up(birth_rome, tmp_output_dir):
    server.warm_up()
    before = native_modules()
    from kerykeion_mcp import sky, techniques
    server.generate_natal_chart(output_format="all", **birth_rome)
    sky.find_sky_events(kind="eclipses", start_date="2024-01-01", end_date="2024-12-31", lat=41.9, lng=12.5)
    sky.get_daily_almanac(date="2024-04-01", lat=41.9, lng=12.5, tz_str="Europe/Rome")
    sky.get_transit_timeline(start_date="2026-01-01", end_date="2026-01-31", **birth_rome)
    techniques.analyze_chart(analyses=list(techniques.ANALYSES), **birth_rome)
    techniques.get_astrocartography(**birth_rome)
    for technique in techniques.DIRECTION_TECHNIQUES:
        techniques.get_directions(technique=technique, **birth_rome)
    for technique in techniques.TIME_LORD_TECHNIQUES:
        techniques.get_time_lords(technique=technique, **birth_rome)
    assert native_modules() - before == set()


def run_server(tmp_path, **env):
    """Start the stdio server from another directory, stdin closed, and wait for it to exit."""
    import os
    import subprocess
    return subprocess.run(
        [sys.executable, "-m", "kerykeion_mcp.server"], cwd=tmp_path, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=120, env={**os.environ, **env})


def test_start_up_logs_each_phase_to_stderr(tmp_path):
    done = run_server(tmp_path)
    lines = done.stderr.splitlines()
    assert done.stdout == ""  # stdout is the protocol channel
    for pattern in (r"Starting Kerykeion MCP Server v[\d.]+ \(imports and engine check took \d+\.\d\ds\)",
                    r"Ephemeris: swisseph, data files in \S+",
                    r"Warm-up done in \d+\.\d\ds",
                    r"Ready after \d+\.\d\ds: serving stdio"):
        assert any(re.search(pattern, line) for line in lines), (pattern, done.stderr)


def test_missing_ephemeris_files_exit_with_one_readable_line(tmp_path):
    done = run_server(tmp_path, KERYKEION_EPHE_PATH=str(tmp_path))
    assert done.returncode == 1
    assert "Traceback" not in done.stderr, done.stderr
    errors = [line for line in done.stderr.splitlines() if line.startswith("ERROR:")]
    assert len(errors) == 1 and "sepl_18.se1" in errors[0] and str(tmp_path) in errors[0], done.stderr
    assert "swisseph_setup" in errors[0]


def test_tools_in_their_own_modules_are_served_when_run_with_dash_m(tmp_path):
    """
    Claude Desktop runs `python -m kerykeion_mcp.server`, so server.py is
    __main__; the tool modules must register on that server, not on a second
    copy of the module.
    """
    import json
    import subprocess
    messages = [
        {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    ]
    proc = subprocess.Popen([sys.executable, "-m", "kerykeion_mcp.server"], cwd=tmp_path,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:
        for message in messages:
            proc.stdin.write(json.dumps(message) + "\n")
            proc.stdin.flush()
        replies = {}
        while 1 not in replies:
            reply = json.loads(proc.stdout.readline())
            replies[reply.get("id")] = reply
    finally:
        proc.kill()
        proc.wait(timeout=30)
    names = {tool["name"] for tool in replies[1]["result"]["tools"]}
    assert {"generate_natal_chart", "find_sky_events", "get_daily_almanac"} <= names
