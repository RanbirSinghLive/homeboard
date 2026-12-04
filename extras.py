"""
The "Today" helpers for Homeboard: métro status, should-I-bike, toddler clothing, calendar, pickup days.
Pure functions where possible (easy to test offline); the fetchers take a requests.Session.
"""

import html
import json
import logging
import os
import re
import time
import unicodedata
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger("homeboard.extras")
TZ = ZoneInfo("America/Montreal")

# ----------------------------------------------------------------------------------------------------
# Métro status (STM i3 API, same key as the real-time feed)
# ----------------------------------------------------------------------------------------------------

STM_STATUS_URL = "https://api.stm.info/pub/od/i3/v2/messages/etatservice"
METRO_LINES = {"1": ("Green", "#00a650"), "2": ("Orange", "#ef8122"),
               "4": ("Yellow", "#ffd900"), "5": ("Blue", "#0084c8")}
# Line colour words STM uses in French alerts, for alerts that name the line only in text.
LINE_WORDS = {"1": ("verte", "green"), "2": ("orange",), "4": ("jaune", "yellow"), "5": ("bleue", "blue")}


def _text(texts, lang: str = "en") -> str:
    """Pick one language from [{language, text}, ...] (or a GTFS-RT style {translation: [...]})."""
    if isinstance(texts, dict):
        texts = texts.get("translation") or []
    if not isinstance(texts, list):
        return str(texts or "")
    by_lang = {t.get("language", ""): t.get("text", "") for t in texts if isinstance(t, dict)}
    return by_lang.get(lang) or by_lang.get("fr") or next(iter(by_lang.values()), "")


def _active(alert: Dict, now: float) -> bool:
    periods = alert.get("active_periods") or alert.get("active_period") or []
    if isinstance(periods, dict):
        periods = [periods]
    if not periods:
        return True
    for p in periods:
        start = int(p.get("start") or 0)
        end = int(p.get("end") or 0)
        if start <= now and (not end or now <= end):
            return True
    return False


def parse_metro_status(data: Dict, now: Optional[float] = None) -> List[Dict]:
    """One entry per métro line: {line, name, colour, ok, message}. Unknown shapes degrade to 'normal'."""
    now = time.time() if now is None else now
    issues: Dict[str, List[str]] = {line: [] for line in METRO_LINES}
    for alert in data.get("alerts") or []:
        if not _active(alert, now):
            continue
        header = _text(alert.get("header_texts") or alert.get("header_text"))
        desc = _text(alert.get("description_texts") or alert.get("description_text"))
        message = (desc or header).strip()
        entities = alert.get("informed_entities") or alert.get("informed_entity") or []
        lines = {str(e.get("route_short_name") or e.get("route_id") or "") for e in entities if isinstance(e, dict)}
        lines &= set(METRO_LINES)
        if not lines:
            continue
        # STM posts "normal service" notices too; only keep real disruptions.
        low = _fold(message)
        if not message or "service normal" in low or "normal service" in low:
            continue
        for line in lines:
            if message not in issues[line]:
                issues[line].append(message)
    return [{"line": line, "name": name, "colour": colour, "ok": not issues[line],
             "message": " ".join(issues[line]) if issues[line] else "Normal service"}
            for line, (name, colour) in METRO_LINES.items()]


def fetch_metro_status(http, api_key: str) -> Optional[List[Dict]]:
    if not api_key:
        return None
    try:
        r = http.get(STM_STATUS_URL, timeout=(3, 10), headers={"apikey": api_key, "Accept": "application/json"})
        r.raise_for_status()
        return parse_metro_status(r.json())
    except Exception as e:
        logger.error("STM métro status error: %s", e)
        return None


# Fallback: STM's public "service updates" page on www.stm.info (reachable when api.stm.info isn't).
STM_SITE_STATUS_URL = "https://www.stm.info/en/info/service-updates/metro"
_LINE_IMG = re.compile(r"<img[^>]*metro_line_(\d)[^>]*>", re.I)


def parse_stm_site_status(page: str) -> Optional[List[Dict]]:
    """Read the métro status from STM's page. Each line appears as an icon (metro_line_N.svg) followed by
    its status sentence; several icons in a row share the sentence after them ("Normal métro service").
    Returns None when the page doesn't have the expected shape, so the card stays hidden rather than wrong."""
    first = page.find("metro_line_")
    if first < 0:
        return None
    chunk = page[max(0, page.rfind("<", 0, first) - 2000):first + 8000]
    chunk = _LINE_IMG.sub(lambda m: f"\n[[L{m.group(1)}]]", chunk)
    chunk = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", chunk)
    chunk = re.sub(r"(?i)<br\s*/?>|</(p|li|div|h\d|ul|section)>", "\n", chunk)
    text = html.unescape(re.sub(r"<[^>]+>", " ", chunk))
    parts = re.split(r"\[\[L(\d)\]\]", text)
    # parts = [before, line, after, line, after, ...]
    statuses: Dict[str, str] = {}
    pending: List[str] = []
    for i in range(1, len(parts) - 1, 2):
        line, after = parts[i], parts[i + 1]
        if line not in METRO_LINES:
            continue
        pending.append(line)
        sentence = next((ln.strip() for ln in after.split("\n") if ln.strip()), "")
        sentence = re.sub(r"\s+", " ", sentence)[:280]
        if sentence:
            for ln in pending:
                statuses.setdefault(ln, sentence)
            pending = []
    if not statuses:
        return None
    out = []
    for line, (name, colour) in METRO_LINES.items():
        msg = statuses.get(line)
        if msg is None:
            return None  # a line we couldn't read: don't guess
        ok = "normal" in _fold(msg)
        out.append({"line": line, "name": name, "colour": colour, "ok": ok,
                    "message": "Normal service" if ok else msg})
    return out


def fetch_stm_site_status(http) -> Optional[List[Dict]]:
    try:
        r = http.get(STM_SITE_STATUS_URL, timeout=10, headers={"Accept-Language": "en"})
        r.raise_for_status()
        parsed = parse_stm_site_status(r.text)
        if parsed is None:
            logger.warning("STM métro page: status not found in the page (layout changed?)")
        return parsed
    except Exception as e:
        logger.error("STM métro page error: %s", e)
        return None


# ----------------------------------------------------------------------------------------------------
# Weather-derived advice
# ----------------------------------------------------------------------------------------------------

WET_CODES = set(range(51, 68)) | set(range(80, 83)) | {95, 96, 99}
SNOW_CODES = set(range(71, 78)) | {85, 86}


def bike_advice(weather: Dict, origin: Optional[Dict], destination: Optional[Dict]) -> Dict:
    """Verdict yes / maybe / no with short reasons. origin needs bikes, destination needs docks."""
    reasons_no, reasons_maybe, good = [], [], []
    if not weather:
        return {"verdict": "unknown", "reasons": ["No weather data"]}
    feels = weather.get("feels_like")
    pop = weather.get("precipitation_probability") or 0
    code = weather.get("weather_code")
    wind = weather.get("wind_speed") or 0

    if code in SNOW_CODES:
        reasons_no.append("Snowing")
    elif code in WET_CODES:
        reasons_no.append("Raining")
    if pop >= 60:
        reasons_no.append(f"{pop}% chance of precipitation")
    elif pop >= 30:
        reasons_maybe.append(f"{pop}% chance of precipitation")
    if feels is not None:
        if feels <= -15:
            reasons_no.append(f"Feels like {round(feels)}°")
        elif feels <= -5:
            reasons_maybe.append(f"Feels like {round(feels)}°")
    if wind >= 40:
        reasons_no.append(f"Wind {round(wind)} km/h")
    elif wind >= 25:
        reasons_maybe.append(f"Wind {round(wind)} km/h")

    if origin is not None:
        bikes = (origin.get("bikes_available") or 0)
        if not origin.get("is_renting", True) or bikes == 0:
            reasons_no.append(f"No bikes at {origin.get('name')}")
        elif bikes <= 2:
            reasons_maybe.append(f"Only {bikes} bike{'s' if bikes > 1 else ''} at {origin.get('name')}")
        else:
            good.append(f"{bikes} bikes at {origin.get('name')}")
    if destination is not None and destination is not origin:
        docks = destination.get("docks_available") or 0
        if not destination.get("is_returning", True) or docks == 0:
            reasons_no.append(f"No docks at {destination.get('name')}")
        elif docks <= 2:
            reasons_maybe.append(f"Only {docks} dock{'s' if docks > 1 else ''} at {destination.get('name')}")

    if reasons_no:
        return {"verdict": "no", "reasons": reasons_no + reasons_maybe}
    if reasons_maybe:
        return {"verdict": "maybe", "reasons": reasons_maybe}
    return {"verdict": "yes", "reasons": good or ["Dry and mild"]}


# (upper bound of feels-like °C, outfit) — layered toddler guidance, cold first.
OUTFITS = [
    (-15, "Snowsuit over a fleece layer, warm hat, neck warmer, insulated mittens and boots. Keep time outside short and cover cheeks."),
    (-5, "Snowsuit, warm hat, neck warmer, mittens and winter boots."),
    (5, "Winter coat and snow pants, hat, mittens, warm boots."),
    (12, "Sweater under a mid-weight jacket, light hat, closed shoes."),
    (18, "Long sleeves and a light jacket or hoodie."),
    (24, "T-shirt and light pants; bring a light layer."),
    (99, "T-shirt and shorts, sun hat and sunscreen."),
]


def toddler_outfit(hourly: List[Dict], now: datetime) -> Optional[Dict]:
    """Outfit for the coming morning (7–9 a.m.): today's until 10 a.m., then tomorrow's."""
    day = now.date() if now.hour < 10 else now.date() + timedelta(days=1)
    morning = [h for h in hourly if h["time"].date() == day and 7 <= h["time"].hour <= 9
               and h.get("feels_like") is not None]
    if not morning:
        return None
    feels = min(h["feels_like"] for h in morning)
    pop = max((h.get("pop") or 0) for h in morning)
    codes = {h.get("code") for h in morning}
    outfit = next(text for limit, text in OUTFITS if feels <= limit)
    extras = []
    if codes & SNOW_CODES and feels > -5:
        extras.append("Snow expected: waterproof boots and mittens.")
    elif codes & WET_CODES or pop >= 50:
        extras.append("Rain likely: rain jacket or splash suit and rain boots." if feels > 5
                      else "Wet out: waterproof outer layer.")
    return {"when": "This morning" if day == now.date() else "Tomorrow morning",
            "feels_like": round(feels), "outfit": outfit, "extra": " ".join(extras)}


# ----------------------------------------------------------------------------------------------------
# Calendar: Google Calendar's private iCal address(es), GCAL_ICS_URLS (comma separated)
# ----------------------------------------------------------------------------------------------------

def calendar_today(ics_texts: List[str], now: datetime) -> List[Dict]:
    import icalendar
    import recurring_ical_events
    start = datetime.combine(now.date(), datetime.min.time(), TZ)
    end = start + timedelta(days=1)
    events = []
    for text in ics_texts:
        cal = icalendar.Calendar.from_ical(text)
        for ev in recurring_ical_events.of(cal).between(start, end):
            if str(ev.get("STATUS", "")).upper() == "CANCELLED":
                continue
            s = ev.decoded("DTSTART")
            e = ev.decoded("DTEND") if ev.get("DTEND") else None
            all_day = not isinstance(s, datetime)
            if not all_day:
                s = s.astimezone(TZ) if s.tzinfo else s.replace(tzinfo=TZ)
                e = (e.astimezone(TZ) if e.tzinfo else e.replace(tzinfo=TZ)) if isinstance(e, datetime) else None
                if e and e <= now:
                    continue  # already over
            events.append({
                "title": str(ev.get("SUMMARY", "(no title)")),
                "all_day": all_day,
                "start": None if all_day else s.strftime("%H:%M"),
                "end": None if all_day or not e else e.strftime("%H:%M"),
                "location": str(ev.get("LOCATION", "")) or None,
                "sort": "00:00" if all_day else s.strftime("%H:%M"),
            })
    events.sort(key=lambda x: (not x["all_day"], x["sort"]))
    for x in events:
        x.pop("sort")
    return events


def fetch_calendar(http, urls: List[str]) -> Optional[List[Dict]]:
    if not urls:
        return None
    try:
        texts = []
        for u in urls:
            r = http.get(u, timeout=15)
            r.raise_for_status()
            texts.append(r.text)
        return calendar_today(texts, datetime.now(TZ))
    except Exception as e:
        logger.error("Calendar error: %s", type(e).__name__)  # the URL is a secret: never log it
        return None


# ----------------------------------------------------------------------------------------------------
# Pickup days: Ville de Montréal "Secteurs Info-collectes" open data (CC-BY 4.0)
# ----------------------------------------------------------------------------------------------------

_BASE = "https://donnees.montreal.ca/dataset/2df0fa28-7a7b-46c6-912f-93b215bd201e/resource"
COLLECTIONS = {
    "garbage": ("Garbage", f"{_BASE}/5f3fb372-64e8-45f2-a406-f1614930305c/download/collecte-des-ordures-menageres.geojson"),
    "recycling": ("Recycling", f"{_BASE}/d02dac7d-a114-4113-8e52-266001447591/download/collecte-des-matieres-recyclables.geojson"),
    "food": ("Food waste", f"{_BASE}/61e8c7e6-9bf1-45d9-8ebe-d7c0d50cfdbb/download/collecte-des-residus-alimentaires.geojson"),
}
WEEKDAYS = {"lundi": 0, "mardi": 1, "mercredi": 2, "jeudi": 3, "vendredi": 4, "samedi": 5, "dimanche": 6,
            "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6}
DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _fold(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()


def _point_in_ring(x: float, y: float, ring) -> bool:
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def _in_geometry(lon: float, lat: float, geom: Dict) -> bool:
    if not geom:
        return False
    polys = [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"] if geom["type"] == "MultiPolygon" else []
    for poly in polys:
        if poly and _point_in_ring(lon, lat, poly[0]) and not any(_point_in_ring(lon, lat, h) for h in poly[1:]):
            return True
    return False


def clean_message(raw: str) -> str:
    text = re.sub(r"<br\s*/?>|</p>", " ", raw or "", flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return re.sub(r"\s+", " ", text).strip()


def parse_days(message: str) -> List[int]:
    folded = _fold(message)
    return sorted({d for word, d in WEEKDAYS.items() if re.search(rf"\b{word}s?\b", folded)})


def sector_message(geojson: Dict, lat: float, lon: float) -> Optional[str]:
    for f in geojson.get("features") or []:
        if _in_geometry(lon, lat, f.get("geometry") or {}):
            props = f.get("properties") or {}
            keys = [k for k in props if "MESSAGE" in k.upper()]
            # Prefer French (it's always there), then anything else.
            keys.sort(key=lambda k: (not k.upper().endswith("FR"), k))
            for k in keys:
                if props.get(k):
                    return clean_message(str(props[k]))
            return ""
    return None


def next_pickup(days: List[int], today: date) -> Optional[str]:
    if not days:
        return None
    for ahead in range(7):
        d = today + timedelta(days=ahead)
        if d.weekday() in days:
            return "Today" if ahead == 0 else "Tomorrow" if ahead == 1 else DAY_NAMES[d.weekday()]
    return None


def pickups_for(geojsons: Dict[str, Dict], lat: float, lon: float, today: date) -> List[Dict]:
    out = []
    for key, (label, _) in COLLECTIONS.items():
        gj = geojsons.get(key)
        if gj is None:
            continue
        msg = sector_message(gj, lat, lon)
        if msg is None:
            continue
        days = parse_days(msg)
        biweekly = bool(re.search(r"deux semaines|every (other|two) week", _fold(msg)))
        out.append({"type": key, "label": label, "days": [DAY_NAMES[d] for d in days],
                    "next": next_pickup(days, today), "every_other_week": biweekly, "message": msg})
    return out


def load_collection_geojsons(http, data_dir: str, max_age: float = 7 * 86400) -> Dict[str, Dict]:
    """Download each collection layer at most weekly; keep the last good copy if a download fails."""
    os.makedirs(data_dir, exist_ok=True)
    result = {}
    for key, (_, url) in COLLECTIONS.items():
        path = os.path.join(data_dir, f"collecte-{key}.geojson")
        fresh = os.path.exists(path) and time.time() - os.path.getmtime(path) < max_age
        if not fresh:
            try:
                r = http.get(url, timeout=60)
                r.raise_for_status()
                json.loads(r.content)  # validate before replacing the cached copy
                with open(path + ".tmp", "wb") as f:
                    f.write(r.content)
                os.replace(path + ".tmp", path)
            except Exception as e:
                logger.error("Info-collectes %s download failed: %s", key, e)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                result[key] = json.load(f)
    return result
