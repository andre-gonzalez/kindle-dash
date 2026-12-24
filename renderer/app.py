#!/usr/bin/env python3
"""kindle-dash — render a grayscale dashboard PNG for a jailbroken Kindle.

A small HTTP server that renders a dashboard image sized to a Kindle's e-ink
screen. The Kindle fetches GET /dash.png on a timer and paints it with eips.

Endpoints:
  GET /dash.png[?rotate=90]   Rendered dashboard (grayscale PNG). rotate spins
                              the image so a landscape design fills a portrait
                              framebuffer when the device is mounted sideways.
     [&battery=82&charging=1] The device's battery, for the battery widget
                              (dashboard.sh sends it on every fetch).
     [&ip=<public IPv4>]      The device's public IP, for the geo-IP location
                              (dashboard.sh sends it too).
                              The X-Dash-Dark response header is 1 for a
                              light-on-black frame, else 0.
  GET /location               Page to set the location by hand (a city search)
                              or go back to the automatic location.
  POST /location              The page's forms: action=set (lat, lon, tz,
                              name) or action=auto.
  GET /healthz                Liveness probe.

Layout is slot-based: render() lays out a grid of boxes and hands each to a
widget — a function `w_<name>(draw, box, ...)` that draws inside its box. Add a
widget by writing a fetch + a w_ function and giving it a box (see WIDGETS.md).

Everything is config via env (see CONFIGURATION.md / .env.example). All external
fetches fail soft: a missing source renders a placeholder, never a broken image.
"""
import base64
import functools
import html
import ipaddress
import json
import math
import os
import re
import threading
import time
import zoneinfo
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from urllib.parse import parse_qs, urlparse

import icalendar
import recurring_ical_events
import requests
from PIL import Image, ImageDraw, ImageFont, ImageOps

# --- config ----------------------------------------------------------------
KINDLE_W = int(os.environ.get("KINDLE_W", "1024"))
KINDLE_H = int(os.environ.get("KINDLE_H", "758"))
TZ = os.environ.get("TZ", "UTC")
TZINFO = zoneinfo.ZoneInfo(TZ)

# Visual options are server-side (container env) so the device just opens
# /dash.png with no query string. DASH_ROTATE spins the frame for sideways
# mounting (0/90/180/270); DASH_DARK inverts to light-on-black (always, or with
# "auto" from sunset to sunrise); DASH_WIDGETS picks which panels render, in order.
DASH_ROTATE = int(os.environ.get("DASH_ROTATE", "0"))


def dark_mode(text):
    """DASH_DARK as True, False, or "auto"."""
    text = text.strip().lower()
    return text if text == "auto" else text in ("1", "true", "yes", "on")


DASH_DARK = dark_mode(os.environ.get("DASH_DARK", "0"))
DASH_WIDGETS = [
    w.strip()
    for w in os.environ.get("DASH_WIDGETS", "clock,weather,forecast,agenda,sun,rain,usage,battery").split(",")
    if w.strip()
]
# The old "sunmoon" panel became "sun" (sunrise/sunset only) + "rain" (hourly
# rain chance); expand the legacy name so existing configs keep working.
DASH_WIDGETS = [n for w in DASH_WIDGETS for n in (("sun", "rain") if w == "sunmoon" else (w,))]

# Home Assistant (optional) — powers the agenda widget.
HA_BASE_URL = os.environ.get("HA_BASE_URL", "").rstrip("/")
HA_TOKEN = os.environ.get("HA_TOKEN", "")
# Comma list: the agenda merges every calendar into one time-sorted list.
HA_CALENDAR_ENTITIES = [
    c.strip() for c in os.environ.get("HA_CALENDAR_ENTITY", "").split(",") if c.strip()
]
# ICS calendars (optional) — comma list of iCal URLs, e.g. Google's "secret
# address in iCal format". They merge into the agenda with the HA calendars.
# Each URL is a secret (it gives read access to the calendar): never log it.
DASH_ICS_URLS = [u.strip() for u in os.environ.get("DASH_ICS_URLS", "").split(",") if u.strip()]
# Geo-IP (optional): dashboard.sh sends the Kindle's public IPv4 as ip=. The
# renderer looks it up at DASH_GEOIP_URL ("{ip}" = the address; the ipapi.co
# JSON format, free, no key). The same IP as the renderer's own public IPv4
# (DASH_PUBLIC_IP_URL, plain text) means home. DASH_GEOIP_URL= turns it off.
DASH_GEOIP_URL = os.environ.get("DASH_GEOIP_URL", "https://ipapi.co/{ip}/json/")
DASH_PUBLIC_IP_URL = os.environ.get("DASH_PUBLIC_IP_URL", "https://api.ipify.org")
# ipapi.co answers 429 to the default python-requests User-Agent. Send one.
DASH_GEOIP_USER_AGENT = os.environ.get("DASH_GEOIP_USER_AGENT", "kindle-dash")
# City search on the /location page (Open-Meteo geocoding, free, no key).
GEOCODING_URL = os.environ.get("GEOCODING_URL", "https://geocoding-api.open-meteo.com/v1/search")
# Weather, forecast, rain chance, and sunrise/sunset come from Open-Meteo (free,
# no key) at DASH_LAT/DASH_LON. RAIN_LAT/RAIN_LON are the old names (they set
# the location of the old rain fallback). Units stay fixed: metric or imperial.
OPEN_METEO_URL = os.environ.get("OPEN_METEO_URL", "https://api.open-meteo.com/v1/forecast")
DASH_LAT = os.environ.get("DASH_LAT") or os.environ.get("RAIN_LAT", "")
DASH_LON = os.environ.get("DASH_LON") or os.environ.get("RAIN_LON", "")
DASH_UNITS = os.environ.get("DASH_UNITS", "metric").lower()
# Old HA weather vars: the renderer ignores them and warns once at start.
OLD_WEATHER_VARS = ("HA_WEATHER_ENTITY", "HA_SUN_ENTITY")
FORECAST_DAYS = int(os.environ.get("FORECAST_DAYS", "3"))
RAIN_HOURS = int(os.environ.get("RAIN_HOURS", "12"))  # columns in the rain chart
MAX_EVENTS = int(os.environ.get("DASH_MAX_EVENTS", "4"))
EVENT_GRACE_MIN = int(os.environ.get("DASH_EVENT_GRACE_MIN", "15"))  # past-event hide delay
DASH_POLL_MIN = int(os.environ.get("DASH_POLL_MIN", "5"))  # weather + agenda refresh cadence

# Claude usage (optional) — fetched from the OAuth usage API; the short-lived
# access token is refreshed from a seeded refresh token (its OWN login — see
# SECURITY.md). Tokens persist to TOKEN_FILE so rotations survive restarts.
CLAUDE_REFRESH_TOKEN = os.environ.get("CLAUDE_REFRESH_TOKEN", "")
CLAUDE_CLIENT_ID = os.environ.get("CLAUDE_CLIENT_ID", "9d1c250a-e61b-44d9-88ed-5944d1962f5e")
CLAUDE_TOKEN_URL = os.environ.get("CLAUDE_TOKEN_URL", "https://api.anthropic.com/v1/oauth/token")
CLAUDE_USAGE_URL = os.environ.get("CLAUDE_USAGE_URL", "https://api.anthropic.com/api/oauth/usage")
# The usage endpoint puts requests with no claude-code-style User-Agent into an
# aggressively rate-limited bucket (persistent 429s). Send one.
CLAUDE_USER_AGENT = os.environ.get("CLAUDE_USER_AGENT", "claude-cli/2.1.179 (external, cli)")
CLAUDE_POLL_MIN = int(os.environ.get("CLAUDE_POLL_MIN", "15"))

STATE_DIR = os.environ.get("DASH_STATE_DIR", "/data")
STALE_AFTER_MIN = int(os.environ.get("CLAUDE_STALE_AFTER_MIN", "45"))
USAGE_FILE = os.path.join(STATE_DIR, "claude_usage.json")
TOKEN_FILE = os.path.join(STATE_DIR, "claude_tokens.json")
FONT_DIR = os.environ.get("DASH_FONT_DIR", "/usr/share/fonts/truetype/dejavu")

# Codex usage (optional) — ChatGPT-subscription quota via the same OAuth dance
# as Claude: a seeded refresh token (its OWN `codex login`, see SECURITY.md)
# mints short-lived access tokens, which rotate and persist to CODEX_TOKEN_FILE.
# account_id (the ChatGPT-Account-Id header) is read from the id_token JWT.
CODEX_REFRESH_TOKEN = os.environ.get("CODEX_REFRESH_TOKEN", "")
CODEX_CLIENT_ID = os.environ.get("CODEX_CLIENT_ID", "app_EMoamEEZ73f0CkXaXp7hrann")
CODEX_TOKEN_URL = os.environ.get("CODEX_TOKEN_URL", "https://auth.openai.com/oauth/token")
CODEX_USAGE_URL = os.environ.get("CODEX_USAGE_URL", "https://chatgpt.com/backend-api/wham/usage")
CODEX_ACCOUNT_ID = os.environ.get("CODEX_ACCOUNT_ID", "")  # optional override
CODEX_USER_AGENT = os.environ.get("CODEX_USER_AGENT", "codex_cli_rs/0.20.0")
CODEX_POLL_MIN = int(os.environ.get("CODEX_POLL_MIN", "15"))
CODEX_USAGE_FILE = os.path.join(STATE_DIR, "codex_usage.json")
CODEX_TOKEN_FILE = os.path.join(STATE_DIR, "codex_tokens.json")

# opencode Go usage (optional) — opencode exposes NO usage API (see WIDGETS.md),
# so this scrapes the Go dashboard HTML, authenticated by a browser `auth`
# cookie. The cookie expires (days) with no refresh path: when it dies the
# widget renders "(stale)" until OPENCODE_AUTH_COOKIE is re-seeded.
OPENCODE_WORKSPACE_ID = os.environ.get("OPENCODE_WORKSPACE_ID", "")
OPENCODE_AUTH_COOKIE = os.environ.get("OPENCODE_AUTH_COOKIE", "")
OPENCODE_GO_URL = os.environ.get("OPENCODE_GO_URL", "https://opencode.ai/workspace/{ws}/go")
OPENCODE_USER_AGENT = os.environ.get(
    "OPENCODE_USER_AGENT",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
)
OPENCODE_POLL_MIN = int(os.environ.get("OPENCODE_POLL_MIN", "15"))
OPENCODE_USAGE_FILE = os.path.join(STATE_DIR, "opencode_usage.json")

# OpenRouter monthly spend (optional) — sums usage_monthly (USD, current UTC
# month) over every key in the default workspace. Listing keys needs a
# MANAGEMENT key (it can also create/delete keys — see SECURITY.md). Keys
# deleted this month drop out of the sum. BYOK spend is not included.
OPENROUTER_MANAGEMENT_KEY = os.environ.get("OPENROUTER_MANAGEMENT_KEY", "")
OPENROUTER_KEYS_URL = os.environ.get("OPENROUTER_KEYS_URL", "https://openrouter.ai/api/v1/keys")
OPENROUTER_MONTH_BUDGET = float(os.environ.get("OPENROUTER_MONTH_BUDGET") or 0) or None
OPENROUTER_POLL_MIN = int(os.environ.get("OPENROUTER_POLL_MIN", "15"))
OPENROUTER_USAGE_FILE = os.path.join(STATE_DIR, "openrouter_usage.json")


@functools.lru_cache(maxsize=None)
def _font(bold, size):
    # Fonts are immutable for the process; cache so we don't re-read+parse the
    # TTF on every text call (render() asks for ~25 fonts a frame).
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    return ImageFont.truetype(os.path.join(FONT_DIR, name), int(size))


# --- location: the weather, the time zone, and the city line follow it ------
# A location is {"lat", "lon", "tz" (IANA name), "name", "source"}; source is
# "manual" (an override), "geoip" (the Kindle's public IP), or "home"
# (DASH_LAT/DASH_LON + TZ). The override and the last geo-IP location persist
# in LOCATION_FILE, so a restart or a failed lookup does not jump home. The
# last location expires after LAST_MAX_AGE.
LOCATION_FILE = os.path.join(STATE_DIR, "location.json")
LAST_MAX_AGE = 24 * 3600  # seconds; the ipapi.co terms allow 24 h at most


def valid_location(loc, source=None):
    """loc as a clean location dict (with `source` if given), or None if it is not one."""
    try:
        lat, lon = float(loc["lat"]), float(loc["lon"])
        zoneinfo.ZoneInfo(loc["tz"])
    except Exception:
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return {"lat": lat, "lon": lon, "tz": loc["tz"], "name": str(loc.get("name") or ""),
            "source": source or str(loc.get("source") or "")}


HOME = valid_location({"lat": DASH_LAT, "lon": DASH_LON, "tz": TZ}, "home")


def resolve_location(override, geo, last, home):
    """The current location: the override, else the geo-IP location, else the
    last known one, else home. Or None when none of them exists."""
    if override:
        return {**override, "source": "manual"}
    return geo or last or home


def load_location(path=None):
    """{"override", "last", "last_saved"} from the state file. The override is a
    location or None. The last location is None if it is older than
    LAST_MAX_AGE (the geo-IP terms allow no older copy)."""
    try:
        with open(path or LOCATION_FILE) as f:
            data = json.load(f)
    except Exception:
        data = {}
    if not isinstance(data, dict):  # valid JSON of a wrong type, e.g. null
        data = {}
    saved = data.get("last_saved")
    fresh = isinstance(saved, (int, float)) and time.time() - saved < LAST_MAX_AGE
    last = valid_location(data.get("last") or {}) if fresh else None
    return {"override": valid_location(data.get("override") or {}, "manual"),
            "last": last, "last_saved": saved if last else None}


def save_location(state, path=None):
    path = path or LOCATION_FILE
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, path)


LOCATION = load_location()
GEO_LOCATION = None  # geo-IP location of the Kindle's current IP, when known
# Set when the current location changes: data_poll_loop fetches at once.
POLL_WAKE = threading.Event()
# Every writer of the location holds this: request threads and background loops.
LOCATION_LOCK = threading.RLock()


def current_location():
    saved = LOCATION.get("last_saved") or 0
    last = LOCATION["last"] if time.time() - saved < LAST_MAX_AGE else None
    return resolve_location(LOCATION["override"], GEO_LOCATION, last, HOME)


def update_location(**changes):
    """Change the stored override and/or last location, persist them, and wake
    the data poll if the current location changed. A new last location gets
    the current time as last_saved, unless the change gives one."""
    global LOCATION
    if changes.get("last") and "last_saved" not in changes:
        changes["last_saved"] = time.time()
    with LOCATION_LOCK:
        before = current_location()
        LOCATION = {**LOCATION, **changes}
        try:
            save_location(LOCATION)
        except Exception as e:  # keep the change in memory; it is lost on restart
            print(f"[location] save failed: {e}", flush=True)
        if current_location() != before:
            POLL_WAKE.set()


def set_geo_location(geo, fetched=None):
    """Use geo as the Kindle's geo-IP location (None = not known), looked up at
    time fetched. A geo-IP location also becomes the last known one; home
    clears it, so a later failed lookup falls back to home. Wakes the data
    poll on a change."""
    global GEO_LOCATION
    with LOCATION_LOCK:
        before = current_location()
        GEO_LOCATION = geo
        if geo and geo["source"] == "geoip":
            update_location(last=geo, last_saved=fetched or time.time())
        elif geo:
            update_location(last=None, last_saved=None)
        if current_location() != before:
            POLL_WAKE.set()


def location_tz(loc):
    """Time zone of a location; TZ at home or with no location."""
    if not loc or loc["source"] == "home":
        return TZINFO
    return zoneinfo.ZoneInfo(loc["tz"])


def local_tz():
    """Time zone of the current location (see location_tz)."""
    return location_tz(current_location())


# --- geo-IP: where the Kindle is, from the public IP that dashboard.sh sends -
# The handler only records the IP (note_kindle_ip); geoip_loop does the slow
# lookups, so a slow API never delays a frame. Results are cached for each IP
# for GEOIP_CACHE_SEC (well under the 24 h that the ipapi.co terms allow).
GEOIP_CACHE_SEC = 12 * 3600
GEOIP_RETRY_SEC = 15 * 60  # after a failed lookup, for the same IP
OWN_IP_MIN_SEC = 60        # the shortest time between lookups of the renderer's own IP
KINDLE_IP = None
GEOIP_WAKE = threading.Event()
_GEOIP_CACHE = {}  # ip -> (fetched_at, location-or-None)
_OWN_IP = (0.0, None)  # (looked up at, the renderer's last known own public IP)


def public_ip(text):
    """text as a normalized public (global) IP address, or None."""
    try:
        ip = ipaddress.ip_address(str(text).strip())
    except ValueError:
        return None
    return str(ip) if ip.is_global else None


def note_kindle_ip(text):
    """Record the Kindle's public IP from a /dash.png request; wake the geo-IP
    lookup if it changed. A missing or bad value keeps the current location."""
    global KINDLE_IP
    ip = public_ip(text)
    if ip and ip != KINDLE_IP:
        KINDLE_IP = ip
        GEOIP_WAKE.set()


def parse_geoip(data):
    """A "geoip" location from an ipapi.co-style response, or None (error or no data)."""
    if not isinstance(data, dict) or data.get("error"):
        return None
    name = data.get("city") or data.get("region") or data.get("country_name") or ""
    return valid_location({"lat": data.get("latitude"), "lon": data.get("longitude"),
                           "tz": data.get("timezone"), "name": name}, "geoip")


def geoip_lookup(ip, now=None):
    """(location-or-None, fetched_at) for ip, from the cache or DASH_GEOIP_URL."""
    now = now or time.time()
    hit = _GEOIP_CACHE.get(ip)
    if hit and now - hit[0] < (GEOIP_CACHE_SEC if hit[1] else GEOIP_RETRY_SEC):
        return hit[1], hit[0]
    loc = None
    try:
        r = requests.get(DASH_GEOIP_URL.format(ip=ip), timeout=8,
                         headers={"User-Agent": DASH_GEOIP_USER_AGENT})
        r.raise_for_status()
        loc = parse_geoip(r.json())
        if not loc:
            print(f"[geoip] no location for {ip}: {r.json().get('reason', '')}", flush=True)
    except Exception as e:
        print(f"[geoip] lookup failed: {e}", flush=True)
    for k in [k for k, (t, _) in _GEOIP_CACHE.items() if now - t > GEOIP_CACHE_SEC]:
        del _GEOIP_CACHE[k]
    _GEOIP_CACHE[ip] = (now, loc)
    return loc, now


def own_public_ip(now=None):
    """The renderer's own public IPv4, looked up at most once in OWN_IP_MIN_SEC.
    A failed lookup gives the last known one, or None."""
    global _OWN_IP
    now = now or time.time()
    if now - _OWN_IP[0] < OWN_IP_MIN_SEC:
        return _OWN_IP[1]
    own = _OWN_IP[1]
    try:
        r = requests.get(DASH_PUBLIC_IP_URL, timeout=8)
        r.raise_for_status()
        own = public_ip(r.text) or own
    except Exception as e:
        print(f"[geoip] own IP lookup failed: {e}", flush=True)
    _OWN_IP = (now, own)
    return own


def locate(ip):
    """(location-or-None, fetched_at) for the Kindle at ip: home when ip is the
    renderer's own public IP (the home network), else the geo-IP location."""
    # The last known own IP first, then a new lookup: the ISP can change the
    # home IP, and the Kindle and the renderer see the change at different times.
    if HOME and (ip == _OWN_IP[1] or ip == own_public_ip()):
        return HOME, time.time()
    return geoip_lookup(ip)


def geoip_loop():
    while True:
        GEOIP_WAKE.clear()  # before the lookup: a new IP during it looks up again
        if KINDLE_IP:
            loc, fetched = locate(KINDLE_IP)
            set_geo_location(loc, fetched)
        # Wake on a new IP; else look again, after a failed lookup or for an expired entry.
        GEOIP_WAKE.wait(GEOIP_RETRY_SEC)


# --- Home Assistant helpers ------------------------------------------------
def _ha(method, path, body=None, **params):
    if not (HA_BASE_URL and HA_TOKEN):
        return None
    try:
        r = requests.request(
            method,
            f"{HA_BASE_URL}{path}",
            headers={"Authorization": f"Bearer {HA_TOKEN}"},
            params=params or None,
            json=body,
            timeout=8,
        )
        r.raise_for_status()
        return r.json()
    except Exception as e:
        print(f"[ha] {method} {path} failed: {e}", flush=True)
        return None


def _local(iso):
    """Parse an ISO timestamp to local tz, or None."""
    try:
        return datetime.fromisoformat(iso).astimezone(local_tz())
    except Exception:
        return None


# WMO weather code -> the HA condition names that draw_weather_icon and the
# weather line use (the same map as the HA Open-Meteo integration).
WMO_CONDITIONS = {
    0: "sunny", 1: "sunny", 2: "partlycloudy", 3: "cloudy", 45: "fog", 48: "fog",
    51: "rainy", 53: "rainy", 55: "rainy", 56: "snowy-rainy", 57: "snowy-rainy",
    61: "rainy", 63: "rainy", 65: "pouring", 66: "snowy-rainy", 67: "snowy-rainy",
    71: "snowy", 73: "snowy", 75: "snowy", 77: "snowy",
    80: "rainy", 81: "rainy", 82: "pouring", 85: "snowy", 86: "snowy",
    95: "lightning", 96: "lightning-rainy", 99: "lightning-rainy",
}


def wmo_condition(code, is_day=True):
    """HA condition name for a WMO weather code, or None. A clear night is 'clear-night'."""
    cond = WMO_CONDITIONS.get(code)
    if cond == "sunny" and not is_day:
        return "clear-night"
    return cond


def _num(v):
    return v if isinstance(v, (int, float)) else None


def parse_open_meteo(data, now=None, tz=None):
    """Weather, forecast, hourly rain, and sun from an Open-Meteo unixtime response.

    {"weather": (condition, temp, feels), "forecast": [(label, condition, hi, lo)]
    or None, "hourly": [(local_dt, rain_pct-or-None)] or None, "sun":
    (sunrise_dt, sunset_dt)}, or None if the response has no usable data. Sun
    times are the next sunrise and the next sunset after now, as HA's sun.sun
    gave them. Times are in tz (default: the current location's).
    """
    tz = tz or local_tz()
    now = now or datetime.now(tz)
    try:
        cur, daily, hourly = data["current"], data["daily"], data["hourly"]
    except Exception:
        return None
    try:
        weather = (
            wmo_condition(cur.get("weather_code"), cur.get("is_day", 1)),
            _num(cur.get("temperature_2m")),
            _num(cur.get("apparent_temperature")),
        )
    except Exception:
        weather = (None, None, None)
    try:
        days = zip(daily["time"], daily["weather_code"],
                   daily["temperature_2m_max"], daily["temperature_2m_min"])
        # Every day starts at midnight in the offset of now, also after a DST
        # change: with tz, a day after the autumn change is 23:00 the day before.
        day_tz = timezone(timedelta(seconds=data.get("utc_offset_seconds") or 0))
        forecast = [
            (datetime.fromtimestamp(t, day_tz).strftime("%a"), wmo_condition(code),
             _num(hi), _num(lo))
            for t, code, hi, lo in days
        ][:FORECAST_DAYS] or None
    except Exception:
        forecast = None
    try:
        hours = [
            (datetime.fromtimestamp(t, tz), round(p) if isinstance(p, (int, float)) else None)
            for t, p in zip(hourly["time"], hourly["precipitation_probability"])
        ] or None
    except Exception:
        hours = None
    try:
        def next_after(times):
            return next((datetime.fromtimestamp(t, tz) for t in times
                         if isinstance(t, (int, float)) and t > now.timestamp()), None)
        sun = (next_after(daily["sunrise"]), next_after(daily["sunset"]))
    except Exception:
        sun = (None, None)
    if weather[1] is None and not forecast and not hours and sun == (None, None):
        return None
    return {"weather": weather, "forecast": forecast, "hourly": hours, "sun": sun}


def fetch_open_meteo(loc):
    """Weather, forecast, hourly rain, and sun at location loc from Open-Meteo
    (see parse_open_meteo), or None."""
    if not loc:
        return None
    try:
        r = requests.get(
            OPEN_METEO_URL,
            params={
                "latitude": loc["lat"], "longitude": loc["lon"],
                "current": "temperature_2m,apparent_temperature,weather_code,is_day",
                "daily": "weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset",
                "hourly": "precipitation_probability",
                "temperature_unit": "fahrenheit" if DASH_UNITS == "imperial" else "celsius",
                "timezone": loc["tz"], "timeformat": "unixtime",
                # The forecast strip, tomorrow's sunrise after today's sunset,
                # and enough hours from now to fill RAIN_HOURS.
                "forecast_days": max(FORECAST_DAYS, 2, 1 + -(-RAIN_HOURS // 24)),
            },
            timeout=8,
        )
        r.raise_for_status()
        return parse_open_meteo(r.json(), tz=location_tz(loc))
    except Exception as e:
        print(f"[open-meteo] fetch failed: {e}", flush=True)
        return None


def _on_day(ev, day):
    """True if the all-day event ev is on day. Its end date is exclusive."""
    try:
        first = date.fromisoformat(ev["start"]["date"])
        end = date.fromisoformat((ev.get("end") or {}).get("date") or ev["start"]["date"])
    except Exception:
        return True  # no usable date: show it
    return first <= day < max(end, first + timedelta(days=1))


def parse_events(calendars, start):
    """Merge calendar event lists into [(shown_dt, HH:MM-or-'all day', summary)].

    Time-sorted, all-day events first. An event that is on more than one
    calendar (e.g. a meeting invite) shows once. A timed event that began
    before today (e.g. overnight) shows as '→HH:MM' (its end) with the all-day ones.
    An event with no title (e.g. from a free/busy-only share) shows as 'busy'.
    shown_dt is the time the label shows (None for 'all day'); visible_events()
    uses it to hide events that have passed. An all-day event of a different day
    is left out: away from home, the local day overlaps two days of the HA zone,
    and HA returns the all-day events of both.
    """
    out = {}
    for ev in (ev for data in calendars for ev in data):
        so = ev.get("start", {})
        summary = ev.get("summary") or "busy"  # free/busy-only shares have no title
        dt = _local(so.get("dateTime")) if "dateTime" in so else None
        if dt and dt < start:
            end = _local(ev.get("end", {}).get("dateTime"))
            if end and end < start + timedelta(days=1):
                out.setdefault((start, summary), (end, end.strftime("→%H:%M")))
            else:
                out.setdefault((start, summary), (None, "all day"))
        elif dt:
            out.setdefault((dt, summary), (dt, dt.strftime("%H:%M")))
        elif _on_day(ev, start.date()):
            out.setdefault((start, summary), (None, "all day"))
    rows = sorted(out.items(), key=lambda kv: (kv[0][0], kv[1][1] != "all day"))
    return [(at, lbl, s) for (_, s), (at, lbl) in rows]


def visible_events(events, now):
    """The first MAX_EVENTS agenda rows as [(label, summary)].

    A timed event hides EVENT_GRACE_MIN after its shown time (an 08:00 event
    shows until 08:15). This runs at render time, not in the data poll, so an
    event hides on time even between polls.
    """
    grace = timedelta(minutes=EVENT_GRACE_MIN)
    rows = [(lbl, s) for at, lbl, s in events if at is None or now <= at + grace]
    return rows[:MAX_EVENTS]


def parse_ics(text, start):
    """Events of one iCal feed between start and start + 1 day, or raise.

    Each event is in the HA calendar event format ({"start": {"dateTime"} or
    {"date"}, "end": ..., "summary"}), so parse_events merges ICS and HA
    calendars. Repeat events expand (RRULE, EXDATE, moved instances). A
    cancelled event is left out. A time with no zone is local time.
    """
    def when(prop):
        v = prop.dt if prop is not None else None
        if isinstance(v, datetime):
            return {"dateTime": (v if v.tzinfo else v.replace(tzinfo=local_tz())).isoformat()}
        if isinstance(v, date):
            return {"date": v.isoformat()}
        return {}

    cal = icalendar.Calendar.from_ical(text)
    return [
        {"start": when(ev.get("DTSTART")), "end": when(ev.get("DTEND")),
         "summary": str(ev.get("SUMMARY", ""))}
        for ev in recurring_ical_events.of(cal).between(start, start + timedelta(days=1))
        if str(ev.get("STATUS", "")).upper() != "CANCELLED"
    ]


def fetch_ics(n, url, start):
    """Today's events from the n-th DASH_ICS_URLS feed (see parse_ics), or None.

    The log names the feed by its number, never by its URL (a secret).
    """
    try:
        r = requests.get(url, timeout=15)
        r.raise_for_status()
        # The bytes, not r.text: iCal is UTF-8, but requests reads a text/*
        # response with no charset as Latin-1.
        return parse_ics(r.content, start)
    except requests.HTTPError as e:
        print(f"[ics] calendar {n} failed: HTTP {e.response.status_code}", flush=True)
    except Exception as e:
        print(f"[ics] calendar {n} failed: {type(e).__name__}", flush=True)
    return None


def fetch_events(now=None):
    """Today's events from every HA_CALENDAR_ENTITY and DASH_ICS_URLS feed (see
    parse_events), or None."""
    if not (HA_CALENDAR_ENTITIES or DASH_ICS_URLS):
        return None
    now = now or datetime.now(local_tz())
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    params = {"start": start.isoformat(), "end": (start + timedelta(days=1)).isoformat()}
    calendars = [_ha("GET", f"/api/calendars/{c}", **params) for c in HA_CALENDAR_ENTITIES]
    calendars += [fetch_ics(n, url, start) for n, url in enumerate(DASH_ICS_URLS, 1)]
    calendars = [data for data in calendars if data is not None]
    if not calendars:  # every fetch failed; [] is a real "nothing today"
        return None
    return parse_events(calendars, start)


# --- data cache: a background thread keeps render() free of network I/O ----
# render() runs on every GET /dash.png (~once a minute); doing the weather and
# calendar fetches there would block the response on serial network calls.
# Instead poll them in the background and have the widgets read this snapshot
# (rebound atomically, so a reader always sees one consistent dict).
# "location" is the location that the weather is for (the city line shows it).
NO_WEATHER = {"weather": (None, None, None), "forecast": None, "hourly": None, "sun": (None, None)}
DATA = {**NO_WEATHER, "events": None, "location": None}
SUN_FILE = os.path.join(STATE_DIR, "sun.json")


def load_sun():
    """(sunrise, sunset) from the state file, or (None, None)."""
    try:
        with open(SUN_FILE) as f:
            rise, sett = json.load(f)
        return datetime.fromtimestamp(rise, timezone.utc), datetime.fromtimestamp(sett, timezone.utc)
    except Exception:
        return None, None


def save_sun(sun):
    os.makedirs(os.path.dirname(SUN_FILE), exist_ok=True)
    tmp = SUN_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump([t.timestamp() for t in sun], f)
    os.replace(tmp, SUN_FILE)


# The last known (sunrise, sunset), for DASH_DARK=auto. Unlike DATA["sun"], a
# failed fetch or a restart keeps it, so the screen does not turn light at night.
LAST_SUN = load_sun()


def poll_once():
    global DATA, LAST_SUN
    loc = current_location()
    DATA = {**(fetch_open_meteo(loc) or NO_WEATHER), "events": fetch_events(), "location": loc}
    if all(DATA["sun"]) and DATA["sun"] != LAST_SUN:
        LAST_SUN = DATA["sun"]
        try:
            save_sun(LAST_SUN)
        except Exception as e:  # keep them in memory; they are lost on restart
            print(f"[sun] save failed: {e}", flush=True)


def is_dark(now=None):
    """True if the frame is light-on-black now. With DASH_DARK=auto: from sunset
    to sunrise, which is when the next sunrise comes before the next sunset.
    Light while no sun times are known."""
    if DASH_DARK != "auto":
        return DASH_DARK
    if not all(LAST_SUN):
        return False
    now = now or datetime.now(timezone.utc)
    day = timedelta(days=1)
    # A time in the past (no newer fetch yet) repeats each 24 h. A time in the
    # future stays as it is, also when it is more than 24 h away: the next
    # sunset can be, just after a sunset in spring.
    rise, sett = (t if t > now else t + day * ((now - t) // day + 1) for t in LAST_SUN)
    return rise < sett


def data_poll_loop():
    while True:
        POLL_WAKE.clear()  # before the fetch: a change during it polls again
        poll_once()
        POLL_WAKE.wait(DASH_POLL_MIN * 60)


# --- Claude usage: OAuth token refresh + usage fetch -----------------------
def read_usage(path=USAGE_FILE):
    try:
        with open(path) as f:
            d = json.load(f)
        stale = datetime.now(timezone.utc) - datetime.fromisoformat(d["updated"]) > timedelta(
            minutes=STALE_AFTER_MIN
        )
        return d, stale
    except Exception:
        return None, None


def _load_tokens():
    try:
        with open(TOKEN_FILE) as f:
            return json.load(f)
    except Exception:
        return {"refresh_token": CLAUDE_REFRESH_TOKEN, "access_token": "", "expires_at": 0}


def _save_tokens(tok):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = TOKEN_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(tok, f)
    os.replace(tmp, TOKEN_FILE)


def _refresh_access(tok):
    payload = {
        "grant_type": "refresh_token",
        "refresh_token": tok["refresh_token"],
        "client_id": CLAUDE_CLIENT_ID,
    }
    hdrs = {"User-Agent": CLAUDE_USER_AGENT}
    r = requests.post(CLAUDE_TOKEN_URL, json=payload, headers=hdrs, timeout=15)
    if r.status_code >= 400:  # some OAuth servers want form-encoding, not JSON
        r = requests.post(CLAUDE_TOKEN_URL, data=payload, headers=hdrs, timeout=15)
    r.raise_for_status()
    d = r.json()
    tok["access_token"] = d["access_token"]
    if d.get("refresh_token"):  # rotates — keep the new one or we lock ourselves out
        tok["refresh_token"] = d["refresh_token"]
    tok["expires_at"] = (
        datetime.now(timezone.utc) + timedelta(seconds=int(d.get("expires_in", 3600)))
    ).timestamp()
    _save_tokens(tok)
    return tok


def _access_token():
    tok = _load_tokens()
    if not tok.get("refresh_token"):
        raise RuntimeError("no refresh token seeded (CLAUDE_REFRESH_TOKEN)")
    if not tok.get("access_token") or tok.get("expires_at", 0) < datetime.now(timezone.utc).timestamp() + 120:
        tok = _refresh_access(tok)
    return tok["access_token"]


def parse_claude_usage(data, now=None):
    """Normalize one Claude usage payload without network or credential access."""
    now = now or datetime.now(timezone.utc)

    def fmt(iso):
        if not iso:
            return ""
        try:
            return datetime.fromisoformat(iso).astimezone(local_tz()).strftime("%b %d, %H:%M")
        except Exception:
            return ""

    s, w = data.get("five_hour") or {}, data.get("seven_day") or {}
    extra = data.get("extra_usage") or {}

    def pct(value):
        return round(value["utilization"]) if value.get("utilization") is not None else None

    return {
        "session_pct": pct(s), "session_reset": fmt(s.get("resets_at")),
        "week_pct": pct(w), "week_reset": fmt(w.get("resets_at")),
        "extra_enabled": bool(extra.get("is_enabled")),
        "extra_pct": pct(extra),
        "extra_used": extra.get("used_credits"),
        "extra_limit": extra.get("monthly_limit"),
        "extra_currency": extra.get("currency") or "USD",
        "updated": now.isoformat(),
    }


def fetch_usage_once():
    def get(token):
        return requests.get(
            CLAUDE_USAGE_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "anthropic-beta": "oauth-2025-04-20",
                "User-Agent": CLAUDE_USER_AGENT,
            },
            timeout=15,
        )

    r = get(_access_token())
    if r.status_code == 401:
        r = get(_refresh_access(_load_tokens())["access_token"])
    r.raise_for_status()
    return parse_claude_usage(r.json())


def usage_poll_loop():
    while True:
        try:
            rec = fetch_usage_once()
            os.makedirs(STATE_DIR, exist_ok=True)
            with open(USAGE_FILE, "w") as f:
                json.dump(rec, f)
            print(f"[usage] session={rec['session_pct']}% week={rec['week_pct']}%", flush=True)
        except Exception as e:
            print(f"[usage] fetch failed: {e}", flush=True)
        time.sleep(CLAUDE_POLL_MIN * 60)


def _usage_poll(fetch_once, path, label, interval_min):
    """Generic poll loop: fetch a usage record and cache it to `path`."""
    while True:
        try:
            rec = fetch_once()
            os.makedirs(STATE_DIR, exist_ok=True)
            with open(path, "w") as f:
                json.dump(rec, f)
            print(f"[{label}] ok", flush=True)
        except Exception as e:
            print(f"[{label}] fetch failed: {e}", flush=True)
        time.sleep(interval_min * 60)


def _reset_fmt(seconds=None, at=None, now=None):
    """Format a reset time (relative seconds, or absolute epoch) as local text."""
    try:
        if seconds is not None:
            dt = (now or datetime.now(timezone.utc)) + timedelta(seconds=int(seconds))
        elif at is not None:
            v = float(at)
            if v > 2_000_000_000_000:  # milliseconds, not seconds
                v /= 1000.0
            dt = datetime.fromtimestamp(v, timezone.utc)
        else:
            return ""
        return dt.astimezone(local_tz()).strftime("%b %d, %H:%M")
    except Exception:
        return ""


# --- Codex usage: OAuth token refresh + ChatGPT-subscription usage fetch ----
def _jwt_account_id(id_token):
    """Pull chatgpt_account_id out of the OAuth id_token JWT payload."""
    try:
        payload = id_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        return (data.get("https://api.openai.com/auth") or {}).get("chatgpt_account_id")
    except Exception:
        return None


def _codex_load_tokens():
    try:
        with open(CODEX_TOKEN_FILE) as f:
            return json.load(f)
    except Exception:
        return {"refresh_token": CODEX_REFRESH_TOKEN, "access_token": "",
                "expires_at": 0, "account_id": CODEX_ACCOUNT_ID}


def _codex_save_tokens(tok):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = CODEX_TOKEN_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(tok, f)
    os.replace(tmp, CODEX_TOKEN_FILE)


def _codex_refresh(tok):
    payload = {
        "grant_type": "refresh_token",
        "refresh_token": tok["refresh_token"],
        "client_id": CODEX_CLIENT_ID,
    }
    hdrs = {"User-Agent": CODEX_USER_AGENT}
    r = requests.post(CODEX_TOKEN_URL, json=payload, headers=hdrs, timeout=15)
    if r.status_code >= 400:  # some OAuth servers want form-encoding, not JSON
        r = requests.post(CODEX_TOKEN_URL, data=payload, headers=hdrs, timeout=15)
    r.raise_for_status()
    d = r.json()
    tok["access_token"] = d["access_token"]
    if d.get("refresh_token"):  # rotates — keep the new one or we lock ourselves out
        tok["refresh_token"] = d["refresh_token"]
    if d.get("id_token"):
        aid = _jwt_account_id(d["id_token"])
        if aid:
            tok["account_id"] = aid
    tok["expires_at"] = (
        datetime.now(timezone.utc) + timedelta(seconds=int(d.get("expires_in", 3600)))
    ).timestamp()
    _codex_save_tokens(tok)
    return tok


def _codex_token():
    tok = _codex_load_tokens()
    if not tok.get("refresh_token"):
        raise RuntimeError("no refresh token seeded (CODEX_REFRESH_TOKEN)")
    if not tok.get("access_token") or tok.get("expires_at", 0) < datetime.now(timezone.utc).timestamp() + 120:
        tok = _codex_refresh(tok)
    return tok


def parse_codex_usage(data, now=None):
    """Normalize one Codex usage payload without network or credential access."""
    now = now or datetime.now(timezone.utc)
    rl = data.get("rate_limit") or {}
    prim, sec = rl.get("primary_window") or {}, rl.get("secondary_window") or {}

    def pct(x):
        return round(x["used_percent"]) if x.get("used_percent") is not None else None

    def reset(x):
        return _reset_fmt(
            seconds=x.get("reset_after_seconds"), at=x.get("reset_at"), now=now
        )

    credits = data.get("credits") or {}
    windows = []
    for window in (prim, sec):
        seconds = window.get("limit_window_seconds")
        label = "5h" if seconds == 18_000 else "7d" if seconds == 604_800 else None
        if label and pct(window) is not None:
            windows.append({"label": label, "pct": pct(window), "reset": reset(window)})

    return {
        "windows": windows,
        "credit_balance": credits.get("balance") if credits.get("has_credits") else None,
        "credit_unlimited": bool(credits.get("unlimited")),
        "plan": data.get("plan_type"),
        "updated": now.isoformat(),
    }


def fetch_codex_usage_once():
    def get(tok):
        hdrs = {"Authorization": f"Bearer {tok['access_token']}", "User-Agent": CODEX_USER_AGENT}
        if tok.get("account_id"):
            hdrs["ChatGPT-Account-Id"] = tok["account_id"]
        return requests.get(CODEX_USAGE_URL, headers=hdrs, timeout=15)

    tok = _codex_token()
    r = get(tok)
    if r.status_code == 401:
        r = get(_codex_refresh(_codex_load_tokens()))
    r.raise_for_status()
    return parse_codex_usage(r.json())


# --- opencode Go usage: scrape the dashboard HTML (no API exists) -----------
def _oc_window(name, text):
    """Pull (usagePercent, resetInSec) out of a named dashboard usage object."""
    m = re.search(name + r'["\']?\s*:\s*(?:\$R\[\d+\]\s*=\s*)?\{([^{}]*)\}', text, re.S)
    if not m:
        return None, None
    body = m.group(1)

    def num(field):
        mm = re.search(field + r'["\']?\s*:\s*"?(-?\d+(?:\.\d+)?)"?', body)
        return float(mm.group(1)) if mm else None

    return num("usagePercent"), num("resetInSec")


def parse_opencode_usage(text, now=None):
    """Normalize one OpenCode dashboard response without network or cookies."""
    text = html.unescape(text).replace('\\"', '"').replace("\\u0022", '"')
    now = now or datetime.now(timezone.utc)
    rec: dict = {"updated": now.isoformat()}
    found = False
    for field, key in (("rollingUsage", "fivehr"), ("weeklyUsage", "week"), ("monthlyUsage", "month")):
        up, rs = _oc_window(field, text)
        if up is None:
            continue
        found = True
        rec[f"{key}_pct"] = round(up)
        rec[f"{key}_reset"] = _reset_fmt(seconds=rs, now=now) if rs else ""
    if not found:
        raise RuntimeError("no usage windows found (cookie expired or dashboard markup changed)")
    return rec


def fetch_opencode_once():
    url = OPENCODE_GO_URL.format(ws=OPENCODE_WORKSPACE_ID)
    cookie = OPENCODE_AUTH_COOKIE if "auth=" in OPENCODE_AUTH_COOKIE else f"auth={OPENCODE_AUTH_COOKIE}"
    r = requests.get(
        url,
        headers={"Cookie": cookie, "User-Agent": OPENCODE_USER_AGENT,
                 "Accept": "text/html,application/xhtml+xml"},
        timeout=15,
    )
    r.raise_for_status()
    return parse_opencode_usage(r.text)


# --- OpenRouter usage: sum this month's spend across all API keys ----------
def parse_openrouter_usage(keys, now=None):
    """Normalize a list of OpenRouter key objects without network or credentials."""
    now = now or datetime.now(timezone.utc)
    utc = now.astimezone(timezone.utc)
    # usage_monthly resets at 00:00 UTC on the 1st.
    nxt = datetime(utc.year + utc.month // 12, utc.month % 12 + 1, 1, tzinfo=timezone.utc)
    return {
        "month_usd": round(sum(float(k.get("usage_monthly") or 0) for k in keys), 2),
        "month_reset": _reset_fmt(at=nxt.timestamp()),
        "keys": len(keys),
        "updated": now.isoformat(),
    }


def fetch_openrouter_once():
    keys, seen = [], set()
    while True:
        r = requests.get(
            OPENROUTER_KEYS_URL,
            headers={"Authorization": f"Bearer {OPENROUTER_MANAGEMENT_KEY}"},
            params={"include_disabled": "true", "include_expired": "true", "offset": len(keys)},
            timeout=15,
        )
        r.raise_for_status()
        page = r.json().get("data")
        if not isinstance(page, list):
            raise RuntimeError("no key list in response")
        # Stop on an empty page, or on one with no new keys (offset ignored).
        new = [k for k in page if k.get("hash") not in seen]
        if not new:
            break
        seen.update(k.get("hash") for k in new)
        keys += new
    return parse_openrouter_usage(keys)


# --- drawing primitives ----------------------------------------------------
def draw_weather_icon(dr, cx, cy, r, cond):
    """Filled grayscale weather glyph centred at (cx, cy), scale r, by condition."""
    c = (cond or "").lower()
    B = 0
    lw = max(2, int(r * 0.12))

    def cloud(ox, oy, s):
        dr.ellipse((ox - 1.7 * s, oy - 0.1 * s, ox - 0.1 * s, oy + 1.1 * s), fill=B)
        dr.ellipse((ox - 0.7 * s, oy - 0.8 * s, ox + 0.9 * s, oy + 0.9 * s), fill=B)
        dr.ellipse((ox + 0.1 * s, oy - 0.2 * s, ox + 1.7 * s, oy + 1.1 * s), fill=B)
        dr.rectangle((ox - 1.5 * s, oy + 0.4 * s, ox + 1.5 * s, oy + 1.1 * s), fill=B)

    def sun(ox, oy, rad):
        for k in range(8):
            a = k * math.pi / 4
            dr.line(
                (ox + math.cos(a) * rad * 1.25, oy + math.sin(a) * rad * 1.25,
                 ox + math.cos(a) * rad * 1.75, oy + math.sin(a) * rad * 1.75),
                fill=B, width=lw,
            )
        dr.ellipse((ox - rad, oy - rad, ox + rad, oy + rad), fill=B)

    def streaks(ox, oy, s, dots):
        for i in range(3):
            x = ox - 0.6 * s + i * 0.6 * s
            if dots:
                dr.ellipse((x - 0.09 * s, oy, x + 0.09 * s, oy + 0.18 * s), fill=B)
            else:
                dr.line((x, oy, x - 0.18 * s, oy + 0.7 * s), fill=B, width=lw)

    if "night" in c and "cloud" not in c and "rain" not in c:
        dr.ellipse((cx - r, cy - r, cx + r, cy + r), fill=B)
        dr.ellipse((cx - r + 0.5 * r, cy - r - 0.1 * r, cx + r + 0.6 * r, cy + r - 0.1 * r), fill=255)
    elif "sun" in c or "clear" in c:
        sun(cx, cy, r * 0.6)
    elif "partly" in c:
        sun(cx - 0.3 * r, cy - 0.35 * r, r * 0.42)
        cloud(cx + 0.2 * r, cy + 0.15 * r, r * 0.5)
    elif "rain" in c or "pour" in c or "drizzle" in c or "hail" in c:
        cloud(cx, cy - 0.25 * r, r * 0.55)
        streaks(cx, cy + 0.9 * r, r, dots=False)
    elif "snow" in c:
        cloud(cx, cy - 0.25 * r, r * 0.55)
        streaks(cx, cy + 0.95 * r, r, dots=True)
    elif "fog" in c or "mist" in c or "haz" in c:
        for i in range(4):
            yy = cy - 0.55 * r + i * 0.4 * r
            dr.line((cx - r, yy, cx + r, yy), fill=B, width=lw)
    elif "light" in c or "thunder" in c:
        cloud(cx, cy - 0.25 * r, r * 0.55)
        dr.polygon(
            [(cx, cy + 0.7 * r), (cx - 0.25 * r, cy + 1.4 * r), (cx, cy + 1.3 * r),
             (cx - 0.1 * r, cy + 1.9 * r), (cx + 0.3 * r, cy + 1.0 * r), (cx + 0.05 * r, cy + 1.1 * r)],
            fill=B,
        )
    else:
        cloud(cx, cy, r * 0.6)


def _trunc(d, s, font, avail):
    if d.textlength(s, font=font) <= avail:
        return s
    while s and d.textlength(s + "…", font=font) > avail:
        s = s[:-1]
    return s + "…"


def _usage_block(d, box, title, rows, stale):
    """Draw a titled column of labeled % bars. rows = [(label, pct, reset)].

    A row may add a 4th item, the bar fill %, to fill the bar without printing
    a % (OpenRouter shows USD text over a budget bar).
    """
    x, y, w, h = box
    d.text((x, y), title + ("  (stale)" if stale else ""), font=_font(True, h * 0.12), fill=0)
    yy = y + h * 0.2
    if not rows:
        d.text((x, yy), "usage n/a", font=_font(False, h * 0.11), fill=0)
        return
    lf, sf = _font(False, h * 0.09), _font(False, h * 0.075)
    # Uniform pitch across columns (not h/len(rows)) so a 2-row provider's bars
    # line up with a 3-row one's instead of stretching to fill the column.
    rh = (h - (yy - y)) / USAGE_ROWS
    bh = min(rh * 0.34, h * 0.1)
    bx0, bx1 = x + w * 0.33, x + w * 0.97
    for i, (label, pct, reset, *bar) in enumerate(rows):
        ry = yy + i * rh
        d.text((x, ry), label, font=lf, fill=0)
        bar_pct = bar[0] if bar else pct
        if bar_pct is not None:
            fraction = max(0, min(1, bar_pct / 100))
            inner_x0, inner_x1 = bx0 + 3, bx1 - 3
            inner_width = inner_x1 - inner_x0
            fill_width = max(1, round(inner_width * fraction)) if fraction else 0
            if fill_width:
                d.rectangle(
                    (inner_x0, ry + 3, inner_x0 + fill_width - 1, ry + bh - 3),
                    fill=0,
                )
        d.rectangle((bx0, ry, bx1, ry + bh), outline=0, width=3)
        line = f"{pct}%" if pct is not None else ""
        if reset:
            line += ("  ·  " if line else "") + reset
        if not line:
            line = "—"
        d.text((bx0, ry + bh + h * 0.01), _trunc(d, line, sf, bx1 - bx0), font=sf, fill=0)


def parse_battery(q):
    """(pct, charging) from the device's ?battery=&charging= query, or None."""
    try:
        pct = int(q["battery"][0])
    except (KeyError, ValueError):
        return None
    if not 0 <= pct <= 100:
        return None
    return pct, q.get("charging", ["0"])[0] == "1"


# --- widgets: each draws inside box = (x, y, w, h) -------------------------
def w_clock(d, box):
    x, y, w, h = box
    now = datetime.now(local_tz())
    d.text((x, y), now.strftime("%H:%M"), font=_font(True, h * 0.62), fill=0)
    d.text((x, y + h * 0.66), now.strftime("%a - %d/%m/%Y"), font=_font(False, h * 0.2), fill=0)


def w_weather(d, box, right=None):
    """Icon, feels-like temperature (big), condition with the actual
    temperature (small), and the city line away from home (see
    location_label). With no feels-like value, the actual temperature is the
    big number. The big number ends left of `right` (default: the box edge):
    its font shrinks for a long reading like 100° or -10°, so it never runs
    into the battery that shares its row."""
    x, y, w, h = box
    cond, temp, feels = DATA["weather"]
    r = h * 0.32
    cx, cy = x + r * 1.5, y + h * 0.42
    big = temp if feels is None else feels
    draw_weather_icon(d, cx, cy, r, cond if big is not None else "cloudy")
    tx = cx + r + 16
    if big is not None:
        t = f"{round(big)}°"
        size = h * 0.6
        # Keep the full-size baseline, so a smaller font stays on the same line.
        base = y + _font(True, size).getmetrics()[0]
        limit = (x + w if right is None else right) - tx
        while size > h * 0.3 and d.textlength(t, font=_font(True, size)) > limit:
            size -= 1
        d.text((tx, base), t, font=_font(True, size), fill=0, anchor="ls")
        sub = cond or ""
        if feels is not None and temp is not None:
            sub = (sub + f"  actual {round(temp)}°").strip()
        d.text((tx, y + h * 0.62), sub, font=_font(False, h * 0.16), fill=0)
    else:
        d.text((tx, y + h * 0.3), "weather n/a", font=_font(False, h * 0.18), fill=0)
    label = location_label(DATA.get("location"))
    if label:
        f = _font(False, h * 0.13)
        d.text((tx, y + h * 0.82), _trunc(d, label, f, x + w - tx), font=f, fill=0)


def location_label(loc):
    """The city line under the weather: the name ('(manual)' for an override),
    or '' at home, where the dashboard looks as it did before travel support."""
    if not loc or loc["source"] == "home":
        return ""
    name = loc["name"] or f"{loc['lat']:.2f}, {loc['lon']:.2f}"
    return f"{name} (manual)" if loc["source"] == "manual" else name


def w_forecast(d, box):
    x, y, w, h = box
    days = DATA["forecast"]
    if not days:
        return
    cw = w / len(days)
    for i, (label, cond, hi, lo) in enumerate(days):
        cx = x + cw * (i + 0.5)
        d.text((cx - cw * 0.4, y), label, font=_font(True, h * 0.16), fill=0)
        draw_weather_icon(d, cx, y + h * 0.42, h * 0.16, cond)
        t = f"{round(hi)}°" if hi is not None else "—"
        if lo is not None:
            t += f"/{round(lo)}"
        d.text((cx - cw * 0.4, y + h * 0.74), t, font=_font(False, h * 0.16), fill=0)


def w_agenda(d, box):
    x, y, w, h = box
    d.text((x, y), "TODAY", font=_font(True, h * 0.14), fill=0)
    yy = y + h * 0.2
    events = DATA["events"]
    f = _font(False, h * 0.13)
    if events is None:
        d.text((x, yy), "no calendar", font=f, fill=0)
        return
    events = visible_events(events, datetime.now(local_tz()))
    if not events:
        d.text((x, yy), "nothing scheduled", font=f, fill=0)
        return
    tcol = w * 0.28
    for label, summary in events:
        d.text((x, yy), label, font=f, fill=0)
        d.text((x + tcol, yy), _trunc(d, summary, f, w - tcol), font=f, fill=0)
        yy += h * 0.17


def w_sun(d, box):
    x, y, w, h = box
    rise, sett = DATA["sun"]
    f = _font(False, h * 0.62)
    d.text((x, y), "SUN", font=_font(True, h * 0.62), fill=0)
    d.text((x + w * 0.14, y), f"^ {rise.strftime('%H:%M')}" if rise else "^ --", font=f, fill=0)
    d.text((x + w * 0.36, y), f"v {sett.strftime('%H:%M')}" if sett else "v --", font=f, fill=0)


def w_rain(d, box):
    """Hour-by-hour rain probability: one bar per hour, % above, hour below."""
    x, y, w, h = box
    d.text((x, y), "RAIN CHANCE", font=_font(True, h * 0.14), fill=0)
    f = _font(False, h * 0.14)
    now = datetime.now(local_tz()).replace(minute=0, second=0, microsecond=0)
    hours = [(dt, pct) for dt, pct in DATA["hourly"] or [] if dt >= now][:RAIN_HOURS]
    if not hours:
        d.text((x, y + h * 0.25), "rain n/a", font=f, fill=0)
        return
    # Fixed pitch (not w/len(hours)) so bars keep their width when the source
    # returns fewer hours than RAIN_HOURS.
    cw = w / RAIN_HOURS
    bw = cw * 0.6
    top, base = y + h * 0.40, y + h * 0.80
    # Shrink the value font until the widest label ("100%") fits its column.
    vf = f
    while vf.size > 8 and d.textlength("100%", font=vf) > cw * 0.92:
        vf = _font(False, vf.size - 1)
    for i, (dt, pct) in enumerate(hours):
        cx = x + cw * (i + 0.5)
        d.rectangle((cx - bw / 2, top, cx + bw / 2, base), outline=0, width=1)  # 100% track
        if pct:
            d.rectangle((cx - bw / 2, base - (base - top) * min(pct, 100) / 100, cx + bw / 2, base), fill=0)
        label = "—" if pct is None else f"{pct}%"
        d.text((cx, y + h * 0.22), label, font=vf, fill=0, anchor="ma")
        d.text((cx, base + h * 0.05), dt.strftime("%H"), font=f, fill=0, anchor="ma")
    d.line((x, base, x + cw * len(hours), base), fill=0, width=2)


def _battery_layout(d, box, pct):
    """w_battery geometry: (glyph left, glyph right, text right, text font, text left)."""
    x, y, w, h = box
    nub = h * 0.7 * 0.15
    bx1 = x + w - nub
    bx0 = bx1 - h * 0.7 * 1.9
    f = _font(False, h * 0.75)
    tx = bx0 - h * 0.3
    return bx0, bx1, tx, f, tx - d.textlength(f"{pct}%", font=f)


def battery_left(d, box, battery):
    """Left edge of what w_battery draws (the bolt or the text), or None."""
    if battery is None:
        return None
    pct, charging = battery
    h = box[3]
    left = _battery_layout(d, box, pct)[4]
    return left - h * 0.2 - h * 0.4 if charging else left


def w_battery(d, box, battery=None):
    """Kindle battery, right-aligned: "82%" and a small filled battery glyph.

    battery = (pct, charging) from the request (see parse_battery). Nothing is
    drawn when the device does not send it. A bolt shows while it charges.
    """
    if battery is None:
        return
    pct, charging = battery
    x, y, w, h = box
    cy = y + h / 2
    lw = max(2, round(h * 0.09))
    bh = h * 0.7
    nub = bh * 0.15
    bx0, bx1, tx, f, left = _battery_layout(d, box, pct)
    d.rectangle((bx0, cy - bh / 2, bx1, cy + bh / 2), outline=0, width=lw)
    d.rectangle((bx1, cy - bh * 0.22, bx1 + nub, cy + bh * 0.22), fill=0)
    gap = lw + 2
    fill = round((bx1 - bx0 - 2 * gap) * pct / 100)
    if fill:
        d.rectangle((bx0 + gap, cy - bh / 2 + gap, bx0 + gap + fill - 1, cy + bh / 2 - gap), fill=0)
    d.text((tx, cy), f"{pct}%", font=f, fill=0, anchor="rm")
    if charging:
        bw, bolt_h = h * 0.4, h * 0.7
        ox = left - h * 0.2 - bw
        oy = cy - bolt_h / 2
        pts = [(0.6, 0), (0, 0.55), (0.45, 0.55), (0.35, 1), (1, 0.4), (0.55, 0.4)]
        d.polygon([(ox + px * bw, oy + py * bolt_h) for px, py in pts], fill=0)


def _rows(usage, keys):
    """Build _usage_block rows [(label, pct, reset)] from a cached usage dict."""
    return [(label, usage.get(f"{k}_pct"), usage.get(f"{k}_reset", "")) for label, k in keys]


def w_usage(d, box):
    usage, stale = read_usage()
    rows = _rows(usage, [("5h", "session"), ("7d", "week")]) if usage else []
    _usage_block(d, box, "Claude", rows, stale)


def w_codex(d, box):
    usage, stale = read_usage(CODEX_USAGE_FILE)
    rows = [
        (window["label"], window.get("pct"), window.get("reset", ""))
        for window in (usage or {}).get("windows", [])
    ]
    if usage and usage.get("credit_unlimited"):
        rows.append(("Credits", None, "unlimited"))
    elif usage and usage.get("credit_balance") is not None:
        rows.append(("Credits", None, f"{usage['credit_balance']} left"))
    _usage_block(d, box, "Codex", rows, stale)


def w_opencode(d, box):
    usage, stale = read_usage(OPENCODE_USAGE_FILE)
    keys = [("5h", "fivehr"), ("Week", "week"), ("Month", "month")]
    _usage_block(d, box, "opencode", _rows(usage, keys) if usage else [], stale)


def w_openrouter(d, box):
    usage, stale = read_usage(OPENROUTER_USAGE_FILE)
    rows = []
    if usage:
        spend, budget = usage["month_usd"], OPENROUTER_MONTH_BUDGET
        text = f"${spend:.2f}" + (f" / ${budget:g}" if budget else "")
        if usage.get("month_reset"):
            text += f"  ·  {usage['month_reset']}"
        rows.append(("Month", None, text, round(100 * spend / budget) if budget else None))
    _usage_block(d, box, "OpenRouter", rows, stale)


WIDGET_FNS = {
    "clock": w_clock, "weather": w_weather, "agenda": w_agenda,
    "forecast": w_forecast, "sun": w_sun, "rain": w_rain,
    "usage": w_usage, "codex": w_codex, "opencode": w_opencode,
    "openrouter": w_openrouter, "battery": w_battery,
}
# Providers that share the bottom usage strip (split into columns, in order).
USAGE_NAMES = ("usage", "codex", "opencode", "openrouter")
# Row slots reserved per usage column = the most any provider shows (opencode =
# 3). Fixing this gives every column the same row pitch so bars align.
USAGE_ROWS = 3


def render(rotate=None, battery=None, dark=None):
    # rotate: None → use DASH_ROTATE (the container setting). A ?rotate= query
    # can still override per-request, but the device never needs to.
    # battery: (pct, charging) the device sent with this request, or None.
    # dark: light-on-black or not; None → is_dark().
    if rotate is None:
        rotate = DASH_ROTATE
    if dark is None:
        dark = is_dark()
    W, H = KINDLE_W, KINDLE_H
    img = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(img)
    pad = max(16, W // 42)

    # --- layout grid: box per widget name; DASH_WIDGETS picks which to draw.
    # Widgets are isolated — one that raises is logged and skipped, never taking
    # down the whole frame.
    hdr_h = H * 0.20
    mid_y, mid_b = H * 0.26, H * 0.60
    mid = W * 0.52
    rcol = W - mid - pad
    midrow = mid_b - mid_y
    boxes = {
        "clock": (pad, pad, mid - pad, hdr_h),
        "weather": (mid, pad, rcol, hdr_h),
        "agenda": (pad, mid_y, mid - 2 * pad, midrow),
        "forecast": (mid, mid_y, rcol, midrow * 0.42),
        "sun": (mid, mid_y + midrow * 0.46, rcol, midrow * 0.1),
        "rain": (mid, mid_y + midrow * 0.6, rcol, midrow * 0.4),
        # small, in the top-right corner above the weather
        "battery": (W - pad - W * 0.2, pad, W * 0.2, H * 0.034),
    }
    # The bottom strip is the usage zone: split it into equal columns, one per
    # enabled usage provider (Claude / Codex / opencode), in DASH_WIDGETS order.
    strip_y = mid_b + 2 * pad
    usage_on = [n for n in DASH_WIDGETS if n in USAGE_NAMES]
    if usage_on:
        # Equal columns with even gutters, spanning pad‥W-pad exactly. Width is
        # proportional to the provider count (1 provider = full width, etc.).
        n = len(usage_on)
        cw = (W - 2 * pad - pad * (n - 1)) / n
        for i, name in enumerate(usage_on):
            boxes[name] = (pad + i * (cw + pad), strip_y, cw, H - strip_y - pad)
    # The battery shares the top row with the temperature: the temperature
    # stops half a pad left of it.
    temp_right = None
    if "battery" in DASH_WIDGETS:
        try:
            left = battery_left(d, boxes["battery"], battery)
        except Exception as e:  # same isolation as the widget loop below
            print(f"[widget] battery failed: {e}", flush=True)
            left = None
        if left is not None:
            temp_right = left - pad / 2
    extra = {"battery": (battery,), "weather": (temp_right,)}
    d.line((pad, H * 0.235, W - pad, H * 0.235), fill=0, width=2)
    d.line((pad, mid_b + pad, W - pad, mid_b + pad), fill=0, width=2)
    for name in DASH_WIDGETS:
        fn, box = WIDGET_FNS.get(name), boxes.get(name)
        if not (fn and box):
            continue
        try:
            fn(d, box, *extra.get(name, ()))
        except Exception as e:
            print(f"[widget] {name} failed: {e}", flush=True)

    if dark:
        img = ImageOps.invert(img)  # light-on-black for e-ink dark mode
    if rotate in (90, 180, 270):
        img = img.rotate(rotate, expand=True)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# --- /location page: set the location by hand (no auth, see SECURITY.md) ---
def parse_geocoding(data):
    """Up to 5 matches [{"lat", "lon", "tz", "name", "region"}] from an
    Open-Meteo geocoding response; [] for no match. A match with no valid
    time zone is left out."""
    out = []
    for r in (data or {}).get("results") or []:
        loc = valid_location({"lat": r.get("latitude"), "lon": r.get("longitude"),
                              "tz": r.get("timezone"), "name": r.get("name")}, "manual")
        if loc and loc["name"]:
            region = ", ".join(str(p) for p in (r.get("admin1"), r.get("country")) if p)
            out.append({**loc, "region": region})
    return out[:5]


def search_cities(q):
    """City matches for q (see parse_geocoding), or None if the search failed."""
    try:
        r = requests.get(GEOCODING_URL, params={"name": q, "count": 5, "format": "json"}, timeout=8)
        r.raise_for_status()
        return parse_geocoding(r.json())
    except Exception as e:
        print(f"[geocoding] search failed: {e}", flush=True)
        return None


def location_page(loc, q="", results=None):
    """The /location HTML: the current location, a city search, and the
    search results (None = the search failed). Plain HTML, no JavaScript."""
    e = html.escape
    if not loc:
        now = "no location (set DASH_LAT/DASH_LON, or search below)"
    elif loc["source"] == "home":
        now = "home"
    else:
        how = {"manual": "manual override", "geoip": "from the Kindle's IP"}.get(loc["source"], "")
        now = f"{e(loc['name'] or 'unnamed place')} — {how}"
    if loc:
        now += f"<br><small>{loc['lat']:.4f}, {loc['lon']:.4f} · {e(loc['tz'])}</small>"
    rows = ""
    if q and results is None:
        rows = "<p>The search failed. Try again.</p>"
    elif q and not results:
        rows = f"<p>No match for “{e(q)}”.</p>"
    for r in results or []:
        rows += (
            '<form method="post" action="/location"><input type="hidden" name="action" value="set">'
            + "".join(f'<input type="hidden" name="{k}" value="{e(str(r[k]))}">'
                      for k in ("lat", "lon", "tz", "name"))
            + f'<button>{e(r["name"])}<br><small>{e(r["region"])} · {e(r["tz"])}</small></button></form>'
        )
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>kindle-dash location</title>
<style>body{{font-family:sans-serif;max-width:32em;margin:1em auto;padding:0 1em}}
input,button{{font-size:1em;padding:.5em}}form{{margin:.5em 0}}
button{{width:100%;text-align:left}}small{{color:#555}}</style></head>
<body><h1>Location</h1>
<p>Now: {now}</p>
<form method="post" action="/location"><input type="hidden" name="action" value="auto">
<button>Automatic location<br><small>clear the manual override</small></button></form>
<h2>Set a city</h2>
<form method="get" action="/location"><input name="q" value="{e(q)}" placeholder="City" required>
<input type="submit" value="Search"></form>
{rows}
</body></html>
"""


def location_post(form):
    """Apply a /location form ({name: [value]}): set or clear the override.
    Returns True, or False for a bad form."""
    action = form.get("action", [""])[0]
    if action == "auto":
        update_location(override=None)
        return True
    if action == "set":
        loc = valid_location({k: form.get(k, [""])[0] for k in ("lat", "lon", "tz", "name")}, "manual")
        if loc and loc["name"]:
            update_location(override=loc)
            return True
    return False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body=b"", ctype="text/html; charset=utf-8", headers=()):
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        if body:
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/location":
            q = parse_qs(url.query).get("q", [""])[0].strip()[:100]
            results = search_cities(q) if q else []
            self._send(200, location_page(current_location(), q, results).encode())
            return
        if self.path == "/healthz":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
            return
        if self.path.startswith("/dash.png"):
            q = parse_qs(urlparse(self.path).query)
            try:  # optional per-request override; device omits it and gets DASH_ROTATE
                rotate = int(q["rotate"][0]) if "rotate" in q else None
            except ValueError:
                rotate = None
            if DASH_GEOIP_URL:
                note_kindle_ip(q.get("ip", [""])[0])
            dark = is_dark()  # once: the header must match the frame
            try:
                png = render(rotate, parse_battery(q), dark)
            except Exception as e:
                print(f"[render] failed: {e}", flush=True)
                self.send_response(500)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Cache-Control", "no-store")
            # dashboard.sh does a full refresh when this changes.
            self.send_header("X-Dash-Dark", "1" if dark else "0")
            self.send_header("Content-Length", str(len(png)))
            self.end_headers()
            self.wfile.write(png)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        if urlparse(self.path).path != "/location":
            self._send(404)
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if not 0 <= n <= 4096:
            self._send(400, b"bad request", "text/plain")
            return
        form = parse_qs(self.rfile.read(n).decode("utf-8", "replace"))
        if not location_post(form):
            self._send(400, b"bad request", "text/plain")
            return
        # Post/redirect/get: a reload does not post again.
        self._send(303, headers=[("Location", "/location")])


if __name__ == "__main__":
    print(f"kindle-dash on :8080  ({KINDLE_W}x{KINDLE_H}, tz={TZ})", flush=True)
    for var in OLD_WEATHER_VARS:
        if os.environ.get(var):
            print(f"[config] {var} is ignored: weather and sun come from Open-Meteo "
                  "at DASH_LAT/DASH_LON", flush=True)
    if not HOME:
        print("[config] DASH_LAT/DASH_LON/TZ not valid: no home location for the weather", flush=True)
    threading.Thread(target=data_poll_loop, daemon=True).start()
    if DASH_GEOIP_URL:
        threading.Thread(target=geoip_loop, daemon=True).start()
    if CLAUDE_REFRESH_TOKEN or os.path.exists(TOKEN_FILE):
        threading.Thread(target=usage_poll_loop, daemon=True).start()
    if CODEX_REFRESH_TOKEN or os.path.exists(CODEX_TOKEN_FILE):
        threading.Thread(
            target=_usage_poll,
            args=(fetch_codex_usage_once, CODEX_USAGE_FILE, "codex", CODEX_POLL_MIN),
            daemon=True,
        ).start()
    if OPENCODE_WORKSPACE_ID and OPENCODE_AUTH_COOKIE:
        threading.Thread(
            target=_usage_poll,
            args=(fetch_opencode_once, OPENCODE_USAGE_FILE, "opencode", OPENCODE_POLL_MIN),
            daemon=True,
        ).start()
    if OPENROUTER_MANAGEMENT_KEY:
        threading.Thread(
            target=_usage_poll,
            args=(fetch_openrouter_once, OPENROUTER_USAGE_FILE, "openrouter", OPENROUTER_POLL_MIN),
            daemon=True,
        ).start()
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
