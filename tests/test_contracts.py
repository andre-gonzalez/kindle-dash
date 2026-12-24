import contextlib
import hashlib
import http.client
import io
import json
import os
import pathlib
import subprocess
import tempfile
import threading
import time
import unittest
import zoneinfo
from datetime import datetime, timedelta, timezone
from io import BytesIO
from unittest import mock

from PIL import Image, ImageDraw, ImageFont, ImageOps
from renderer import app
from tools.release_version import next_version, release_kind
from tools.update_servarr_pin import update_pin


ROOT = pathlib.Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures"


NOW = datetime(2026, 7, 19, 18, 0, tzinfo=timezone.utc)


class ParserContract(unittest.TestCase):
    def fixture_json(self, name):
        return json.loads((FIXTURES / name).read_text())

    def test_claude_fixture(self):
        result = app.parse_claude_usage(
            self.fixture_json("claude-usage.json"), now=NOW
        )
        self.assertEqual(result["session_pct"], 42)
        self.assertEqual(result["week_pct"], 63)
        self.assertEqual(result["extra_pct"], 12)
        self.assertEqual(result["updated"], NOW.isoformat())

    def test_codex_fixture(self):
        result = app.parse_codex_usage(
            self.fixture_json("codex-usage.json"), now=NOW
        )
        self.assertEqual(
            [(item["label"], item["pct"]) for item in result["windows"]],
            [("5h", 25), ("7d", 50)],
        )
        self.assertEqual(result["credit_balance"], 17)
        self.assertEqual(result["updated"], NOW.isoformat())

    def test_opencode_fixture(self):
        result = app.parse_opencode_usage(
            (FIXTURES / "opencode-usage.html").read_text(), now=NOW
        )
        self.assertEqual(
            (result["fivehr_pct"], result["week_pct"], result["month_pct"]),
            (31, 53, 70),
        )
        self.assertEqual(result["updated"], NOW.isoformat())

    def test_opencode_markup_drift_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, "no usage windows found"):
            app.parse_opencode_usage("<html>changed dashboard</html>", now=NOW)

    def test_openrouter_fixture_sums_month_across_keys(self):
        keys = self.fixture_json("openrouter-keys.json")["data"]
        with mock.patch.object(app, "TZINFO", timezone.utc):
            result = app.parse_openrouter_usage(keys, now=NOW)
        # Disabled keys count; BYOK spend does not.
        self.assertEqual(result["month_usd"], 12.4)
        self.assertEqual(result["keys"], 2)
        self.assertEqual(result["month_reset"], "Aug 01, 00:00")
        self.assertEqual(result["updated"], NOW.isoformat())

    def test_openrouter_december_resets_in_january(self):
        with mock.patch.object(app, "TZINFO", timezone.utc):
            result = app.parse_openrouter_usage(
                [], now=datetime(2026, 12, 31, 23, 0, tzinfo=timezone.utc)
            )
        self.assertEqual(result["month_usd"], 0)
        self.assertEqual(result["month_reset"], "Jan 01, 00:00")

    def test_openrouter_fetch_pages_until_no_new_keys(self):
        keys = self.fixture_json("openrouter-keys.json")["data"]
        pages = [{"data": keys[:1]}, {"data": keys[1:]}, {"data": []}]
        with mock.patch.object(app, "requests") as req:
            req.get.return_value.json.side_effect = pages
            result = app.fetch_openrouter_once()
        self.assertEqual(result["month_usd"], 12.4)
        offsets = [c.kwargs["params"]["offset"] for c in req.get.call_args_list]
        self.assertEqual(offsets, [0, 1, 2])
        params = req.get.call_args.kwargs["params"]
        self.assertEqual(
            (params["include_disabled"], params["include_expired"]), ("true", "true")
        )

    def test_openrouter_fetch_stops_when_offset_is_ignored(self):
        keys = self.fixture_json("openrouter-keys.json")["data"]
        with mock.patch.object(app, "requests") as req:
            req.get.return_value.json.return_value = {"data": keys}
            result = app.fetch_openrouter_once()
        self.assertEqual(result["keys"], 2)
        self.assertEqual(req.get.call_count, 2)

    def test_openrouter_unexpected_response_fails_closed(self):
        with mock.patch.object(app, "requests") as req:
            req.get.return_value.json.return_value = {"error": {"code": 403}}
            with self.assertRaisesRegex(RuntimeError, "no key list"):
                app.fetch_openrouter_once()

    def test_open_meteo_fixture(self):
        sao_paulo = zoneinfo.ZoneInfo("America/Sao_Paulo")
        now = datetime(2026, 10, 29, 17, 0, tzinfo=sao_paulo)
        with mock.patch.object(app, "TZINFO", sao_paulo), mock.patch.object(app, "FORECAST_DAYS", 3):
            result = app.parse_open_meteo(self.fixture_json("open-meteo-forecast.json"), now=now)
        self.assertEqual(result["weather"], ("rainy", 18.7, 20.9))
        self.assertEqual(result["forecast"], [
            ("Thu", "rainy", 20.3, 16.3), ("Fri", "rainy", 25.6, 17.0), ("Sat", "sunny", 21.3, 15.7),
        ])
        self.assertEqual([pct for _, pct in result["hourly"]], [24, 30, 43, None])
        self.assertEqual(result["hourly"][0][0], datetime(2026, 10, 29, tzinfo=sao_paulo))
        # After today's sunrise: the next sunrise is tomorrow's, the sunset today's.
        rise, sett = result["sun"]
        self.assertEqual((rise.day, rise.strftime("%H:%M")), (30, "05:21"))
        self.assertEqual((sett.day, sett.strftime("%H:%M")), (29, "18:18"))
        self.assertIsNone(app.parse_open_meteo({}))

    def test_open_meteo_day_labels_after_the_autumn_clock_change(self):
        # Berlin on Sat 2026-10-24; the clocks change on Sunday. Open-Meteo gives
        # every day at midnight in the offset of now (+02:00).
        berlin = zoneinfo.ZoneInfo("Europe/Berlin")
        summer = timezone(timedelta(hours=2))
        data = self.fixture_json("open-meteo-forecast.json")
        data["utc_offset_seconds"] = 7200
        data["daily"]["time"] = [
            int(datetime(2026, 10, day, tzinfo=summer).timestamp()) for day in (24, 25, 26)
        ]
        with mock.patch.object(app, "TZINFO", berlin), mock.patch.object(app, "FORECAST_DAYS", 3):
            result = app.parse_open_meteo(data, now=datetime(2026, 10, 24, 12, tzinfo=berlin))
        self.assertEqual([day[0] for day in result["forecast"]], ["Sat", "Sun", "Mon"])

    def test_wmo_codes_map_to_ha_conditions(self):
        cases = {
            (0, 1): "sunny", (0, 0): "clear-night", (1, 0): "clear-night",
            (2, 0): "partlycloudy", (3, 1): "cloudy", (48, 1): "fog", (55, 1): "rainy",
            (65, 1): "pouring", (67, 1): "snowy-rainy", (75, 1): "snowy",
            (95, 1): "lightning", (99, 1): "lightning-rainy", (1234, 1): None,
        }
        for (code, is_day), cond in cases.items():
            self.assertEqual(app.wmo_condition(code, is_day), cond, code)

    def test_open_meteo_fetch_uses_the_location_and_units(self):
        with mock.patch.object(app, "requests") as req:
            self.assertIsNone(app.fetch_open_meteo(None))
        req.get.assert_not_called()
        tokyo = {"lat": 35.68, "lon": 139.69, "tz": "Asia/Tokyo", "name": "Tokyo", "source": "manual"}
        with (
            mock.patch.object(app, "DASH_UNITS", "imperial"),
            mock.patch.object(app, "requests") as req,
        ):
            req.get.return_value.json.return_value = self.fixture_json("open-meteo-forecast.json")
            result = app.fetch_open_meteo(tokyo)
        self.assertEqual(result["weather"][0], "rainy")
        # Times are in the location's zone, not the home TZ.
        self.assertEqual(result["hourly"][0][0].tzinfo, zoneinfo.ZoneInfo("Asia/Tokyo"))
        params = req.get.call_args.kwargs["params"]
        self.assertEqual((params["latitude"], params["longitude"]), (35.68, 139.69))
        self.assertEqual((params["timezone"], params["temperature_unit"]), ("Asia/Tokyo", "fahrenheit"))


LISBON = {"lat": 38.72, "lon": -9.14, "tz": "Europe/Lisbon", "name": "Lisbon", "source": "geoip"}
TOKYO = {"lat": 35.68, "lon": 139.69, "tz": "Asia/Tokyo", "name": "Tokyo", "source": "manual"}
HOME = {"lat": -23.55, "lon": -46.63, "tz": "America/Sao_Paulo", "name": "", "source": "home"}


class LocationContract(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(pathlib.Path(tmp.name, "location.json"))
        for name, value in {
            "LOCATION_FILE": self.path, "HOME": HOME, "GEO_LOCATION": None,
            "LOCATION": {"override": None, "last": None, "last_saved": None},
            "KINDLE_IP": None, "_GEOIP_CACHE": {}, "_OWN_IP": (0.0, None),
        }.items():
            patcher = mock.patch.object(app, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        app.POLL_WAKE.clear()
        app.GEOIP_WAKE.clear()

    def test_priority_is_override_geoip_last_home(self):
        last = {**LISBON, "name": "Porto"}
        self.assertEqual(app.resolve_location(TOKYO, LISBON, last, HOME), TOKYO)
        self.assertEqual(app.resolve_location(None, LISBON, last, HOME), LISBON)
        self.assertEqual(app.resolve_location(None, None, last, HOME), last)
        self.assertEqual(app.resolve_location(None, None, None, HOME), HOME)
        self.assertIsNone(app.resolve_location(None, None, None, None))
        # An override is always "manual".
        self.assertEqual(app.resolve_location(LISBON, None, None, HOME)["source"], "manual")

    def test_home_comes_from_env(self):
        self.assertEqual(
            app.valid_location({"lat": "-23.55", "lon": "-46.63", "tz": "America/Sao_Paulo"}, "home"),
            HOME,
        )
        for bad in ({"lat": "", "lon": "", "tz": "UTC"}, {"lat": 91, "lon": 0, "tz": "UTC"},
                    {"lat": 1, "lon": 2, "tz": "Not/AZone"}, {}):
            self.assertIsNone(app.valid_location(bad, "home"), bad)

    def test_override_and_last_survive_a_restart(self):
        app.update_location(override=TOKYO, last=LISBON)
        loaded = app.load_location(self.path)
        self.assertEqual((loaded["override"], loaded["last"]), (TOKYO, LISBON))
        self.assertAlmostEqual(loaded["last_saved"], time.time(), delta=5)
        # A damaged or hand-edited file gives no location, not a crash.
        empty = {"override": None, "last": None, "last_saved": None}
        pathlib.Path(self.path).write_text('{"override": {"lat": "x"}, "last": 3}')
        self.assertEqual(app.load_location(self.path), empty)
        for text in ("not json", "null", "[]", "3"):
            pathlib.Path(self.path).write_text(text)
            self.assertEqual(app.load_location(self.path), empty, text)

    def test_last_location_expires_after_a_day(self):
        # The ipapi.co terms allow no copy older than 24 h.
        app.update_location(last=LISBON, last_saved=time.time() - 25 * 3600)
        self.assertEqual(app.current_location(), HOME)
        self.assertIsNone(app.load_location(self.path)["last"])
        app.update_location(last=LISBON, last_saved=time.time() - 23 * 3600)
        self.assertEqual(app.current_location(), LISBON)

    def test_public_ip_accepts_only_global_addresses(self):
        for text, ip in {
            "8.8.8.8": "8.8.8.8", " 8.8.8.8\n": "8.8.8.8",
            "2001:4860:4860::8888": "2001:4860:4860::8888",
            "192.168.0.10": None, "10.0.0.1": None, "127.0.0.1": None,
            "100.64.1.1": None,  # CGNAT, and the Tailscale range
            "203.0.113.7": None,  # documentation range
            "8.8.8.8.8": None, "not-an-ip": None, "": None,
        }.items():
            self.assertEqual(app.public_ip(text), ip, text)

    def test_geoip_fixture(self):
        data = json.loads((FIXTURES / "ipapi-geoip.json").read_text())
        self.assertEqual(app.parse_geoip(data), {
            "lat": 37.42301, "lon": -122.083352, "tz": "America/Los_Angeles",
            "name": "Mountain View", "source": "geoip",
        })
        reserved = {"ip": "192.168.0.1", "error": True, "reason": "Reserved IP Address"}
        self.assertIsNone(app.parse_geoip(reserved))
        self.assertIsNone(app.parse_geoip({"error": True, "reason": "RateLimited"}))
        self.assertIsNone(app.parse_geoip({"city": "X"}))  # no coordinates

    def test_geoip_lookup_is_cached_for_each_ip(self):
        answer = mock.Mock()
        answer.json.return_value = json.loads((FIXTURES / "ipapi-geoip.json").read_text())
        t = 1_000_000.0
        with mock.patch.object(app.requests, "get", return_value=answer) as get:
            loc, fetched = app.geoip_lookup("8.8.8.8", now=t)
            self.assertEqual((loc["name"], fetched), ("Mountain View", t))
            self.assertEqual(app.geoip_lookup("8.8.8.8", now=t + 3600), (loc, t))
            self.assertEqual(get.call_count, 1)
            self.assertIn("/8.8.8.8/", get.call_args.args[0])
            # ipapi.co rate-limits the default python-requests User-Agent.
            self.assertEqual(get.call_args.kwargs["headers"]["User-Agent"], "kindle-dash")
            app.geoip_lookup("8.8.8.8", now=t + 13 * 3600)  # older than 12 h: again
            self.assertEqual(get.call_count, 2)
        # A failed lookup waits 15 minutes before it tries the same IP again.
        with (
            mock.patch.object(app.requests, "get", side_effect=app.requests.ConnectionError("x")) as get,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(app.geoip_lookup("1.1.1.1", now=t), (None, t))
            app.geoip_lookup("1.1.1.1", now=t + 600)
            self.assertEqual(get.call_count, 1)
            app.geoip_lookup("1.1.1.1", now=t + 1000)
            self.assertEqual(get.call_count, 2)

    def test_the_home_network_gives_the_home_location(self):
        own = mock.Mock(text="8.8.8.8\n")
        with (
            mock.patch.object(app.requests, "get", return_value=own) as get,
            mock.patch.object(app, "geoip_lookup", return_value=(LISBON, 5.0)) as lookup,
        ):
            self.assertEqual(app.locate("8.8.8.8")[0], HOME)
            lookup.assert_not_called()
            self.assertEqual(app.locate("1.1.1.1"), (LISBON, 5.0))
            self.assertEqual(get.call_count, 1)  # the own IP is cached

    def test_a_new_home_ip_from_the_isp_is_still_home(self):
        with (
            mock.patch.object(app.requests, "get") as get,
            mock.patch.object(app, "geoip_lookup", return_value=(LISBON, 5.0)),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            app._OWN_IP = (time.time() - 600, "8.8.8.8")  # looked up 10 minutes ago
            # The Kindle did not see the change yet: its old home IP is home.
            get.return_value = mock.Mock(text="9.9.9.9")
            self.assertEqual(app.locate("8.8.8.8")[0], HOME)
            get.assert_not_called()
            # It sends the new IP: the renderer looks up its own IP again.
            self.assertEqual(app.locate("9.9.9.9")[0], HOME)
            self.assertEqual(get.call_count, 1)
            # A failed lookup of the own IP keeps the last known one.
            app._OWN_IP = (time.time() - 600, "9.9.9.9")
            get.side_effect = app.requests.ConnectionError("x")
            self.assertEqual(app.locate("1.1.1.1")[0], LISBON)
            self.assertEqual(app.locate("9.9.9.9")[0], HOME)

    def test_geoip_location_sets_the_last_location(self):
        app.set_geo_location(LISBON, fetched=time.time() - 60)
        self.assertEqual(app.current_location(), LISBON)
        self.assertTrue(app.POLL_WAKE.is_set())
        self.assertEqual(app.load_location(self.path)["last"], LISBON)
        # A failed lookup (unknown) keeps the last location, not home.
        app.set_geo_location(None)
        self.assertEqual(app.current_location(), LISBON)
        # Home clears the last location.
        app.set_geo_location(HOME)
        self.assertEqual(app.current_location(), HOME)
        app.set_geo_location(None)
        self.assertEqual(app.current_location(), HOME)
        # The override still wins over geo-IP.
        app.update_location(override=TOKYO)
        app.set_geo_location(LISBON)
        self.assertEqual(app.current_location(), TOKYO)

    def test_dash_png_records_the_kindle_ip(self):
        with mock.patch.object(app, "render", return_value=b"png"):
            self.assertEqual(self.request("GET", "/dash.png?battery=80&ip=8.8.8.8")[0], 200)
            self.assertEqual(app.KINDLE_IP, "8.8.8.8")
            self.assertTrue(app.GEOIP_WAKE.is_set())
            app.GEOIP_WAKE.clear()
            for query in ("ip=8.8.8.8", "ip=192.168.0.2", "ip=bad", "battery=80", ""):
                self.request("GET", f"/dash.png?{query}")
            self.assertEqual(app.KINDLE_IP, "8.8.8.8")  # no new, valid IP: no change
            self.assertFalse(app.GEOIP_WAKE.is_set())
            with mock.patch.object(app, "DASH_GEOIP_URL", ""):  # geo-IP off
                self.request("GET", "/dash.png?ip=1.1.1.1")
            self.assertEqual(app.KINDLE_IP, "8.8.8.8")

    def test_a_location_change_wakes_the_poll(self):
        app.update_location(last=None)  # no change
        self.assertFalse(app.POLL_WAKE.is_set())
        app.update_location(override=TOKYO)
        self.assertTrue(app.POLL_WAKE.is_set())
        self.assertEqual(app.current_location(), TOKYO)

    def test_poll_fetches_the_weather_for_the_current_location(self):
        app.update_location(override=TOKYO)
        with (
            mock.patch.object(app, "fetch_open_meteo", return_value=None) as meteo,
            mock.patch.object(app, "fetch_events", return_value=None),
            mock.patch.object(app, "DATA", {}),
        ):
            app.poll_once()
            self.assertEqual(meteo.call_args.args[0], TOKYO)
            self.assertEqual(app.DATA["location"], TOKYO)
            self.assertEqual(app.DATA["weather"], (None, None, None))

    def test_time_zone_follows_the_location(self):
        with mock.patch.object(app, "TZINFO", timezone.utc):
            self.assertEqual(app.local_tz(), timezone.utc)  # home: TZ
            app.update_location(override=TOKYO)
            self.assertEqual(app.local_tz(), zoneinfo.ZoneInfo("Asia/Tokyo"))
            # The agenda asks for the Tokyo day, from Tokyo midnight.
            with (
                mock.patch.object(app, "HA_CALENDAR_ENTITIES", ["calendar.a"]),
                mock.patch.object(app, "DASH_ICS_URLS", []),
                mock.patch.object(app, "_ha", return_value=[]) as ha,
            ):
                app.fetch_events()
            start = datetime.fromisoformat(ha.call_args.kwargs["start"])
            self.assertEqual(start.utcoffset(), timedelta(hours=9))
            self.assertEqual((start.hour, start.minute), (0, 0))

    def request(self, method, path, body=None):
        """(status, headers, text) of one request to a real Handler server."""
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        self.addCleanup(conn.close)
        headers = {"Content-Type": "application/x-www-form-urlencoded"} if body is not None else {}
        conn.request(method, path, body=body, headers=headers)
        r = conn.getresponse()
        return r.status, dict(r.getheaders()), r.read().decode()

    def test_geocoding_fixture(self):
        data = json.loads((FIXTURES / "open-meteo-geocoding.json").read_text())
        result = app.parse_geocoding(data)
        self.assertEqual(len(result), 5)
        self.assertEqual(result[0], {
            "lat": 48.85341, "lon": 2.3488, "tz": "Europe/Paris", "name": "Paris",
            "source": "manual", "region": "Île-de-France Region, France",
        })
        self.assertEqual(result[1]["region"], "Texas, United States")
        self.assertEqual(app.parse_geocoding({"generationtime_ms": 0.2}), [])  # no match
        with (
            mock.patch.object(app.requests, "get", side_effect=app.requests.ConnectionError("x")),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertIsNone(app.search_cities("Paris"))

    def test_location_page_shows_the_current_location_and_search_results(self):
        status, _, page = self.request("GET", "/location")
        self.assertEqual(status, 200)
        self.assertIn("Now: home", page)
        app.update_location(override={**TOKYO, "name": "<b>Tokyo</b>"})
        found = [{**LISBON, "source": "manual", "name": "<script>x</script>", "region": "Lisbon, Portugal"}]
        with mock.patch.object(app, "search_cities", return_value=found) as search:
            _, _, page = self.request("GET", "/location?q=Lisbon")
        search.assert_called_once_with("Lisbon")
        self.assertIn("&lt;b&gt;Tokyo&lt;/b&gt; — manual override", page)
        self.assertIn("&lt;script&gt;x&lt;/script&gt;", page)  # all text is escaped
        self.assertNotIn("<script>", page)
        self.assertIn('name="tz" value="Europe/Lisbon"', page)
        with mock.patch.object(app, "search_cities", return_value=[]):
            self.assertIn("No match for “Atlantis”", self.request("GET", "/location?q=Atlantis")[2])
        with mock.patch.object(app, "search_cities", return_value=None):
            self.assertIn("The search failed", self.request("GET", "/location?q=Lisbon")[2])

    def test_location_page_sets_and_clears_the_override(self):
        body = "action=set&lat=38.72&lon=-9.14&tz=Europe%2FLisbon&name=Lisbon"
        status, headers, _ = self.request("POST", "/location", body)
        self.assertEqual((status, headers["Location"]), (303, "/location"))
        self.assertEqual(app.current_location(), {**LISBON, "source": "manual"})
        self.assertTrue(app.POLL_WAKE.is_set())
        self.assertEqual(app.load_location(self.path)["override"], {**LISBON, "source": "manual"})
        self.assertEqual(self.request("POST", "/location", "action=auto")[0], 303)
        self.assertEqual(app.current_location(), HOME)
        for bad in ("action=set&lat=x&lon=1&tz=UTC&name=A", "action=set&lat=1&lon=1&tz=Bad/Zone&name=A",
                    "action=set&lat=1&lon=1&tz=UTC", "action=delete", ""):
            self.assertEqual(self.request("POST", "/location", bad)[0], 400, bad)
        self.assertEqual(app.current_location(), HOME)
        self.assertEqual(self.request("POST", "/dash.png", "")[0], 404)

    def test_all_day_events_are_those_of_the_local_day(self):
        # The Tokyo day overlaps two Sao Paulo days: HA returns the all-day
        # events of both.
        def all_day(first, end, summary):
            return {"start": {"date": first}, "end": {"date": end}, "summary": summary}

        start = datetime(2026, 10, 29, tzinfo=zoneinfo.ZoneInfo("Asia/Tokyo"))
        result = app.parse_events([[
            all_day("2026-10-28", "2026-10-29", "Yesterday"),
            all_day("2026-10-29", "2026-10-30", "Today"),
            all_day("2026-10-30", "2026-10-31", "Tomorrow"),
            all_day("2026-10-27", "2026-10-31", "Trip"),
            {"start": {"date": "2026-10-29"}, "summary": "No end"},
        ]], start)
        self.assertEqual({s for _, _, s in result}, {"Today", "Trip", "No end"})

    def test_city_label(self):
        self.assertEqual(app.location_label(None), "")
        self.assertEqual(app.location_label(HOME), "")
        self.assertEqual(app.location_label(LISBON), "Lisbon")
        self.assertEqual(app.location_label(TOKYO), "Tokyo (manual)")
        self.assertEqual(app.location_label({**LISBON, "name": ""}), "38.72, -9.14")

    @unittest.skipUnless(
        pathlib.Path(app.FONT_DIR, "DejaVuSans.ttf").exists(), "needs the DejaVu fonts (DASH_FONT_DIR)"
    )
    def test_city_line_shows_only_away_from_home(self):
        def weather(loc):
            image = Image.new("L", (480, 150), 255)
            with mock.patch.dict(app.DATA, {"weather": ("rainy", 17, 15), "location": loc}):
                app.w_weather(ImageDraw.Draw(image), (0, 0, 480, 150))
            return image

        # The city line: right of the icon (r = 0.32 h), under the condition.
        line = (int(150 * 0.32 * 2.5 + 16), int(150 * 0.82), 480, 150)
        self.assertEqual(weather(HOME).tobytes(), weather(None).tobytes())
        self.assertIsNone(ImageOps.invert(weather(HOME).crop(line)).getbbox())
        geoip = ImageOps.invert(weather(LISBON).crop(line)).getbbox()
        manual = ImageOps.invert(weather({**LISBON, "source": "manual"}).crop(line)).getbbox()
        self.assertIsNotNone(geoip)
        self.assertGreater(manual[2], geoip[2])  # " (manual)" makes it longer
        # The rows above the city line do not change.
        top = (0, 0, 480, line[1])
        self.assertEqual(weather(LISBON).crop(top).tobytes(), weather(HOME).crop(top).tobytes())


class RenderContract(unittest.TestCase):
    def test_weather_shows_feels_like_big_and_actual_small(self):
        def texts(weather):
            """[(text, font size)] that w_weather draws."""
            draw = mock.Mock()
            draw.textlength.return_value = 0
            with (
                mock.patch.object(app, "_font", side_effect=lambda bold, size: mock.Mock(
                    size=size, getmetrics=lambda: (size, 0))),
                mock.patch.object(app, "draw_weather_icon"),
                mock.patch.dict(app.DATA, {"weather": weather, "location": None}),
            ):
                app.w_weather(draw, (0, 0, 480, 150))
            return [(c.args[1], c.kwargs["font"].size) for c in draw.text.call_args_list]

        (big, big_size), (small, small_size) = texts(("rainy", 17.2, 14.6))
        self.assertEqual((big, small), ("15°", "rainy  actual 17°"))
        self.assertGreater(big_size, small_size)
        # One value missing: the other one is the big number, with no small one.
        self.assertEqual([t for t, _ in texts(("rainy", 17.2, None))], ["17°", "rainy"])
        self.assertEqual([t for t, _ in texts(("rainy", None, 14.6))], ["15°", "rainy"])
        self.assertEqual([t for t, _ in texts((None, None, None))], ["weather n/a"])

    def test_claude_rows_omit_extra_spend(self):
        usage = {
            "session_pct": 3,
            "session_reset": "",
            "week_pct": 4,
            "week_reset": "Jul 25, 08:00",
            "extra_enabled": True,
            "extra_pct": 99,
        }
        with (
            mock.patch.object(app, "read_usage", return_value=(usage, False)),
            mock.patch.object(app, "_usage_block") as block,
        ):
            app.w_usage(mock.Mock(), (0, 0, 300, 300))
        self.assertEqual(
            block.call_args.args[3],
            [
                ("5h", 3, ""),
                ("7d", 4, "Jul 25, 08:00"),
            ],
        )

    def openrouter_rows(self, budget):
        usage = {"month_usd": 12.4, "month_reset": "Aug 01, 00:00"}
        with (
            mock.patch.object(app, "read_usage", return_value=(usage, False)),
            mock.patch.object(app, "OPENROUTER_MONTH_BUDGET", budget),
            mock.patch.object(app, "_usage_block") as block,
        ):
            app.w_openrouter(mock.Mock(), (0, 0, 300, 300))
        return block.call_args.args[3]

    def test_openrouter_row_fills_bar_against_budget(self):
        self.assertEqual(
            self.openrouter_rows(30.0),
            [("Month", None, "$12.40 / $30  ·  Aug 01, 00:00", 41)],
        )

    def test_openrouter_row_without_budget_has_no_fill(self):
        self.assertEqual(
            self.openrouter_rows(None),
            [("Month", None, "$12.40  ·  Aug 01, 00:00", None)],
        )

    def test_bar_fill_override_fills_bar_without_percent_text(self):
        image = Image.new("L", (300, 300), 255)
        draw = ImageDraw.Draw(image)

        with mock.patch.object(app, "_font", return_value=ImageFont.load_default()):
            app._usage_block(
                draw, (0, 0, 300, 300), "OpenRouter", [("Month", None, "$12.40", 50)], False
            )

        self.assertEqual(image.getpixel((102, 70)), 0)

    def test_battery_query_parses_level_and_charging(self):
        self.assertEqual(app.parse_battery({"battery": ["82"], "charging": ["1"]}), (82, True))
        self.assertEqual(app.parse_battery({"battery": ["82"]}), (82, False))
        for q in ({}, {"battery": ["n/a"]}, {"battery": ["150"]}):
            self.assertIsNone(app.parse_battery(q))

    def test_battery_hidden_when_device_does_not_report_it(self):
        image = Image.new("L", (200, 30), 255)
        app.w_battery(ImageDraw.Draw(image), (0, 0, 200, 30), None)
        self.assertEqual(image.getextrema(), (255, 255))

    def test_battery_glyph_fills_with_level(self):
        def inside(pct):
            image = Image.new("L", (200, 30), 255)
            with mock.patch.object(app, "_font", return_value=ImageFont.load_default()):
                app.w_battery(ImageDraw.Draw(image), (0, 0, 200, 30), (pct, False))
            # Left end of the glyph's interior: filled at any non-zero level.
            return image.getpixel((165, 15))

        self.assertEqual(inside(100), 0)
        self.assertEqual(inside(0), 255)

    @unittest.skipUnless(
        pathlib.Path(app.FONT_DIR, "DejaVuSans-Bold.ttf").exists(),
        "needs the DejaVu fonts (DASH_FONT_DIR): the overlap depends on their widths",
    )
    def test_long_temperature_stays_clear_of_the_battery(self):
        def frame(widgets, temp):
            with (
                mock.patch.object(app, "KINDLE_W", 1024),
                mock.patch.object(app, "KINDLE_H", 758),
                mock.patch.object(app, "DASH_WIDGETS", widgets),
                mock.patch.dict(app.DATA, {"weather": ("sunny", temp, temp)}),
            ):
                return Image.open(BytesIO(app.render(rotate=0, battery=(100, True))))

        battery = frame(["battery"], 100)
        # The battery with its bolt (the header row, above the first rule),
        # plus the half-pad gap to its left.
        x0, y0, x1, y1 = ImageOps.invert(battery.crop((0, 0, 1024, 150))).getbbox()
        x0 -= max(16, 1024 // 42) // 2
        # 100° (a °F afternoon) and -10° ran into the bolt before.
        for temp in (100, -10, 21):
            both = frame(["weather", "battery"], temp)
            self.assertNotEqual(both.tobytes(), battery.tobytes())  # the temperature is drawn
            self.assertEqual(
                both.crop((x0, y0, x1, y1)).tobytes(), battery.crop((x0, y0, x1, y1)).tobytes(), temp
            )

    def test_one_percent_usage_has_visible_fill_inside_outline(self):
        image = Image.new("L", (300, 300), 255)
        draw = ImageDraw.Draw(image)

        with mock.patch.object(app, "_font", return_value=ImageFont.load_default()):
            app._usage_block(
                draw, (0, 0, 300, 300), "Claude", [("7d", 1, "")], False
            )

        # Bar starts at x=99 with a 3px outline. A non-zero value must fill
        # at least the first interior pixel instead of disappearing under it.
        self.assertEqual(image.getpixel((102, 70)), 0)

    def test_agenda_merges_calendars(self):
        start = datetime(2026, 7, 19, tzinfo=app.TZINFO)

        def at(hours):
            return {"dateTime": (start + timedelta(hours=hours)).isoformat()}

        personal = [
            {"start": at(15), "summary": "Gym"},
            {"start": {"date": "2026-07-19"}, "summary": "Birthday"},
            # Began yesterday: shows its end time, sorted with the all-day events.
            {"start": at(-2), "end": at(5.5), "summary": "Sleep"},
        ]
        work = [
            {"start": at(9.5), "summary": "Standup"},
            # A free/busy-only share gives no title.
            {"start": at(11), "summary": ""},
            # The same invite on both calendars shows once.
            {"start": at(15), "summary": "Gym"},
        ]
        result = app.parse_events([personal, work], start)
        self.assertEqual([(lbl, s) for _, lbl, s in result], [
            ("all day", "Birthday"),
            ("→05:30", "Sleep"),
            ("09:30", "Standup"),
            ("11:00", "busy"),
            ("15:00", "Gym"),
        ])
        self.assertEqual([at for at, _, _ in result], [
            None,
            start + timedelta(hours=5.5),
            start + timedelta(hours=9.5),
            start + timedelta(hours=11),
            start + timedelta(hours=15),
        ])

    def test_ics_fixture(self):
        sao_paulo = zoneinfo.ZoneInfo("America/Sao_Paulo")
        start = datetime(2026, 10, 29, tzinfo=sao_paulo)
        with mock.patch.object(app, "TZINFO", sao_paulo):
            events = app.parse_ics((FIXTURES / "calendar.ics").read_bytes().decode(), start)
            result = app.parse_events([events], start)
        # A weekly repeat, a moved repeat instance, an all-day event, an
        # overnight event, and a UTC event. Not shown: a cancelled event, an
        # EXDATE instance (yesterday), and tomorrow's event.
        self.assertEqual([(lbl, s) for _, lbl, s in result], [
            ("all day", "Holiday"),
            ("→06:15", "Flight"),
            ("09:30", "Standup"),
            ("12:00", "Call"),
            ("16:00", "Review (moved)"),
        ])

    def test_ics_feed_without_a_charset_is_utf_8(self):
        feed = app.requests.Response()
        feed.status_code = 200
        feed.encoding = "ISO-8859-1"  # what requests sets for a bare text/calendar
        feed._content = (FIXTURES / "calendar.ics").read_bytes().replace(b"Standup", "Reunião".encode())
        sao_paulo = zoneinfo.ZoneInfo("America/Sao_Paulo")
        with mock.patch.object(app.requests, "get", return_value=feed):
            events = app.fetch_ics(1, "https://secret.example/a.ics", datetime(2026, 10, 29, tzinfo=sao_paulo))
        self.assertIn("Reunião", [ev["summary"] for ev in events])

    def test_agenda_merges_ics_and_ha_calendars(self):
        sao_paulo = zoneinfo.ZoneInfo("America/Sao_Paulo")
        now = datetime(2026, 10, 29, 8, 0, tzinfo=sao_paulo)
        ha = [
            # The same invite as the ICS Standup shows once.
            {"start": {"dateTime": "2026-10-29T09:30:00-03:00"}, "summary": "Standup"},
            {"start": {"dateTime": "2026-10-29T18:00:00-03:00"}, "summary": "Gym"},
        ]
        feed = mock.Mock(content=(FIXTURES / "calendar.ics").read_bytes())
        missing = mock.Mock()
        missing.raise_for_status.side_effect = app.requests.HTTPError(
            "404 Client Error: Not Found for url: https://secret.example/b.ics",
            response=mock.Mock(status_code=404),
        )
        log = io.StringIO()
        with (
            mock.patch.object(app, "TZINFO", sao_paulo),
            mock.patch.object(app, "HA_CALENDAR_ENTITIES", ["calendar.work"]),
            mock.patch.object(app, "DASH_ICS_URLS", ["https://secret.example/a.ics",
                                                     "https://secret.example/b.ics"]),
            mock.patch.object(app, "_ha", return_value=ha),
            mock.patch.object(app.requests, "get", side_effect=[feed, missing]),
            contextlib.redirect_stdout(log),
        ):
            result = app.fetch_events(now)
        self.assertEqual([s for _, _, s in result], [
            "Holiday", "Flight", "Standup", "Call", "Review (moved)", "Gym",
        ])
        # A failed feed is named by its number: its URL is a secret.
        self.assertIn("[ics] calendar 2 failed: HTTP 404", log.getvalue())
        self.assertNotIn("secret", log.getvalue())
        # Every feed failed: no calendar, not "nothing scheduled".
        with (
            mock.patch.object(app, "HA_CALENDAR_ENTITIES", []),
            mock.patch.object(app, "DASH_ICS_URLS", ["https://secret.example/a.ics"]),
            mock.patch.object(app.requests, "get", side_effect=app.requests.ConnectionError("x")),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertIsNone(app.fetch_events())

    def test_agenda_hides_events_past_the_grace_period(self):
        start = datetime(2026, 7, 19, tzinfo=app.TZINFO)

        def at(hours):
            return start + timedelta(hours=hours)

        events = [
            (None, "all day", "Birthday"),
            (at(5.5), "→05:30", "Sleep"),
            (at(8), "08:00", "Standup"),
            (at(9), "09:00", "Review"),
            (at(10), "10:00", "Lunch"),
        ]
        with mock.patch.object(app, "MAX_EVENTS", 10), mock.patch.object(app, "EVENT_GRACE_MIN", 15):
            # An 08:00 event still shows at 08:15 ...
            self.assertEqual(
                [s for _, s in app.visible_events(events, at(8.25))],
                ["Birthday", "Standup", "Review", "Lunch"],
            )
            # ... and is gone one minute later. All-day events stay.
            self.assertEqual(
                [s for _, s in app.visible_events(events, at(8.25) + timedelta(minutes=1))],
                ["Birthday", "Review", "Lunch"],
            )
        # The row cap applies after past events are dropped.
        with mock.patch.object(app, "MAX_EVENTS", 2):
            self.assertEqual(
                app.visible_events(events, at(9)),
                [("all day", "Birthday"), ("09:00", "Review")],
            )

    def test_agenda_keeps_calendars_that_fetched(self):
        work = [{"start": {"date": "2026-07-19"}, "summary": "Offsite"}]
        with (
            mock.patch.object(app, "HA_CALENDAR_ENTITIES", ["calendar.a", "calendar.b"]),
            mock.patch.object(app, "_ha", side_effect=[None, work]),
        ):
            self.assertEqual(app.fetch_events(NOW), [(None, "all day", "Offsite")])
        with (
            mock.patch.object(app, "HA_CALENDAR_ENTITIES", ["calendar.a", "calendar.b"]),
            mock.patch.object(app, "_ha", return_value=None),
        ):
            self.assertIsNone(app.fetch_events())

    def test_rain_chart_skips_past_hours(self):
        now = datetime.now(app.TZINFO).replace(minute=0, second=0, microsecond=0)
        past = [(now - timedelta(hours=2), 100), (now - timedelta(hours=1), 100)]
        image = Image.new("L", (400, 120), 255)
        draw = ImageDraw.Draw(image)
        with mock.patch.dict(app.DATA, {"hourly": past + [(now, 0)]}):
            app.w_rain(draw, (0, 0, 400, 120))
        # The first column is the current 0% hour, not a past 100% one: the
        # inside of its bar stays white.
        self.assertEqual(image.getpixel((16, 70)), 255)

    def test_empty_fixture_render_is_deterministic_png(self):
        widgets = app.DASH_WIDGETS
        try:
            app.DASH_WIDGETS = []
            first = app.render(rotate=0)
            second = app.render(rotate=0)
        finally:
            app.DASH_WIDGETS = widgets
        self.assertEqual(hashlib.sha256(first).digest(), hashlib.sha256(second).digest())
        image = Image.open(BytesIO(first))
        self.assertEqual(image.format, "PNG")
        self.assertEqual(image.mode, "L")
        self.assertEqual(image.size, (app.KINDLE_W, app.KINDLE_H))


class DarkModeContract(unittest.TestCase):
    """DASH_DARK=auto: dark from sunset to sunrise at the current location."""

    BERLIN = zoneinfo.ZoneInfo("Europe/Berlin")
    # As parse_open_meteo gives them at noon: the next sunrise and the next sunset.
    RISE = datetime(2026, 7, 20, 5, 7, tzinfo=BERLIN)
    SET = datetime(2026, 7, 19, 21, 18, tzinfo=BERLIN)

    def at(self, day, hour, minute, second=0):
        return datetime(2026, 7, day, hour, minute, second, tzinfo=self.BERLIN)

    def auto(self, sun):
        """DASH_DARK=auto with these last known sun times, and an empty state dir."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sun_file = str(pathlib.Path(tmp.name, "state", "sun.json"))
        for name, value in (("DASH_DARK", "auto"), ("LAST_SUN", sun), ("SUN_FILE", sun_file)):
            patch = mock.patch.object(app, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_env_values(self):
        for text, mode in (("0", False), ("", False), ("off", False), ("1", True),
                           ("On", True), ("auto", "auto"), (" AUTO ", "auto")):
            self.assertEqual(app.dark_mode(text), mode, text)

    def test_fixed_modes_ignore_the_sun(self):
        for mode in (False, True):
            with (
                mock.patch.object(app, "DASH_DARK", mode),
                mock.patch.object(app, "LAST_SUN", (self.RISE, self.SET)),
            ):
                self.assertIs(app.is_dark(self.at(19, 12, 0)), mode)
                self.assertIs(app.is_dark(self.at(19, 23, 0)), mode)

    def test_auto_switches_at_sunset_and_at_sunrise(self):
        self.auto((self.RISE, self.SET))
        self.assertFalse(app.is_dark(self.at(19, 12, 0)))
        self.assertFalse(app.is_dark(self.at(19, 21, 17, 59)))
        self.assertTrue(app.is_dark(self.at(19, 21, 18)))
        self.assertTrue(app.is_dark(self.at(20, 0, 0)))
        self.assertTrue(app.is_dark(self.at(20, 5, 6, 59)))
        self.assertFalse(app.is_dark(self.at(20, 5, 7)))

    def test_auto_does_not_switch_back_when_new_sun_times_arrive(self):
        # Tomorrow's sunset is later (spring): a poll just after today's sunset
        # gives a next sunset that is more than 24 h away.
        self.auto((self.RISE, self.at(20, 21, 20)))
        self.assertTrue(app.is_dark(self.at(19, 21, 18, 30)))
        # Tomorrow's sunrise is later (autumn), the same just after sunrise.
        app.LAST_SUN = (self.at(21, 5, 9), self.at(20, 21, 17))
        self.assertFalse(app.is_dark(self.at(20, 5, 7, 30)))

    def test_auto_repeats_old_sun_times_on_later_days(self):
        self.auto((self.RISE, self.SET))
        for day in (21, 25, 31):
            self.assertFalse(app.is_dark(self.at(day, 12, 0)), day)
            self.assertTrue(app.is_dark(self.at(day, 23, 0)), day)
            self.assertTrue(app.is_dark(self.at(day, 3, 0)), day)

    def test_auto_is_light_until_the_first_sun_times(self):
        self.auto((None, None))
        self.assertFalse(app.is_dark(self.at(19, 23, 0)))

    def test_a_failed_poll_keeps_the_last_sun_times(self):
        self.auto((None, None))
        good = {**app.NO_WEATHER, "sun": (self.RISE, self.SET)}
        with (
            mock.patch.object(app, "fetch_open_meteo", side_effect=[good, None]),
            mock.patch.object(app, "fetch_events", return_value=None),
            mock.patch.object(app, "DATA", {}),
        ):
            app.poll_once()
            app.poll_once()
            self.assertEqual(app.DATA["sun"], (None, None))  # the sun panel shows "--"
        self.assertEqual(app.LAST_SUN, (self.RISE, self.SET))
        self.assertTrue(app.is_dark(self.at(19, 23, 0)))

    def poll(self, sun):
        with (
            mock.patch.object(app, "fetch_open_meteo", return_value={**app.NO_WEATHER, "sun": sun}),
            mock.patch.object(app, "fetch_events", return_value=None),
            mock.patch.object(app, "DATA", {}),
        ):
            app.poll_once()

    def test_sun_times_survive_a_restart(self):
        self.auto((None, None))
        self.assertEqual(app.load_sun(), (None, None))  # the first start: no file
        self.poll((self.RISE, self.SET))
        app.LAST_SUN = app.load_sun()  # a restart
        self.assertEqual(app.LAST_SUN, (self.RISE, self.SET))
        self.assertTrue(app.is_dark(self.at(19, 23, 0)))
        self.assertFalse(app.is_dark(self.at(20, 12, 0)))

    def test_sun_times_are_saved_only_when_they_change(self):
        self.auto((None, None))
        with mock.patch.object(app, "save_sun") as save:
            self.poll((self.RISE, self.SET))
            self.poll((self.RISE, self.SET))
            self.assertEqual(save.call_count, 1)
            self.poll((self.RISE, self.SET + timedelta(days=1)))
            self.assertEqual(save.call_count, 2)

    def test_a_bad_sun_file_is_ignored(self):
        self.auto((None, None))
        path = pathlib.Path(app.SUN_FILE)
        path.parent.mkdir()
        for text in ("", "null", "[]", "[1]", "[1, null]", '["a", "b"]', "{}", "[1, 1e99]"):
            path.write_text(text)
            self.assertEqual(app.load_sun(), (None, None), text)

    def test_a_failed_save_keeps_the_sun_times_in_memory(self):
        self.auto((None, None))
        app.SUN_FILE = "/dev/null/sun.json"  # not a directory
        with contextlib.redirect_stdout(io.StringIO()) as log:
            self.poll((self.RISE, self.SET))
        self.assertIn("[sun] save failed", log.getvalue())
        self.assertEqual(app.LAST_SUN, (self.RISE, self.SET))

    def test_dash_png_header_matches_the_frame(self):
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        for mode, header, background in ((False, "0", 255), (True, "1", 0)):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
            self.addCleanup(conn.close)
            with mock.patch.object(app, "DASH_DARK", mode), mock.patch.object(app, "DASH_WIDGETS", []):
                conn.request("GET", "/dash.png")
                r = conn.getresponse()
                frame = Image.open(BytesIO(r.read()))
            self.assertEqual(r.getheader("X-Dash-Dark"), header)
            self.assertEqual(frame.getpixel((0, 0)), background)


class DeviceScriptContract(unittest.TestCase):
    def full_refreshes(self, modes):
        """Run dashboard.sh for one cycle per mode, with stubs for the Kindle's
        commands. Each mode is the renderer's X-Dash-Dark value, None for a
        renderer that sends no header, or "fail" for a failed fetch. Returns
        one entry per cycle: "full", "partial", or "none" (nothing painted)."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            (tmp / "bin").mkdir()
            (tmp / "cycle").write_text("0")
            for n, mode in enumerate(modes):
                if mode != "fail":
                    header = "" if mode is None else f"X-Dash-Dark: {mode}\r\n"
                    (tmp / f"response{n}").write_text(
                        f"HTTP/1.0 200 OK\r\n{header}Content-Type: image/png\r\n\r\n", newline=""
                    )
            stubs = {
                # curl ... -D <file>: the headers of this cycle's response.
                "curl": 'n=$(cat "$T/cycle")\n[ -f "$T/response$n" ] || exit 7\n'
                        'while [ $# -gt 0 ]; do [ "$1" = -D ] && cp "$T/response$n" "$2"; shift; done',
                "eips": 'echo "$(cat "$T/cycle") $1" >>"$T/painted"',
                "lipc-get-prop": "exit 1",
                "lipc-set-prop": "exit 0",
                # The end of a cycle; stop the script after the last one.
                "sleep": 'n=$(($(cat "$T/cycle") + 1))\necho "$n" >"$T/cycle"\n'
                         f'[ "$n" -lt {len(modes)} ] || kill -KILL "$PPID"',
            }
            for name, body in stubs.items():
                path = tmp / "bin" / name
                path.write_text(f"#!/bin/sh\n{body}\n")
                path.chmod(0o755)
            (tmp / "painted").touch()
            subprocess.run(
                ["sh", str(ROOT / "kindle/dashboard.sh")], timeout=30, check=False,
                env={"PATH": f"{tmp}/bin:{os.environ['PATH']}", "T": str(tmp), "IP_URLS": "",
                     "FBINK": "no-fbink", "LOG": str(tmp / "log"), "HEADERS": str(tmp / "headers")},
            )
            painted = [line.split() for line in (tmp / "painted").read_text().splitlines()]
        kinds = {("-c", "-g"): "full", ("-g",): "partial", (): "none"}
        return [kinds[tuple(a for c, a in painted if c == str(n))] for n in range(len(modes))]

    def test_full_refresh_when_the_mode_changes(self):
        self.assertEqual(
            self.full_refreshes(["0", "0", "1", "1", "0"]),
            ["full", "partial", "full", "partial", "full"],
        )

    def test_a_failed_fetch_does_not_hide_a_mode_change(self):
        self.assertEqual(
            self.full_refreshes(["0", "fail", "1", "fail", "1"]),
            ["full", "none", "full", "none", "partial"],
        )

    def test_a_renderer_without_the_header(self):
        self.assertEqual(self.full_refreshes([None, None, None]), ["full", "partial", "partial"])


class ReleaseVersionContract(unittest.TestCase):
    TAGS = ["v0.1.0", "not-a-version", "v0.1.1"]

    def test_unlabeled_change_skips_release(self):
        self.assertIsNone(next_version(self.TAGS, []))

    def test_explicit_bumps(self):
        self.assertEqual(next_version(self.TAGS, ["release:patch"]), "v0.1.2")
        self.assertEqual(next_version(self.TAGS, ["release:minor"]), "v0.2.0")
        self.assertEqual(next_version(self.TAGS, ["release:major"]), "v1.0.0")

    def test_none_skips_release(self):
        self.assertIsNone(next_version(self.TAGS, ["release:none"]))

    def test_conflicts_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "conflicting release labels"):
            release_kind(["release:patch", "release:major"])


class PublishWorkflowContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = (ROOT / ".github/workflows/publish.yml").read_text()

    def test_release_is_merge_driven_not_tag_driven(self):
        self.assertIn("pull_request:", self.workflow)
        self.assertIn("types: [closed]", self.workflow)
        self.assertIn("github.event.pull_request.merged == true", self.workflow)
        self.assertNotIn('tags:\n      - "v*"', self.workflow)

    def test_verified_artifacts_precede_git_tag(self):
        sign = self.workflow.index("cosign sign")
        signature = self.workflow.index("cosign verify")
        provenance = self.workflow.index("--format '{{ json .Provenance.SLSA }}'")
        sbom = self.workflow.index("--format '{{ json .SBOM.SPDX }}'")
        provenance_shape = self.workflow.index(
            '.buildDefinition.buildType | type == "string"'
        )
        dependencies_shape = self.workflow.index(
            ".buildDefinition.resolvedDependencies | type == \"array\""
        )
        builder_shape = self.workflow.index(
            '.runDetails.builder.id | type == "string"'
        )
        sbom_shape = self.workflow.index('.SPDXID == "SPDXRef-DOCUMENT"')
        tag_identity = self.workflow.index('git config user.name "github-actions[bot]"')
        tag_email = self.workflow.index(
            'git config user.email "41898282+github-actions[bot]@users.noreply.github.com"'
        )
        tag = self.workflow.index('git tag --annotate "$VERSION"')
        self.assertLess(
            max(
                sign,
                signature,
                sbom,
                provenance,
                provenance_shape,
                dependencies_shape,
                builder_shape,
                sbom_shape,
                tag_identity,
                tag_email,
            ),
            tag,
        )

    def test_keyless_identity_is_narrow(self):
        self.assertIn("id-token: write", self.workflow)
        self.assertIn(
            "https://github.com/ErikBPF/kindle-dash/"
            ".github/workflows/publish.yml@refs/heads/main",
            self.workflow,
        )
        self.assertIn("https://token.actions.githubusercontent.com", self.workflow)

    def test_servarr_checks_are_discovered_before_watch(self):
        discover = self.workflow.index(
            '--repo ErikBPF/servarr "$pr_number" --json name'
        )
        watch = self.workflow.index(
            'gh pr checks --repo ErikBPF/servarr "$pr_number" \\\n'
            "            --watch --interval 10"
        )
        self.assertIn("for attempt in {1..12}; do", self.workflow)
        self.assertIn("No checks registered for Servarr PR", self.workflow)
        self.assertLess(discover, watch)


class SecurityWorkflowContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = (ROOT / ".github/workflows/ci.yml").read_text()

    def test_trivy_scans_built_image_report_only_from_pinned_action(self):
        build = self.workflow.index("docker build --tag kindle-dash:test renderer")
        scan = self.workflow.index("aquasecurity/trivy-action@")
        self.assertLess(build, scan)
        self.assertIn(
            "aquasecurity/trivy-action@ed142fd0673e97e23eac54620cfb913e5ce36c25",
            self.workflow,
        )
        self.assertIn("image-ref: kindle-dash:test", self.workflow)
        self.assertIn("exit-code: \"0\"", self.workflow)

class ServarrPinContract(unittest.TestCase):
    def test_updates_exactly_one_immutable_pin(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "kindle-dash.compose.yml"
            path.write_text(
                "services:\n"
                "  kindle-dash:\n"
                "    image: harbor.homelab.pastelariadev.com/library/"
                f"kindle-dash:0.1.1@sha256:{'1' * 64}\n"
            )
            update_pin(path, "v0.3.0", f"sha256:{'2' * 64}")
            self.assertIn(
                f"kindle-dash:v0.3.0@sha256:{'2' * 64}",
                path.read_text(),
            )

    def test_rejects_missing_pin(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "kindle-dash.compose.yml"
            path.write_text("services: {}\n")
            with self.assertRaisesRegex(ValueError, "found 0"):
                update_pin(path, "v0.3.0", f"sha256:{'2' * 64}")


if __name__ == "__main__":
    unittest.main()
