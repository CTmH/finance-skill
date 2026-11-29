import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import finance_events as events
import finance_intraday as bars
import finance_monitor as monitor
import finance_sessions as sessions
from finance_store import connect, initialize, settings


def utc(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


class MonitorTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name) / "finance"
        initialize(self.home, "en", "csv")

    def jobs(self, at):
        with connect(self.home) as db:
            db.executescript(monitor.SCHEMA)
            return monitor.tick(db, self.home, monitor.config(db), at)

    def select(self, instruments):
        with connect(self.home) as db:
            db.executescript(monitor.SCHEMA)
            monitor.configure(db, {"instruments": instruments}, True)

    def test_exchange_time_and_multimarket_tasks(self):
        self.assertIsNone(sessions.session("SH", date(2027, 1, 4), {}))
        self.assertEqual(sessions.session("SH", date(2026, 10, 1), {})["segments"], [])
        self.assertEqual(sessions.session("HK", date(2026, 12, 24), {})["close"], utc("2026-12-24T04:10"))
        self.assertEqual(sessions.session("US", date(2026, 11, 27), {})["close"], utc("2026-11-27T18:00"))
        self.assertEqual(sessions.session("US", date(2026, 7, 2), {})["segments"][0][0], utc("2026-07-02T13:30"))
        self.assertEqual(sessions.session("US", date(2026, 11, 25), {})["segments"][0][0], utc("2026-11-25T14:30"))
        self.select(["SH:600000", "0700.HK", "AAPL", "BTC-USDT"])
        snapshot = self.jobs(utc("2026-11-27T03:45"))
        kinds = {(task["market"], task["kind"]) for task in snapshot["tasks"]}
        self.assertTrue({("SH", "break"), ("HK", "intraday"), ("CRYPTO", "intraday")} <= kinds)
        self.assertNotIn((None, "research"), kinds)
        later = self.jobs(utc("2026-11-28T00:11"))
        closed = {task["market"]: task["session_date"] for task in later["tasks"] if task["kind"] == "close"}
        self.assertEqual(closed["CRYPTO"], "2026-11-27")
        self.assertEqual(closed["US"], "2026-11-27")
        self.assertEqual(later["issues"], [])

    def test_tracked_fx_schedules_daily_archive_and_retries_missing_rates(self):
        with connect(self.home) as db:
            monitor.portfolio.track(db, "HKD/CNY", "watchlist")
        at = utc("2026-11-29T18:00")
        state = self.jobs(at)
        self.assertEqual(state["issues"], [])
        schedule = state["schedule_context"]
        self.assertEqual(schedule["fx"], {"instruments": ["HKD/CNY"], "weekday_cutover_utc": "17:00:00"})
        self.assertEqual(schedule["archive_retry_minutes"], 30)
        job, = [item for item in state["tasks"] if item["market"] == "FX"]
        self.assertEqual((job["kind"], job["session_date"]), ("fx_daily", "2026-11-27"))
        rate = monitor.market.market_row({
            "instrument": "HKD/CNY", "market": "FX", "date": job["session_date"], "currency": "CNY",
            "basis": "reference", "unit": "quote_per_base", "source": "Fixture", "close": "0.8558",
        })
        for minutes, rows in ((0, []), (31, [rate])):
            batch = {"fx_collection": {"observations": rows, "results": [], "errors": []}}
            with patch.object(monitor.market_batch, "collect", return_value=batch) as collect, connect(self.home) as db:
                result = monitor.collect_task(db, self.home, settings(db), monitor.config(db), job["id"],
                                              at + timedelta(minutes=minutes))
            collect.assert_called_once_with(["HKD/CNY"], "daily", "2026-11-27", "2026-11-27")
            self.assertEqual(result["status"], "collected" if rows else "partial")
            if not rows:
                retry = self.jobs(at + timedelta(minutes=15))
                self.assertNotIn(job["id"], {item["id"] for item in retry["tasks"]})
                fx_state = next(item for item in retry["schedule_context"]["task_state"] if item["id"] == job["id"])
                self.assertEqual(fx_state["attempted_at"], at.isoformat())
                self.assertIsNone(fx_state["finished_at"])
        self.assertEqual(monitor.market.same_day(self.home, "csv", job["session_date"]), [rate])
        self.assertFalse(any(item["kind"] == "fx_daily" for item in self.jobs(at + timedelta(hours=1))["tasks"]))

    def test_agent_receives_early_close_and_next_open_without_a_wake_time(self):
        self.assertEqual(self.jobs(utc("2026-11-27T17:32"))["schedule_context"]["markets"], [])
        self.select(["AAPL"])
        before_close = self.jobs(utc("2026-11-27T17:32"))
        self.assertTrue(any(task["kind"] == "intraday" for task in before_close["tasks"]))
        after_close = self.jobs(utc("2026-11-28T05:01"))
        self.assertNotIn("next_wake_at", after_close)
        self.assertFalse(any(task["kind"] == "intraday" for task in after_close["tasks"]))
        schedule = after_close["schedule_context"]
        market, = schedule["markets"]
        self.assertEqual((market["market"], market["timezone"]), ("US", "America/New_York"))
        friday = before_close["schedule_context"]["markets"][0]["calendar"][0]
        self.assertEqual(friday["close"], utc("2026-11-27T18:00").isoformat())
        self.assertEqual(market["calendar"][0]["status"], "closed")
        opening = next(day["segments"][0][0] for day in market["calendar"] if day.get("segments"))
        self.assertEqual(opening, utc("2026-11-30T14:30").isoformat())
        self.assertEqual(schedule["close_delay_minutes"], 10)
        self.assertEqual(schedule["research_hours"], 6)

    def test_a_share_samples_start_after_one_interval_and_stop_at_close(self):
        self.select(["SH:600000"])
        first_open = utc("2026-11-30T01:30")
        first = self.jobs(first_open)
        market, = first["schedule_context"]["markets"]
        self.assertEqual(market["active_segment"]["start_at"], first_open.isoformat())
        self.assertNotIn("intraday", {task["kind"] for task in first["tasks"]})
        self.assertNotIn("research", {task["kind"] for task in first["tasks"]})
        self.assertIn("intraday", {task["kind"] for task in self.jobs(first_open + timedelta(minutes=15))["tasks"]})

        at = utc("2026-11-30T02:30")
        task = next(item for item in self.jobs(at)["tasks"] if item["kind"] == "intraday")
        with patch.object(monitor, "collect_prices", return_value={"status": "collected"}), connect(self.home) as db:
            monitor.collect_task(db, self.home, settings(db), monitor.config(db), task["id"], at)
        early = self.jobs(at + timedelta(minutes=14))
        self.assertEqual(early["schedule_context"]["markets"][0]["active_segment"]["last_attempted_at"], at.isoformat())
        self.assertNotIn("intraday", {task["kind"] for task in early["tasks"]})
        self.assertIn("intraday", {task["kind"] for task in self.jobs(at + timedelta(minutes=15))["tasks"]})

        for hhmm, expected, excluded in (("03:30", "break", "intraday"), ("05:15", "intraday", "break"),
                                         ("06:45", "intraday", None), ("07:10", "close", "intraday")):
            kinds = {item["kind"] for item in self.jobs(utc(f"2026-11-30T{hhmm}"))["tasks"]}
            self.assertIn(expected, kinds)
            if excluded:
                self.assertNotIn(excluded, kinds)

        with connect(self.home) as db:
            monitor.configure(db, {"interval_minutes": 20}, True)
        next_open = utc("2026-12-01T01:30")
        early = self.jobs(next_open + timedelta(minutes=19))
        self.assertEqual(early["schedule_context"]["interval_minutes"], 20)
        self.assertNotIn("intraday", {task["kind"] for task in early["tasks"]})
        self.assertIn("intraday", {task["kind"] for task in self.jobs(next_open + timedelta(minutes=20))["tasks"]})

    def test_off_hours_research_uses_last_attempt_and_defers_during_trading(self):
        self.select(["SH:600000"])
        evening = utc("2026-11-30T11:00")  # 19:00 in Beijing.
        first = self.jobs(evening)
        research, = [task for task in first["tasks"] if task["kind"] == "research"]
        self.assertIsNone(first["schedule_context"]["research"]["last_attempted_at"])
        with patch.object(monitor, "run_research", return_value={"status": "awaiting_research"}), connect(self.home) as db:
            monitor.collect_task(db, self.home, settings(db), monitor.config(db), research["id"], evening)
            monitor.finish_task(db, research["id"], {"summary": "", "coverage": [], "changed": False}, evening)
        before_due = self.jobs(evening + timedelta(hours=5, minutes=59))
        self.assertEqual(before_due["schedule_context"]["research"]["last_attempted_at"], evening.isoformat())
        self.assertNotIn("research", {task["kind"] for task in before_due["tasks"]})
        following = self.jobs(evening + timedelta(hours=6))
        second, = [task for task in following["tasks"] if task["kind"] == "research"]
        self.assertNotEqual(second["id"], research["id"])
        self.assertEqual(second["due_at"], utc("2026-11-30T17:00").isoformat())
        opening = self.jobs(utc("2026-12-01T01:45"))
        self.assertTrue(opening["schedule_context"]["research"]["paused_for_trading"])
        self.assertNotIn("research", {task["kind"] for task in opening["tasks"]})

    def test_research_uses_longest_common_gap_when_all_are_short(self):
        start = utc("2026-11-30T00:00")
        with connect(self.home) as db:
            db.executescript(monitor.SCHEMA)
            monitor.configure(db, {
                "instruments": ["METALS:GOLD", "OTHER:GOLD"],
                "venues": {code: {"timezone": "UTC", "unit": "troy_ounce",
                                  "calendar_source": "https://example.org/calendar"} for code in ("METALS", "OTHER")},
            }, True)
            monitor.import_calendar(db, [
                {"market": code, "date": "2026-11-30", "source": "https://example.org/calendar", "segments": [],
                 "windows": [[f"2026-11-30T{left}:00+00:00", f"2026-11-30T{right}:00+00:00"] for left, right in hours]}
                for code, hours in {
                    "METALS": [("00:30", "02:00"), ("05:30", "07:00"), ("08:00", "16:00"), ("17:00", "23:00")],
                    "OTHER": [("01:30", "02:30"), ("06:30", "07:30"), ("15:30", "17:30"), ("22:30", "23:30")],
                }.items()
            ], True)

        self.assertFalse(any(task["kind"] == "research" for task in self.jobs(start)["tasks"]))
        during_trade = self.jobs(start + timedelta(hours=2))
        window = during_trade["schedule_context"]["research"]["window"]
        self.assertEqual(window, {"start_at": utc("2026-11-30T02:30").isoformat(),
                                  "end_at": utc("2026-11-30T05:30").isoformat(), "reason": "longest_gap"})
        self.assertFalse(any(task["kind"] == "research" for task in during_trade["tasks"]))
        in_gap = start + timedelta(hours=4)
        state = self.jobs(in_gap)
        self.assertEqual(state["schedule_context"]["research"]["due_reason"], "longest_gap")
        task, = [item for item in state["tasks"] if item["kind"] == "research"]
        with patch.object(monitor, "run_research", return_value={"status": "awaiting_research"}), connect(self.home) as db:
            result = monitor.collect_task(db, self.home, settings(db), monitor.config(db), task["id"], in_gap)
            self.assertEqual(result["status"], "awaiting_research")
            monitor.finish_task(db, task["id"], {"summary": "", "coverage": [], "changed": False}, in_gap)
        self.assertFalse(any(task["kind"] == "research" for task in self.jobs(in_gap + timedelta(minutes=15))["tasks"]))

    def test_research_deadline_applies_during_trading_until_finished(self):
        start = utc("2026-11-30T00:15")
        with connect(self.home) as db:
            db.executescript(monitor.SCHEMA)
            monitor.configure(db, {
                "research_hours": 48, "instruments": ["METALS:GOLD"],
                "venues": {"METALS": {"timezone": "UTC", "unit": "troy_ounce",
                                      "calendar_source": "https://example.org/calendar"}},
            }, True)
            monitor.import_calendar(db, {
                "market": "METALS", "date": "2026-12-01", "source": "https://example.org/calendar", "segments": [],
                "windows": [["2026-11-30T00:00:00+00:00", "2026-12-01T23:30:00+00:00"]],
            }, True)
        first = self.jobs(start)
        deadline = start + timedelta(hours=24)
        fallback_at = deadline - timedelta(minutes=15)
        context = first["schedule_context"]["research"]
        self.assertEqual(context["deadline_at"], deadline.isoformat())
        self.assertEqual(context["window"], {"start_at": fallback_at.isoformat(), "end_at": deadline.isoformat(),
                                              "reason": "deadline"})
        almost = self.jobs(fallback_at - timedelta(minutes=1))
        self.assertFalse(any(task["kind"] == "research" for task in almost["tasks"]))

        state = self.jobs(fallback_at)
        self.assertEqual(state["schedule_context"]["research"]["due_reason"], "deadline")
        self.assertTrue(any(task["kind"] == "intraday" for task in state["tasks"]))
        task, = [item for item in state["tasks"] if item["kind"] == "research"]
        with patch.object(monitor, "run_research", return_value={"status": "awaiting_research"}), connect(self.home) as db:
            monitor.collect_task(db, self.home, settings(db), monitor.config(db), task["id"], fallback_at)
        resume_at = deadline
        resume = self.jobs(resume_at)
        self.assertEqual(resume["schedule_context"]["research"]["deadline_at"], deadline.isoformat())
        self.assertIn(task["id"], {item["id"] for item in resume["tasks"]})
        with connect(self.home) as db:
            monitor.finish_task(db, task["id"], {"summary": "", "coverage": [], "changed": False}, resume_at)
        done = self.jobs(resume_at)
        self.assertEqual(done["schedule_context"]["research"]["deadline_at"], (resume_at + timedelta(hours=24)).isoformat())
        self.assertFalse(any(item["kind"] == "research" for item in done["tasks"]))

    def test_sge_night_is_part_of_monday_and_holidays_remove_night(self):
        regular = sessions.session("SGE", date(2026, 11, 30), {})
        self.assertEqual(regular["segments"], [
            (utc("2026-11-27T12:00"), utc("2026-11-27T18:30")),
            (utc("2026-11-30T01:00"), utc("2026-11-30T07:30")),
        ])
        reopened = sessions.session("SGE", date(2026, 10, 8), {})
        self.assertEqual(reopened["segments"], [(utc("2026-10-08T01:00"), utc("2026-10-08T07:30"))])
        self.assertEqual(sessions.session("SGE", date(2026, 10, 1), {})["segments"], [])
        self.select(["SGE:AU99.99"])
        self.assertFalse(any(job["kind"] == "intraday" for job in self.jobs(utc("2026-09-30T12:05"))["tasks"]))
        self.assertTrue(any(job["kind"] == "intraday" for job in self.jobs(utc("2026-11-30T04:15"))["tasks"]))
        midnight = utc("2026-11-27T16:07")
        state = self.jobs(midnight)
        night = next(job for job in state["tasks"] if job["kind"] == "intraday")
        self.assertEqual(night["session_date"], "2026-11-30")
        monday = next(day for day in state["schedule_context"]["markets"][0]["calendar"]
                      if day["trading_day"] == "2026-11-30")
        self.assertEqual(monday["segments"][0], [utc("2026-11-27T12:00").isoformat(),
                                                utc("2026-11-27T18:30").isoformat()])
        end_snapshot = next(job for job in self.jobs(utc("2026-11-27T18:31"))["tasks"]
                            if job["kind"] == "segment_close")
        self.assertEqual((end_snapshot["session_date"], len(end_snapshot["segments"])), ("2026-11-30", 1))

        response = Mock()
        response.json.return_value = {
            "heyue": "Au99.99", "times": ["23:59", "00:00", "00:06", "00:07", "09:00"],
            "data": ["770", "771", "772", "999", "999"], "delaystr": "2026年11月28日 00:06:57",
        }
        with connect(self.home) as db:
            monitor.change_strategy(db, "SGE:AU99.99", {"body": "Check whether price rose above 771."},
                                    "en", midnight, confirm=True)
        with patch("requests.get", return_value=response), connect(self.home) as db:
            result = monitor.collect_task(db, self.home, settings(db), monitor.config(db), night["id"], midnight)
        packet = result["observations"][0]["evaluation"]
        self.assertTrue(packet["price_only"])
        self.assertEqual(packet["latest"]["close"], "772")
        self.assertEqual([row["close"] for row in packet["intraday_history"]], ["770", "771"])
        self.assertEqual(packet["latest"]["volume"], "")
        self.assertEqual(packet["latest"]["high"], "")
        evidence = [packet["intraday_history"][-1]["end_at"], packet["latest"]["end_at"]]
        with connect(self.home) as db:
            with self.assertRaisesRegex(ValueError, "price-only inputs"):
                monitor.decide(db, packet["id"], {"status": "met", "reason": "Volume increased", "evidence": evidence,
                               "required_fields": ["close", "volume"]}, monitor.config(db), [], midnight)
            db.rollback()
            result = monitor.decide(db, packet["id"], {"status": "met", "reason": "Price crossed 771",
                                    "evidence": evidence, "required_fields": ["close"]},
                                    monitor.config(db), [], midnight)
            self.assertIn("alert_id", result)

    def test_custom_gold_venue_uses_selected_imported_feed(self):
        at = utc("2026-11-30T10:16")
        with connect(self.home) as db:
            db.executescript(monitor.SCHEMA)
            monitor.configure(db, {
                "instruments": ["METALS:GOLD"],
                "venues": {"METALS": {"timezone": "UTC", "calendar_source": "https://example.org/calendar",
                                      "unit": "troy_ounce"}},
                "data_sources": {"METALS:GOLD": "Licensed Feed"},
            }, True)
            monitor.import_calendar(db, {
                "market": "METALS", "date": "2026-11-30", "source": "https://example.org/calendar", "segments": [],
                "windows": [["2026-11-30T09:00:00+00:00", "2026-11-30T16:00:00+00:00"]],
            }, True)
            bars.import_bars(self.home, "csv", [{
                "instrument": "METALS:GOLD", "date": "2026-11-30", "start_at": "2026-11-30T10:10:00+00:00",
                "end_at": "2026-11-30T10:15:00+00:00", "interval_minutes": 5, "currency": "USD",
                "source": "Licensed Feed", "source_url": "https://example.org/feed",
                "open": "20", "high": "22", "low": "19", "close": "21", "volume": "100",
            }], monitor.calendar_overrides(db), at, monitor.config(db)["venues"])
        task = next(item for item in self.jobs(at)["tasks"] if item["kind"] == "intraday")
        with patch.object(bars, "collect_bars") as network, connect(self.home) as db:
            result = monitor.collect_task(db, self.home, settings(db), monitor.config(db), task["id"], at)
        network.assert_not_called()
        row = result["observations"][0]["latest"]
        self.assertEqual((row["market"], row["unit"], row["source"]), ("METALS", "troy_ounce", "Licensed Feed"))

    def test_research_exposes_calendar_checks_even_when_feeds_fail(self):
        self.select(["SH:600000", "AAPL", "BTC-USDT"])
        at = utc("2026-12-31T08:30")
        task = next(item for item in self.jobs(at)["tasks"] if item["kind"] == "research")
        with (patch.object(events, "fed_events", side_effect=TimeoutError),
              patch.object(events, "ecb_events", return_value=[]),
              patch.object(events, "bls_events", side_effect=TimeoutError),
              connect(self.home) as db):
            research = monitor.collect_task(db, self.home, settings(db), monitor.config(db), task["id"], at)
        calendars = {row["market"]: row for row in research["calendar_review"]}
        self.assertEqual(calendars["SH"]["after_date"], "2026-12-31")
        self.assertEqual(calendars["SH"]["first_uncovered_date"], "2027-01-01")
        self.assertEqual(calendars["US"]["date"], "2027-01-04")
        self.assertEqual(calendars["CRYPTO"]["status"], "continuous")
        self.assertEqual(research["coverage"][0]["status"], "unavailable")
        self.assertIn("central_bank", research["event_review"]["kinds"])
        self.assertTrue(research["sources"]["market_news_global"])

        base = {"market": "SH", "source": sessions.CN_SOURCES["SH"], "verified_at": at.isoformat()}
        with connect(self.home) as db:
            monitor.import_calendar(db, [
                {**base, "date": "2027-01-01", "segments": []},
                {**base, "date": "2027-01-04", "segments": [["09:30", "11:30"], ["13:00", "15:00"]]},
            ], confirm=True)
            next_day, = sessions.next_trading_days(["SH:600000"], at, monitor.calendar_overrides(db))
        self.assertEqual(next_day["date"], "2027-01-04")
        self.assertEqual(next_day["verified_at"], at.isoformat())

    def test_strategy_with_fresh_historical_evidence(self):
        self.select(["AAPL"])
        at = utc("2026-11-27T15:02")
        task = next(item for item in self.jobs(at)["tasks"] if item["kind"] == "intraday")
        seed = {"open": "20", "high": "22", "low": "19", "close": "21", "volume": "100"}
        rows = [bars.bar("AAPL", "US", "2026-11-27", utc(f"2026-11-27T14:{minute}"), 5, "USD", "test", seed)
                for minute in (50, 55)]
        with connect(self.home) as db:
            preview = monitor.change_strategy(db, "AAPL", {"body": "Compare with the preceding closing price"}, "en", at)
            self.assertTrue(preview["preview"])
            self.assertIsNone(monitor.strategy(db, "AAPL"))
            monitor.change_strategy(db, "AAPL", {"body": "Compare with the preceding closing price"},
                                    "en", at, confirm=True)
        with patch.object(bars, "collect_bars", return_value=(rows, {}, [])) as source, connect(self.home) as db:
            result = monitor.collect_task(db, self.home, settings(db), monitor.config(db), task["id"], at)
            packet = result["observations"][0]["evaluation"]
        with patch.object(bars, "collect_bars", source) as retry, connect(self.home) as db:
            recovered = monitor.collect_task(db, self.home, settings(db), monitor.config(db), task["id"], at)
            self.assertEqual(recovered["observations"][0]["evaluation"]["id"], packet["id"])
        self.assertEqual(retry.call_count, 1)
        with connect(self.home) as db:
            with self.assertRaisesRegex(ValueError, "current and historical"):
                monitor.decide(db, packet["id"], {"status": "met", "reason": "Only one point",
                                "evidence": [rows[-1]["end_at"]]}, monitor.config(db), [], at)
            db.rollback()
            alert = monitor.decide(db, packet["id"], {"status": "met", "reason": "The review condition was met",
                                   "evidence": [row["end_at"] for row in rows]}, monitor.config(db), [], at)
            self.assertEqual(monitor.pending(db, at)[0]["id"], alert["alert_id"])
            self.assertEqual(monitor.pending(db, at + timedelta(minutes=15)), [])
        self.assertEqual(self.jobs(at)["pending_evaluations"], [])

    def test_import_validates_bar_grid_and_round_trips_all_formats(self):
        at = utc("2026-11-27T19:00")
        row = {"instrument": "AAPL", "date": "2026-11-27", "start_at": "2026-11-27T09:30:00-05:00",
               "end_at": "2026-11-27T09:35:00-05:00", "interval_minutes": 5, "currency": "USD",
               "source": "Example data", "source_url": "https://example.org/market",
               "open": "20", "high": "22", "low": "19", "close": "21", "volume": "100"}
        for file_format in ("csv", "xlsx", "parquet"):
            with self.subTest(file_format=file_format):
                bars.import_bars(self.home, file_format, [row], {}, at)
                saved, = bars.history(self.home, file_format, "AAPL", "2026-11-27")
                self.assertEqual(saved["end_at"], "2026-11-27T14:35:00+00:00")
                self.assertEqual(saved["source_url"], row["source_url"])
        with self.assertRaisesRegex(ValueError, "completed regular-session"):
            bars.import_bars(self.home, "csv", [{**row, "end_at": "2026-11-27T09:36:00-05:00"}], {}, at)

    def test_close_recovers_incomplete_archive_without_duplicate_brief(self):
        self.select(["AAPL"])
        with connect(self.home) as db:
            configured = monitor.configure(db, {"close_bar_minutes": 90}, True)
            self.assertNotIn("warnings", monitor.with_config_warnings({**configured, "close_bar_minutes": 60}, "zh-hans"))
            self.assertEqual(monitor.with_config_warnings(configured, "zh-hans")["warnings"][0]["code"],
                             "close_bar_interval_over_one_hour")
        at = utc("2026-11-27T18:11")
        task = next(item for item in self.jobs(at)["tasks"] if item["kind"] == "close")
        opening = utc("2026-11-27T14:30")
        seed = {"open": "20", "high": "22", "low": "19", "close": "21", "volume": "100"}
        rows = [bars.bar("AAPL", "US", "2026-11-27", opening + timedelta(minutes=5 * index),
                         5, "USD", "test", seed) for index in range(42)]
        daily = {key: rows[0][key] for key in bars.FIELDS}
        responses = {"prices": {"observations": [daily], "errors": [], "headlines": []}}
        brief = {"summary": "Daily close", "coverage": []}
        for offset, prices, complete in ((0, rows[1:], False), (31, rows[:1], True)):
            check = at + timedelta(minutes=offset)
            with (patch.object(bars, "collect_bars", return_value=(prices, {}, [])),
                  patch.object(monitor.market_batch, "collect", return_value=responses),
                  connect(self.home) as db):
                result = monitor.collect_task(db, self.home, settings(db), monitor.config(db), task["id"], check)
                self.assertEqual(result["archive_incomplete"], not complete)
                self.assertEqual(result["observations"][0]["requested_interval_minutes"], 90)
                self.assertEqual(result["observations"][0]["coverage"]["interval_minutes"], 90 if complete else 5)
            with connect(self.home) as db:
                completed = monitor.finish_task(db, task["id"], brief, check)
                self.assertEqual(completed["status"], "finished" if complete else "archive_incomplete")
        archived = bars.history(self.home, "csv", "AAPL", "2026-11-27")
        aggregates = [row for row in archived if row["interval_minutes"] == "90"]
        self.assertEqual(len(archived), 45)
        self.assertEqual([row["volume"] for row in aggregates], ["1800", "1800", "600"])
        self.assertNotIn(task["id"], {item["id"] for item in self.jobs(at + timedelta(hours=1))["tasks"]})

    def test_close_rollup_respects_breaks_and_missing_bars(self):
        segments = [(utc("2026-11-27T01:30"), utc("2026-11-27T02:00")),
                    (utc("2026-11-27T05:00"), utc("2026-11-27T05:15"))]
        rows = []
        for index, (start, _) in enumerate(sorted(bars.intervals(segments, 5, segments[-1][1]))):
            seed = {"open": 10 + index, "high": 12 + index, "low": 9 + index, "close": 11 + index, "volume": 1}
            rows.append(bars.bar("0700.HK", "HK", "2026-11-27", bars.moment(start), 5, "HKD", "test", seed))
        rolled = list(bars.aggregate_bars(rows, segments, segments[-1][1], 90))
        self.assertEqual([(row["open"], row["high"], row["low"], row["close"], row["volume"]) for row in rolled],
                         [("10", "17", "9", "16", "6"), ("16", "20", "15", "19", "3")])
        self.assertEqual(list(bars.aggregate_bars(rows[1:], segments, segments[-1][1], 90)), rolled[1:])

    def test_event_change_and_verified_halt(self):
        self.select(["AAPL"])
        at = utc("2026-11-27T14:45")
        event = {"id": "aapl:example", "title": "Example release", "kind": "earnings", "status": "confirmed",
                 "precision": "datetime", "timezone": "America/New_York", "starts_at": "2026-11-27T11:00:00-05:00",
                 "instruments": ["AAPL"], "importance": "high", "source_urls": ["https://example.org/ir"],
                 "verified_at": at.isoformat()}
        with connect(self.home, public=True) as db:
            db.executescript(events.SCHEMA)
            events.ingest(db, event, at)
            self.assertTrue(events.ingest(db, event, at)["reused"])
        self.assertEqual(self.jobs(at)["pending_alerts"][0]["reason"], "upcoming")
        later = at + timedelta(minutes=1)
        with connect(self.home, public=True) as db:
            events.ingest(db, {**event, "status": "rescheduled", "starts_at": "2026-11-27T12:00:00-05:00"}, later)
            events.ingest(db, {**event, "id": "aapl:halt", "kind": "trading_halt", "importance": "normal",
                              "starts_at": "2026-11-27T09:45:00-05:00"}, later)
            self.assertEqual(len(events.records(db, "aapl:example", revisions=True)), 2)
        changed = self.jobs(later)
        self.assertEqual([item["reason"] for item in changed["pending_alerts"]], ["event_changed"])
        upcoming, = changed["schedule_context"]["upcoming_events"]
        self.assertEqual((upcoming["id"], upcoming["status"], upcoming["starts_at"]),
                         ("aapl:example", "rescheduled", utc("2026-11-27T17:00").isoformat()))
        task = next(item for item in changed["tasks"] if item["kind"] == "intraday")
        with connect(self.home) as db:
            result = monitor.collect_task(db, self.home, settings(db), monitor.config(db), task["id"], later)
        self.assertEqual(result["observations"][0]["status"], "halted")


if __name__ == "__main__":
    unittest.main()
