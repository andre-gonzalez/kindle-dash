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
        self.assertEqual(result["fable_pct"], 27)
        self.assertEqual(result["fable_reset"], "Jul 24, 22:00")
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
            self.fixture_json("opencode-usage.json"), now=NOW
        )
        self.assertEqual(
            (result["fivehr_pct"], result["week_pct"], result["month_pct"]),
            (31, 53, 70),
        )
        with mock.patch.object(app, "TZINFO", timezone.utc):
            result = app.parse_opencode_usage(
                self.fixture_json("opencode-usage.json"), now=NOW
            )
        self.assertEqual(
            (result["fivehr_reset"], result["week_reset"], result["month_reset"]),
            ("Jul 19, 18:30", "Jul 20, 00:00", "Aug 01, 00:00"),
        )
        self.assertEqual(result["updated"], NOW.isoformat())

    def test_opencode_missing_meters_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, "no usage meters found"):
            app.parse_opencode_usage({"access": {"meters": {}}}, now=NOW)

    def test_opencode_malformed_reset_degrades_to_empty(self):
        payload = self.fixture_json("opencode-usage.json")
        payload["access"]["meters"]["week"]["resetsAt"] = "not-a-date"
        result = app.parse_opencode_usage(payload, now=NOW)
        self.assertEqual(result["week_pct"], 53)
        self.assertEqual(result["week_reset"], "")

    def test_opencode_cookie_forms(self):
        captured = {}

        class Response:
            def raise_for_status(self):
                pass

            def json(self):
                return json.loads((FIXTURES / "opencode-usage.json").read_text())

        def fake_get(url, headers=None, timeout=None):
            captured.update(url=url, headers=headers)
            return Response()

        cases = (
            ("abc=", "__Host-console_session=abc="),
            ("__Host-console_session=xyz", "__Host-console_session=xyz"),
        )
        for value, expected in cases:
            with mock.patch.object(app, "OPENCODE_AUTH_COOKIE", value), \
                    mock.patch.object(app, "OPENCODE_WORKSPACE_ID", "wrk_test"), \
                    mock.patch.object(app.requests, "get", fake_get):
                app.fetch_opencode_once()
            self.assertEqual(captured["headers"]["Cookie"], expected)
            self.assertEqual(captured["headers"]["x-org-id"], "wrk_test")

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


class RenderContract(unittest.TestCase):
    def test_claude_third_row_is_fable_limit_not_extra_spend(self):
        usage = {
            "session_pct": 3,
            "session_reset": "",
            "week_pct": 4,
            "week_reset": "Jul 25, 08:00",
            "fable_pct": 5,
            "fable_reset": "Jul 26, 08:00",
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
                ("Fable", 5, "Jul 26, 08:00"),
            ],
        )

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
                mock.patch.dict(app.HA_DATA, {"weather": ("sunny", temp, temp)}),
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
        self.assertEqual(result, [
            (None, "all day", "Birthday"),
            (None, "→05:30", "Sleep"),
            (start + timedelta(hours=9.5), "09:30", "Standup"),
            (start + timedelta(hours=11), "11:00", "busy"),
            (start + timedelta(hours=15), "15:00", "Gym"),
        ])

    def test_agenda_keeps_calendars_that_fetched(self):
        work = [{"start": {"date": "2026-07-19"}, "summary": "Offsite"}]
        with (
            mock.patch.object(app, "HA_CALENDAR_ENTITIES", ["calendar.a", "calendar.b"]),
            mock.patch.object(app, "_ha", side_effect=[None, work]),
        ):
            self.assertEqual(app.fetch_events(), [(None, "all day", "Offsite")])
        with (
            mock.patch.object(app, "HA_CALENDAR_ENTITIES", ["calendar.a", "calendar.b"]),
            mock.patch.object(app, "_ha", return_value=None),
        ):
            self.assertIsNone(app.fetch_events())
        # A day with no events is [] ("nothing scheduled"), not a failure.
        with (
            mock.patch.object(app, "HA_CALENDAR_ENTITIES", ["calendar.a", "calendar.b"]),
            mock.patch.object(app, "_ha", return_value=[]),
        ):
            self.assertEqual(app.fetch_events(), [])

    def test_agenda_hides_events_past_the_grace_period(self):
        start = datetime(2026, 7, 19, tzinfo=app.TZINFO)

        def at(hours):
            return {"dateTime": (start + timedelta(hours=hours)).isoformat()}

        data = [
            {"start": at(9), "summary": "Review"},
            {"start": {"date": "2026-07-19"}, "summary": "Birthday"},
            {"start": at(8), "summary": "Standup"},
            {"start": at(10), "summary": "Lunch"},
        ]
        with (
            mock.patch.object(app, "HA_CALENDAR_ENTITIES", ["calendar.a"]),
            mock.patch.object(app, "_ha", return_value=data),
            mock.patch.object(app, "datetime", wraps=datetime) as dt,
        ):
            dt.now.return_value = start + timedelta(hours=7)
            events = app.fetch_events()
        self.assertEqual([s for _, _, s in events], ["Birthday", "Standup", "Review", "Lunch"])

        def shown(hours, minutes=0):
            now = start + timedelta(hours=hours, minutes=minutes)
            return [s for _, s in app.visible_events(events, now)]

        with mock.patch.object(app, "MAX_EVENTS", 10), mock.patch.object(app, "EVENT_GRACE_MIN", 15):
            # An 08:00 event still shows at 08:15 ...
            self.assertEqual(shown(8, 15), ["Birthday", "Standup", "Review", "Lunch"])
            # ... and is gone one minute later. All-day events stay.
            self.assertEqual(shown(8, 16), ["Birthday", "Review", "Lunch"])
        # The row cap applies after past events are dropped.
        with mock.patch.object(app, "MAX_EVENTS", 2):
            self.assertEqual(app.visible_events(events, start + timedelta(hours=9)),
                             [("all day", "Birthday"), ("09:00", "Review")])

    def test_hourly_forecast_parses_rain_probability(self):
        resp = {"service_response": {"weather.home": {"forecast": [
            {"datetime": "2026-07-19T18:00:00+00:00", "precipitation_probability": 40},
            {"datetime": "2026-07-19T19:00:00+00:00", "precipitation_probability": 72.6},
            {"datetime": "2026-07-19T20:00:00+00:00"},
            {"precipitation_probability": 10},
        ]}}}
        result = app.parse_hourly(resp, "weather.home")
        self.assertEqual([pct for _, pct in result], [40, 73, None])
        self.assertEqual(result[0][0], NOW)
        self.assertIsNone(app.parse_hourly(None, "weather.home"))
        self.assertIsNone(app.parse_hourly(resp, "weather.other"))

    def test_open_meteo_parses_rain_probability(self):
        data = {"hourly": {
            "time": [int(NOW.timestamp()), int(NOW.timestamp()) + 3600],
            "precipitation_probability": [41, None],
        }}
        result = app.parse_open_meteo(data)
        self.assertEqual([pct for _, pct in result], [41, None])
        self.assertEqual(result[0][0], NOW)
        self.assertIsNone(app.parse_open_meteo({}))

    def test_hourly_falls_back_to_open_meteo_without_probability(self):
        # Met.no-style hourly forecast: rain amount, no probability.
        ha_hourly = {"service_response": {"weather.home": {"forecast": [
            {"datetime": "2026-07-19T18:00:00+00:00", "precipitation": 0.4},
        ]}}}
        meteo = [(NOW, 55)]

        def fake_ha(method, path, body=None, **params):
            return ha_hourly if path.endswith("get_forecasts") else {"latitude": 1, "longitude": 2}

        with (
            mock.patch.object(app, "HA_WEATHER_ENTITY", "weather.home"),
            mock.patch.object(app, "_ha", side_effect=fake_ha),
            mock.patch.object(app, "requests") as req,
            mock.patch.object(app, "parse_open_meteo", return_value=meteo),
        ):
            self.assertEqual(app.fetch_hourly(), meteo)
        params = req.get.call_args.kwargs["params"]
        self.assertEqual((params["latitude"], params["longitude"]), (1, 2))

    def test_open_meteo_window_covers_rain_hours_late_in_the_day(self):
        sao_paulo = zoneinfo.ZoneInfo("America/Sao_Paulo")
        for rain_hours in (12, 24):
            for now in (
                datetime(2026, 7, 19, 23, 0, tzinfo=timezone.utc),
                datetime(2026, 7, 19, 23, 0, tzinfo=sao_paulo),  # 02:00Z next day
                datetime(2026, 7, 19, 20, 30, tzinfo=sao_paulo),  # 23:30Z
            ):
                with (
                    mock.patch.object(app, "RAIN_HOURS", rain_hours),
                    mock.patch.object(app, "RAIN_LAT", "1"),
                    mock.patch.object(app, "RAIN_LON", "2"),
                    mock.patch.object(app, "requests") as req,
                    mock.patch.object(app, "datetime", wraps=datetime) as dt,
                ):
                    dt.now.return_value = now
                    app.fetch_open_meteo()
                days = req.get.call_args.kwargs["params"]["forecast_days"]
                # The response starts at 00:00 of the current UTC day.
                utc = now.astimezone(timezone.utc)
                end = utc.replace(hour=0, minute=0) + timedelta(days=days)
                last = utc.replace(minute=0) + timedelta(hours=rain_hours - 1)
                self.assertGreater(end - timedelta(hours=1), last, (rain_hours, now))

    def test_rain_chart_skips_past_hours(self):
        now = datetime.now(app.TZINFO).replace(minute=0, second=0, microsecond=0)
        past = [(now - timedelta(hours=2), 100), (now - timedelta(hours=1), 100)]
        image = Image.new("L", (400, 120), 255)
        draw = ImageDraw.Draw(image)
        with mock.patch.dict(app.HA_DATA, {"hourly": past + [(now, 0)]}):
            app.w_rain(draw, (0, 0, 400, 120))
        # The first column is the current 0% hour, not a past 100% one: the
        # inside of its bar stays white.
        self.assertEqual(image.getpixel((16, 70)), 255)

    def test_rain_chart_labels_fit_their_columns(self):
        now = datetime.now(app.TZINFO).replace(minute=0, second=0, microsecond=0)
        box = (0, 0, 468, 103)  # the rain box in a 1024x758 frame
        for rain_hours in (12, 20, 24, 48):
            hourly = [(now + timedelta(hours=i), 100 if i % 2 else 7) for i in range(rain_hours)]
            draw = ImageDraw.Draw(Image.new("L", box[2:], 255))
            with (
                mock.patch.object(app, "RAIN_HOURS", rain_hours),
                mock.patch.dict(app.HA_DATA, {"hourly": hourly}),
                mock.patch.object(draw, "text", wraps=draw.text) as text,
            ):
                app.w_rain(draw, box)
            cw = box[2] / rain_hours
            hour_spans, pct_count = [], 0
            for call in text.call_args_list[1:]:  # [0] is the title
                (cx, ty), label = call.args
                left, _, right, _ = draw.textbbox((cx, ty), label, font=call.kwargs["font"], anchor="ma")
                if label.endswith("%"):
                    pct_count += 1
                    i = int(cx // cw)
                    self.assertGreaterEqual(left, i * cw, (rain_hours, label))
                    self.assertLessEqual(right, (i + 1) * cw, (rain_hours, label))
                else:
                    hour_spans.append((left, right))
            # Hour labels keep a visible gap between them.
            for (_, prev_right), (next_left, _) in zip(hour_spans, hour_spans[1:]):
                self.assertGreaterEqual(next_left - prev_right, 3, rain_hours)
            if rain_hours == 12:
                # The default chart keeps a value and an hour on every column.
                self.assertEqual((pct_count, len(hour_spans)), (12, 12))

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
    """DASH_DARK=auto: dark from sunset to sunrise."""

    BERLIN = zoneinfo.ZoneInfo("Europe/Berlin")
    # As sun.sun gives them at noon: the next sunrise and the next sunset.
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

    def poll(self, sun):
        app.remember_sun(sun)

    def test_the_poll_loop_keeps_the_last_sun_times_after_a_failed_fetch(self):
        self.auto((None, None))
        with (
            mock.patch.object(app, "fetch_sun", side_effect=[(self.RISE, self.SET), (None, None)]),
            mock.patch.object(app, "fetch_weather", return_value=(None, None, None)),
            mock.patch.object(app, "fetch_forecast", return_value=None),
            mock.patch.object(app, "fetch_hourly", return_value=None),
            mock.patch.object(app, "fetch_events", return_value=None),
            mock.patch.object(app, "HA_DATA", {}),
            mock.patch.object(app.time, "sleep", side_effect=[None, StopIteration]),
        ):
            with self.assertRaises(StopIteration):  # after two polls
                app.ha_poll_loop()
            self.assertEqual(app.HA_DATA["sun"], (None, None))  # the sun panel shows "--"
        self.assertEqual(app.LAST_SUN, (self.RISE, self.SET))
        self.assertTrue(app.is_dark(self.at(19, 23, 0)))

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
                env={"PATH": f"{tmp}/bin:{os.environ['PATH']}", "T": str(tmp),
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
