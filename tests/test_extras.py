"""Offline tests for the Today helpers."""
from datetime import date, datetime, timedelta

import extras
from extras import TZ


def test_metro_status_flags_only_active_disruptions():
    now = 1_800_000_000
    data = {"alerts": [
        {"informed_entities": [{"route_short_name": "2"}],
         "description_texts": [{"language": "fr", "text": "Arrêt de service entre Lionel-Groulx et Snowdon"},
                               {"language": "en", "text": "Service stopped between Lionel-Groulx and Snowdon"}],
         "active_periods": {"start": now - 60, "end": now + 600}},
        {"informed_entities": [{"route_short_name": "1"}],
         "description_texts": [{"language": "fr", "text": "Service normal du métro"}]},
        {"informed_entities": [{"route_short_name": "5"}],
         "description_texts": [{"language": "en", "text": "Old problem"}],
         "active_periods": [{"start": now - 7200, "end": now - 3600}]},
        {"informed_entities": [{"route_short_name": "435"}], "description_texts": [{"language": "en", "text": "Bus detour"}]},
    ]}
    lines = {l["line"]: l for l in extras.parse_metro_status(data, now)}
    assert not lines["2"]["ok"] and "Lionel-Groulx" in lines["2"]["message"] and lines["2"]["message"].startswith("Service stopped")
    assert lines["1"]["ok"] and lines["5"]["ok"] and lines["4"]["ok"]
    assert set(lines) == {"1", "2", "4", "5"}


def test_bike_advice():
    mild = {"feels_like": 14, "precipitation_probability": 10, "weather_code": 2, "wind_speed": 12}
    home = {"name": "Home", "bikes_available": 6, "docks_available": 4}
    work = {"name": "Work", "bikes_available": 3, "docks_available": 0}
    assert extras.bike_advice(mild, home, {**work, "docks_available": 9})["verdict"] == "yes"
    no_docks = extras.bike_advice(mild, home, work)
    assert no_docks["verdict"] == "no" and "No docks at Work" in no_docks["reasons"]
    cold = extras.bike_advice({**mild, "feels_like": -9}, home, None)
    assert cold["verdict"] == "maybe"
    assert extras.bike_advice({**mild, "weather_code": 73}, home, None)["verdict"] == "no"
    assert extras.bike_advice({}, home, None)["verdict"] == "unknown"


def _hours(day, feels, code=3, pop=0):
    start = datetime.combine(day, datetime.min.time(), TZ)
    return [{"time": start + timedelta(hours=h), "feels_like": feels, "code": code, "pop": pop} for h in range(24)]


def test_toddler_outfit_today_then_tomorrow():
    today = date(2026, 12, 3)
    hours = _hours(today, -12, code=71) + _hours(today + timedelta(days=1), 8, code=61, pop=80)
    early = extras.toddler_outfit(hours, datetime(2026, 12, 3, 6, 30, tzinfo=TZ))
    assert early["when"] == "This morning" and early["feels_like"] == -12 and "Snowsuit" in early["outfit"]
    late = extras.toddler_outfit(hours, datetime(2026, 12, 3, 15, 0, tzinfo=TZ))
    assert late["when"] == "Tomorrow morning" and "jacket" in late["outfit"] and "Rain" in late["extra"]


ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:test
BEGIN:VEVENT
UID:1
DTSTART;TZID=America/Toronto:20261125T170000
DTEND;TZID=America/Toronto:20261125T173000
RRULE:FREQ=WEEKLY;BYDAY=WE
SUMMARY:Daycare pickup
END:VEVENT
BEGIN:VEVENT
UID:2
DTSTART;VALUE=DATE:20261202
DTEND;VALUE=DATE:20261203
SUMMARY:Recycling week
END:VEVENT
BEGIN:VEVENT
UID:3
DTSTART:20261202T130000Z
DTEND:20261202T140000Z
SUMMARY:Already over
END:VEVENT
BEGIN:VEVENT
UID:4
DTSTART:20261203T150000Z
DTEND:20261203T160000Z
SUMMARY:Tomorrow
END:VEVENT
END:VCALENDAR
"""


def test_calendar_today_expands_recurrences_and_skips_past():
    now = datetime(2026, 12, 2, 15, 30, tzinfo=TZ)
    events = extras.calendar_today([ICS], now)
    assert [e["title"] for e in events] == ["Recycling week", "Daycare pickup"]
    assert events[0]["all_day"] and events[1]["start"] == "17:00"


def test_pickups_point_in_polygon_and_days():
    square = {"type": "Polygon", "coordinates": [[[-73.57, 45.47], [-73.55, 45.47], [-73.55, 45.49], [-73.57, 45.49], [-73.57, 45.47]]]}
    far = {"type": "Polygon", "coordinates": [[[-73.0, 45.0], [-72.9, 45.0], [-72.9, 45.1], [-73.0, 45.0]]]}
    layers = {
        "garbage": {"features": [
            {"geometry": far, "properties": {"MESSAGE_FR": "Collecte le lundi"}},
            {"geometry": square, "properties": {"NO_ZONE": "SO-3", "MESSAGE_FR": "Collecte le <b>jeudi</b>.<br>Déposez après 19 h la veille."}}]},
        "recycling": {"features": [{"geometry": {"type": "MultiPolygon", "coordinates": [square["coordinates"]]},
                                    "properties": {"MESSAGE_FR": "Collecte le mercredi"}}]},
        "food": {"features": [{"geometry": square, "properties": {"MESSAGE_FR": "Collectes les lundis et jeudis, aux deux semaines"}}]},
    }
    out = {p["type"]: p for p in extras.pickups_for(layers, 45.48, -73.56, date(2026, 12, 2))}  # a Wednesday
    assert out["garbage"]["days"] == ["Thu"] and out["garbage"]["next"] == "Tomorrow"
    assert "<b>" not in out["garbage"]["message"]
    assert out["recycling"]["next"] == "Today"
    assert out["food"]["days"] == ["Mon", "Thu"] and out["food"]["every_other_week"]


ICONS = ('<li class="metro"><span><img src="/sites/all/themes/stm/images/metro_line_1.svg" alt="Line 1 - Green">'
         '<img src="/x/metro_line_2.svg" alt="Line 2 - Orange"><img src="/x/metro_line_4.svg" alt="Line 4 - Yellow">'
         '<img src="/x/metro_line_5.svg" alt="Line 5 - Blue"></span>')


def test_stm_site_all_normal():
    page = "<html><body><ul>" + ICONS + "<p>Normal métro service</p></li><li>Please allow a few seconds</li></ul></body></html>"
    lines = extras.parse_stm_site_status(page)
    assert [l["line"] for l in lines] == ["1", "2", "4", "5"] and all(l["ok"] for l in lines)


def test_stm_site_one_line_disrupted():
    page = ('<ul><li><img src="/x/metro_line_1.svg" alt="Line 1 - Green"><span>Normal métro service</span></li>'
            '<li><img src="/x/metro_line_2.svg" alt="Line 2 - Orange"><span>Service interruption between '
            'Lionel-Groulx and Snowdon stations. Expected resumption: 9:30 p.m.</span></li>'
            '<li><img src="/x/metro_line_4.svg" alt=""><span>Normal métro service</span></li>'
            '<li><img src="/x/metro_line_5.svg" alt=""><span>Normal métro service</span></li></ul>')
    lines = {l["line"]: l for l in extras.parse_stm_site_status(page)}
    assert lines["1"]["ok"] and lines["4"]["ok"] and lines["5"]["ok"]
    assert not lines["2"]["ok"] and lines["2"]["message"].startswith("Service interruption between Lionel-Groulx")


def test_stm_site_unexpected_shape_returns_none():
    assert extras.parse_stm_site_status("<html>no metro here</html>") is None
    only_two = '<img src="metro_line_1.svg"><p>Normal métro service</p><img src="metro_line_2.svg"><p>Normal métro service</p>'
    assert extras.parse_stm_site_status(only_two) is None
