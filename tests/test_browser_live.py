"""Server side of the browser relay."""
import time

import app


def client():
    app.CONFIG["transit"]["browser"] = True
    app.CONFIG["transit"]["api_key"] = "k"
    return app.app.test_client()


def test_client_config_hands_out_key_and_panel_stops():
    c = client()
    j = c.get("/api/client-config").get_json()
    assert j["stm_browser"] and j["stm_key"] == "k" and "52886" in j["panel_stops"]
    app.CONFIG["transit"]["browser"] = False
    assert c.get("/api/client-config").get_json()["stm_key"] is None
    app.CONFIG["transit"]["browser"] = True


def test_relayed_rows_become_live_departures():
    c = client()
    now = int(time.time())
    stops = app.panel_stop_keys()
    rows = [{"stop_id": "52886", "time": now + 300, "delay": -90, "trip_id": "x1", "route_id": "107", "direction_id": 0},
            {"stop_id": "99999", "time": now + 300, "delay": 0, "trip_id": "x2", "route_id": "1", "direction_id": 0}]
    r = c.post("/api/live", json={"stops": stops, "rows": rows})
    assert r.status_code == 200
    feed, status = app.transit_feed()
    assert status == "ok"
    deps = app.departures_for(feed, app.CONFIG["panels"]["transit"])
    assert [(d["route_number"], d["is_live"], d["delay_seconds"]) for d in deps] == [("107", True, -90)]


def test_partial_coverage_is_not_used():
    c = client()
    c.post("/api/live", json={"stops": ["52886"], "rows": []})
    assert app.browser_live_for(app.panel_stop_keys()) is None


def test_stale_rows_expire(monkeypatch):
    c = client()
    c.post("/api/live", json={"stops": app.panel_stop_keys(), "rows": []})
    real = time.time
    monkeypatch.setattr(app.time, "time", lambda: real() + app.BROWSER_LIVE_MAX_AGE + 5)
    assert app.browser_live_for(app.panel_stop_keys()) is None


def test_rejects_cross_origin_and_junk():
    c = client()
    assert c.post("/api/live", json={"stops": [], "rows": []}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert c.post("/api/live", json={"stops": "x", "rows": []}).status_code == 400
    assert c.post("/api/live", json={"stops": [], "rows": [{"time": "soon"}]}).status_code == 400


def test_rows_without_delay_count_as_live():
    c = client()
    now = int(time.time())
    rows = [{"stop_id": "52886", "time": now + 400, "delay": None, "trip_id": "unknown-trip", "route_id": "107", "direction_id": 0}]
    assert c.post("/api/live", json={"stops": app.panel_stop_keys(), "rows": rows}).status_code == 200
    feed, status = app.transit_feed()
    deps = app.departures_for(feed, app.CONFIG["panels"]["transit"])
    assert [(d["route_number"], d["is_live"], d["delay_seconds"]) for d in deps] == [("107", True, 0)]
