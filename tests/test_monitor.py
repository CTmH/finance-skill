import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import finance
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

    def jobs(self, at, **scope):
        with connect(self.home) as db:
            db.executescript(monitor.SCHEMA)
            return monitor.tick(db, self.home, monitor.config(db), at, **scope)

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
        at = utc("2026-11-27T03:45")
        for market, kind in (("SH", "break"), ("HK", "intraday"), ("CRYPTO", "intraday")):
            scope = {"session_date": "2026-11-27"} if market != "CRYPTO" else {}
            task, = [item for item in self.jobs(at, mode="trading", venue=market, **scope)["tasks"]
                     if item["kind"] == kind]
            self.assertEqual((task["market"], task["kind"]), (market, kind))
        later = self.jobs(utc("2026-11-28T00:00"), mode="trading", venue="CRYPTO")
        close, = [item for item in later["tasks"] if item["kind"] == "close"]
        self.assertEqual(close["session_date"], "2026-11-27")

    def test_trading_jobs_are_pinned_and_stop_after_saved_close(self):
        self.select(["SH:600000", "0700.HK", "AAPL"])
        scope = {"mode": "trading", "venue": "SH", "session_date": "2026-11-30"}
        self.assertEqual(self.jobs(utc("2026-11-30T01:20"), **scope)["tasks"], [])
        lunch = self.jobs(utc("2026-11-30T03:32"), **scope)
        self.assertEqual([(item["kind"], item["market"]) for item in lunch["tasks"]], [("break", "SH")])
        at = utc("2026-11-30T07:15")
        self.assertEqual([item["kind"] for item in self.jobs(at, mode="trading", venue="HK",
                                                             session_date="2026-11-30")["tasks"]], ["intraday"])
        close, = self.jobs(at, **scope)["tasks"]
        self.assertEqual(close["kind"], "close")
        with patch.object(monitor, "collect_prices", return_value={"status": "awaiting_research",
                                                                  "archive_incomplete": False}), connect(self.home) as db:
            monitor.collect_task(db, self.home, settings(db), monitor.config(db), close["id"], at)
            monitor.finish_task(db, close["id"], {"summary": "Daily summary", "coverage": []}, at)
        with connect(self.home) as db:
            count = db.execute("SELECT count(*) FROM monitor_tasks").fetchone()[0]
            alerts = monitor.list_alerts(db, self.home, at, **scope)
            self.assertEqual(monitor.list_alerts(db, self.home, at, mode="research"), [])
            self.assertEqual(db.execute("SELECT count(*) FROM monitor_tasks").fetchone()[0], count)
        self.assertEqual({item["kind"] for item in alerts}, {"brief", "trading_stop"})
        stop, = [a for a in alerts if a["kind"] == "trading_stop"]
        self.assertEqual((stop["market"], stop["session_date"]), ("SH", "2026-11-30"))
        next_day = self.jobs(at + timedelta(days=1), **scope)
        self.assertEqual(next_day["tasks"], [])
        self.assertEqual([a["id"] for a in next_day["pending_alerts"] if a["kind"] == "trading_stop"], [stop["id"]])

    def test_monitor_cli_uses_scoped_commands_and_reads_an_empty_alert_queue(self):
        def command(*args):
            return finance.run(finance.parser().parse_args(["--data-dir", str(self.home), "monitor", *args]))

        self.assertEqual(command("alerts", "trading", "SH", "--session-date", "2026-11-30"), [])
        self.assertEqual(command("alerts", "research"), [])
        self.assertEqual(command("alerts"), [])
        with connect(self.home) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name='monitor_tasks'").fetchone())
        self.assertIn("tasks", command("trading", "SH"))
        with self.assertRaisesRegex(ValueError, "five-field"):
            command("trading", "SH", "--cron-expr", "15")
        self.assertIn("tasks", command("trading", "SH", "--session-date", "2026-11-30"))
        with self.assertRaisesRegex(ValueError, "research_timezone"):
            command("research")

    def test_close_summary_checks_holiday_and_restores_friday_coverage(self):
        self.select(["SH:600000"])
        with connect(self.home) as db:
            monitor.import_calendar(db, {"market": "SH", "date": "2026-11-27", "segments": [],
                                         "source": sessions.CN_SOURCES["SH"]}, True)
        full = "*/15 9-15 * * 1-5"
        weekdays = "*/15 9-15 * * 1-4"
        for day, expression, expected in (("2026-11-26", full, weekdays), ("2026-11-30", weekdays, full)):
            at = utc(f"{day}T07:00")
            state = self.jobs(at, mode="trading", venue="SH", cron_expr=expression)
            task, = state["tasks"]
            self.assertEqual((task["kind"], task["session_date"]), ("close", day))
            with (patch.object(monitor, "collect_prices", return_value={"status": "awaiting_research",
                                                                       "archive_incomplete": False}),
                  connect(self.home) as db):
                result = monitor.collect_task(db, self.home, settings(db), monitor.config(db), task["id"], at)
                review = result["cron_review"]
                self.assertEqual(review["suggested_expression"], expected)
                monitor.finish_task(db, task["id"], {"summary": "Daily summary", "coverage": []}, at)
            with connect(self.home) as db:
                alerts = monitor.list_alerts(db, self.home, at, mode="trading", venue="SH", session_date=day)
            alert, = alerts
            self.assertEqual(alert["kind"], "brief")
            self.assertEqual(alert["cron_review"], review)
            if expression == full:
                self.assertEqual(review["next_trading_day"]["date"], "2026-11-30")
                self.assertEqual(review["closed_triggers"], ["2026-11-27"])
            else:
                self.assertEqual(review["missing"][0]["date"], "2026-12-04")
        holiday = self.jobs(utc("2026-11-27T02:00"), mode="trading", venue="SH", cron_expr=full)
        self.assertEqual(holiday["tasks"], [])

    def test_cron_review_flags_missing_close_without_changing_the_hours(self):
        task = {"market": "SH", "session_date": "2026-11-30",
                "cron": {"expression": "*/15 1-6 * * 1-5", "timezone": "UTC"}}
        review = monitor.cron.review(task, {}, {})
        self.assertEqual(review["status"], "review")
        self.assertEqual(review["missing"][0], {"date": "2026-12-01", "missing": ["close"]})
        self.assertNotIn("suggested_expression", review)

    def test_recurring_research_uses_last_slot_before_deadline(self):
        self.select(["SH:600000"])
        with connect(self.home) as db:
            monitor.configure(db, {"research_timezone": "UTC", "research_cron_times": ["02:00", "06:00"],
                                   "research_hours": 24}, True)
        first_at = utc("2026-11-30T05:55")
        first, = self.jobs(first_at, mode="research")["tasks"]
        with patch.object(monitor, "run_research", return_value={"status": "awaiting_research"}), connect(self.home) as db:
            monitor.collect_task(db, self.home, settings(db), monitor.config(db), first["id"], first_at)
            monitor.finish_task(db, first["id"], {"summary": "", "coverage": [], "changed": False}, first_at)
            monitor.configure(db, {"research_hours": 4}, True)
        second_at = utc("2026-11-30T06:00")
        second, = self.jobs(second_at, mode="research")["tasks"]
        with patch.object(monitor, "run_research", return_value={"status": "awaiting_research"}), connect(self.home) as db:
            monitor.collect_task(db, self.home, settings(db), monitor.config(db), second["id"], second_at)
            monitor.configure(db, {"research_hours": 24}, True)
        at = utc("2026-12-01T02:00")
        state = self.jobs(at, mode="research")
        self.assertEqual(state["schedule_context"]["research"]["due_reason"], "deadline")
        task, = [item for item in state["tasks"] if item["kind"] == "research"]
        self.assertEqual(task["id"], second["id"])
        resumed_at = utc("2026-12-01T06:00")
        resumed = self.jobs(resumed_at, mode="research")
        self.assertIn(task["id"], {item["id"] for item in resumed["tasks"]})
        with connect(self.home) as db:
            monitor.finish_task(db, task["id"], {"summary": "", "coverage": [], "changed": False}, resumed_at)
        done = self.jobs(resumed_at, mode="research")
        self.assertEqual(done["schedule_context"]["research"]["deadline_at"],
                         (resumed_at + timedelta(hours=24)).isoformat())

    def test_scoped_trading_honors_early_closes_and_night_session_date(self):
        self.select(["AAPL", "0700.HK", "SGE:AU99.99"])
        for venue, day, due in (("US", "2026-11-27", utc("2026-11-27T18:00")),
                                ("HK", "2026-12-24", utc("2026-12-24T04:10"))):
            scope = {"mode": "trading", "venue": venue, "session_date": day}
            self.assertNotIn("close", {item["kind"] for item in self.jobs(due - timedelta(minutes=1), **scope)["tasks"]})
            task, = self.jobs(due, **scope)["tasks"]
            self.assertEqual((task["kind"], task["session_date"]), ("close", day))
        night, = self.jobs(utc("2026-11-27T16:10"), mode="trading", venue="SGE",
                           session_date="2026-11-30")["tasks"]
        self.assertEqual((night["kind"], night["session_date"]), ("intraday", "2026-11-30"))
        recurring, = self.jobs(utc("2026-11-27T16:10"), mode="trading", venue="SGE")["tasks"]
        self.assertEqual(recurring["id"], night["id"])

    def test_close_reuses_work_saved_with_the_old_delay(self):
        instruments = ["AAPL"]
        self.select(instruments)
        day = date(2026, 11, 27)
        session = sessions.session("US", day, {})
        closing = session["close"]
        previous_due = closing + timedelta(minutes=10)
        previous = monitor.task_data("close", "US", day.isoformat(), instruments, session, previous_due)
        with connect(self.home) as db:
            db.execute("INSERT INTO monitor_tasks VALUES (?, ?, ?, ?, ?)",
                       (previous["id"], monitor.dump(previous),
                        monitor.dump({"brief": {"summary": "Saved"}, "archive_incomplete": False}),
                        previous_due.isoformat(), previous_due.isoformat()))
        result = self.jobs(previous_due, mode="trading", venue="US", session_date=day.isoformat())
        self.assertEqual(result["tasks"], [])
        self.assertEqual([item["kind"] for item in result["pending_alerts"]], ["trading_stop"])
        with connect(self.home) as db:
            rows = db.execute("SELECT id FROM monitor_tasks").fetchall()
        self.assertEqual([row["id"] for row in rows], [previous["id"]])

    def test_research_excludes_legacy_opening_reminders(self):
        self.select(["AAPL"])
        at = utc("2026-11-30T21:00")
        with connect(self.home) as db:
            monitor.configure(db, {"research_timezone": "UTC"}, True)
            monitor.queue(db, "legacy", "market_open_reminder", {}, at)
        self.assertEqual(self.jobs(at, mode="research")["pending_alerts"], [])

    def test_tracked_fx_schedules_daily_archive_and_retries_missing_rates(self):
        with connect(self.home) as db:
            db.executescript(monitor.SCHEMA)
            monitor.configure(db, {"research_timezone": "UTC"}, True)

        def jobs(at):
            return self.jobs(at, mode="research")
        with connect(self.home) as db:
            monitor.portfolio.track(db, "HKD/CNY", "watchlist")
        at = utc("2026-11-29T18:00")
        state = jobs(at)
        self.assertEqual(state["issues"], [])
        job, = [item for item in state["tasks"] if item["market"] == "FX"]
        self.assertEqual((job["kind"], job["session_date"]), ("fx_daily", "2026-11-27"))
        self.assertEqual(job["instruments"], ["HKD/CNY"])
        self.assertEqual(job["due_at"], utc("2026-11-27T17:00").isoformat())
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
                retry = jobs(at + timedelta(minutes=15))
                self.assertNotIn(job["id"], {item["id"] for item in retry["tasks"]})
                due = jobs(at + timedelta(minutes=30))
                self.assertIn(job["id"], {item["id"] for item in due["tasks"]})
        self.assertEqual(monitor.market.same_day(self.home, "csv", job["session_date"]), [rate])
        self.assertFalse(any(item["kind"] == "fx_daily" for item in jobs(at + timedelta(hours=1))["tasks"]))


    def test_a_share_samples_follow_cron_and_stop_at_close(self):
        def jobs(at):
            return self.jobs(at, mode="trading", venue="SH", session_date="2026-11-30")
        self.select(["SH:600000"])
        first_open = utc("2026-11-30T01:30")
        first = jobs(first_open)
        opening, = first["tasks"]
        self.assertEqual(opening["kind"], "intraday")
        self.assertEqual(opening["due_at"], first_open.isoformat())

        at = utc("2026-11-30T02:30")
        task = next(item for item in jobs(at)["tasks"] if item["kind"] == "intraday")
        with patch.object(monitor, "collect_prices", return_value={"status": "collected"}), connect(self.home) as db:
            monitor.collect_task(db, self.home, settings(db), monitor.config(db), task["id"], at)
        early = jobs(at + timedelta(seconds=30))
        self.assertNotIn("intraday", {task["kind"] for task in early["tasks"]})
        self.assertIn("intraday", {task["kind"] for task in jobs(at + timedelta(minutes=1))["tasks"]})

        for hhmm, expected, excluded in (("03:30", "break", "intraday"), ("05:15", "intraday", "break"),
                                         ("06:45", "intraday", None), ("07:00", "close", "intraday")):
            kinds = {item["kind"] for item in jobs(utc(f"2026-11-30T{hhmm}"))["tasks"]}
            self.assertIn(expected, kinds)
            if excluded:
                self.assertNotIn(excluded, kinds)

        with connect(self.home) as db:
            db.execute("UPDATE monitor_config SET data=json_set(data, '$.interval_minutes', 20)")
            self.assertNotIn("interval_minutes", monitor.config(db))
        next_open = utc("2026-12-01T01:30")
        early = self.jobs(next_open + timedelta(minutes=1), mode="trading", venue="SH", session_date="2026-12-01")
        self.assertIn("intraday", {task["kind"] for task in early["tasks"]})

    def test_research_and_market_collection_can_run_concurrently(self):
        self.select(["SH:600000"])
        with connect(self.home) as db:
            monitor.configure(db, {"research_timezone": "Asia/Shanghai", "research_cron_times": ["03:00", "10:30"]}, True)
        at = utc("2026-11-30T02:30")
        research = self.jobs(at, mode="research")
        collection = self.jobs(at, mode="trading", venue="SH", session_date="2026-11-30")
        self.assertEqual(research["schedule_context"]["research"]["due_reason"], "routine")
        self.assertEqual([task["kind"] for task in research["tasks"]], ["research"])
        self.assertEqual([task["kind"] for task in collection["tasks"]], ["intraday"])

        both_running = Barrier(2, timeout=5)

        def research_result(*args):
            both_running.wait()
            return {"status": "awaiting_research"}

        def prices_result(*args):
            both_running.wait()
            return {"status": "collected", "observations": []}

        def collect(state):
            with connect(self.home) as db:
                return monitor.collect_task(db, self.home, settings(db), monitor.config(db), state["tasks"][0]["id"], at)

        with (patch.object(monitor, "run_research", side_effect=research_result),
              patch.object(monitor, "collect_prices", side_effect=prices_result),
              ThreadPoolExecutor(max_workers=2) as workers):
            results = list(workers.map(collect, (research, collection)))
        self.assertEqual([result["status"] for result in results], ["awaiting_research", "collected"])

    def test_sge_night_is_part_of_monday_and_holidays_remove_night(self):
        def jobs(at):
            return self.jobs(at, mode="trading", venue="SGE", session_date="2026-11-30")
        regular = sessions.session("SGE", date(2026, 11, 30), {})
        self.assertEqual(regular["segments"], [
            (utc("2026-11-27T12:00"), utc("2026-11-27T18:30")),
            (utc("2026-11-30T01:00"), utc("2026-11-30T07:30")),
        ])
        reopened = sessions.session("SGE", date(2026, 10, 8), {})
        self.assertEqual(reopened["segments"], [(utc("2026-10-08T01:00"), utc("2026-10-08T07:30"))])
        self.assertEqual(sessions.session("SGE", date(2026, 10, 1), {})["segments"], [])
        self.select(["SGE:AU99.99"])
        self.assertFalse(any(job["kind"] == "intraday" for job in jobs(utc("2026-09-30T12:05"))["tasks"]))
        self.assertTrue(any(job["kind"] == "intraday" for job in jobs(utc("2026-11-30T04:15"))["tasks"]))
        midnight = utc("2026-11-27T16:07")
        state = jobs(midnight)
        night = next(job for job in state["tasks"] if job["kind"] == "intraday")
        self.assertEqual(night["session_date"], "2026-11-30")
        self.assertEqual(night["segments"][0], [utc("2026-11-27T12:00").isoformat(),
                                               utc("2026-11-27T18:30").isoformat()])
        end_snapshot = next(job for job in jobs(utc("2026-11-27T18:31"))["tasks"]
                            if job["kind"] == "segment_close")
        self.assertEqual((end_snapshot["session_date"], len(end_snapshot["segments"])), ("2026-11-30", 1))

        response = Mock()
        response.json.return_value = {
            "heyue": "Au99.99", "times": ["23:59", "00:00", "00:06", "00:07", "09:00"],
            "data": ["770", "771", "772", "999", "999"], "delaystr": "2026年11月30日 00:06:57",
        }
        with connect(self.home) as db:
            monitor.change_strategy(db, "SGE:AU99.99", {"body": "Check whether price rose above 771."},
                                    "en", midnight, confirm=True)
        with patch("requests.get", return_value=response), connect(self.home) as db:
            result = monitor.collect_task(db, self.home, settings(db), monitor.config(db), night["id"], midnight)
        packet = result["observations"][0]["evaluation"]
        self.assertTrue(packet["price_only"])
        self.assertEqual(packet["latest"]["close"], "772")
        self.assertEqual(packet["latest"]["date"], "2026-11-30")
        self.assertEqual(packet["latest"]["observed_at"], utc("2026-11-27T16:06:57").isoformat())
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

    def test_sina_ohlcv_fallback_uses_exchange_sessions_and_completed_bars(self):
        cases = [
            ("SH:600519", "SH", "2026-12-01", "2026-12-01T05:07", "day",
             ("2026-11-30 13:05:00", "2026-12-01 12:10:00", "2026-12-01 13:05:00", "2026-12-01 13:10:00"),
             "2026-12-01T05:05", bars.SINA_CN_KLINE, bars.SINA_CN_BARS,
             {"symbol": "sh600519", "scale": 5, "ma": "no", "datalen": 240}, "CNY",
             {"open": "20", "high": "22", "low": "19", "close": "21", "volume": "50", "amount": "1040"}),
            ("AAPL", "US", "2026-11-27", "2026-11-27T19:00", "d",
             ("2026-11-25 13:00:00", "2026-11-27 09:30:00", "2026-11-27 13:00:00", "2026-11-27 13:05:00"),
             "2026-11-27T18:00", bars.SINA_US_KLINE, bars.SINA_US_BARS,
             {"symbol": "aapl", "type": 5, "___qn": 3}, "USD",
             {"o": "20", "h": "22", "l": "19", "c": "21", "v": "50", "a": "1040"}),
        ]
        for instrument, venue, day, cutoff, time_key, clocks, latest, url, source, params, currency, seed in cases:
            with self.subTest(venue=venue):
                segments = sessions.session(venue, date.fromisoformat(day), {})["segments"]
                response = Mock()
                response.json.return_value = [{time_key: clock, **seed} for clock in clocks]
                primary = "yahoo_bars" if venue == "US" else "ak_bars"
                with (patch.object(bars, primary, autospec=True, side_effect=TimeoutError("unavailable")),
                      patch("requests.get", return_value=response) as request):
                    rows, quality, failures = bars.collect_bars(instrument, venue, day, segments, utc(cutoff))
                self.assertEqual((request.call_args.args, request.call_args.kwargs["params"]), ((url,), params))
                self.assertEqual(quality["available"], 1)
                self.assertEqual(failures, [{"source": primary, "status": "source_error", "error": "unavailable"}])
                row, = rows
                self.assertEqual((row["end_at"], row["source"], row["currency"], row["data_kind"]),
                                 (utc(latest).isoformat(), source, currency, "ohlcv"))
                self.assertEqual((row["close"], row["volume"], row["volume_unit"], row["turnover"]),
                                 ("21", "50", "share", "1040"))

    def test_sina_hk_falls_back_for_gaps_and_uses_completed_regular_minutes(self):
        instrument, day = "1810.HK", "2026-12-01"
        segments = sessions.session("HK", date.fromisoformat(day), {})["segments"]
        zone = ZoneInfo("Asia/Hong_Kong")
        clocks = [(left + timedelta(minutes=minute)).astimezone(zone).strftime("%H:%M:%S")
                  for left, right in segments for minute in range((right - left) // timedelta(minutes=1) + 1)]
        points = [{"m": clock, "price": "26.2", "volume": "0" if clock == "13:00:00" else "17"}
                  for clock in clocks]
        points[0]["date"] = day
        for point in points:
            if point["m"] in {"12:00:00", "16:00:00"}:
                point["price"] = "999"
        response = Mock()
        response.json.return_value = {"result": {"status": {"code": 0}, "data": [
            [{"date": "2026-11-30", "m": "09:30:00", "price": "999"}], points,
        ]}}

        start = segments[0][0]
        seed = {"open": "26", "high": "26.5", "low": "25.8", "close": "26.2", "volume": "50"}
        native = bars.bar(instrument, "HK", day, start, 5, "HKD", "AKShare", seed)
        with (patch.object(bars, "ak_bars", autospec=True, return_value=[native]) as ak,
              patch("requests.get", return_value=response) as request):
            rows, _, _ = bars.collect_bars(instrument, "HK", day, segments, start + timedelta(minutes=5))
            self.assertEqual(rows, [native])
            request.assert_not_called()

            cutoff = utc("2026-12-01T05:02")
            rows, quality, failures = bars.collect_bars(instrument, "HK", day, segments, cutoff)
            request.assert_called_once_with(bars.SINA_HK_MINLINE, params={"symbol": "01810"}, timeout=(4, 10))
            self.assertEqual(failures, [])
            self.assertEqual((quality["available"], quality["missing"]), (152, []))
            self.assertEqual(rows[0]["start_at"], start.isoformat())
            self.assertEqual(rows[-1]["end_at"], cutoff.isoformat())
            self.assertEqual(rows[-2]["volume"], "0")
            self.assertEqual({row["close"] for row in rows}, {"26.2"})

            ak.reset_mock()
            request.reset_mock()
            rows, quality, failures = bars.collect_bars(instrument, "HK", day, segments, segments[-1][1], backfill=True)
            self.assertEqual([call.args[-1] for call in ak.call_args_list], [5, 15, 30])
            request.assert_called_once()
            self.assertEqual(failures, [])
            self.assertEqual((quality["available"], quality["missing"]), (330, []))
            self.assertEqual(rows[-1]["end_at"], segments[-1][1].isoformat())
            self.assertEqual({row["close"] for row in rows}, {"26.2"})

        half_day = "2026-12-24"
        half_segments = sessions.session("HK", date.fromisoformat(half_day), {})["segments"]
        points[0]["date"] = half_day
        with patch("requests.get", return_value=response):
            rows = list(bars.sina_hk_points(instrument, half_day, half_segments, utc("2026-12-24T05:30")))
        self.assertEqual(len(rows), 150)
        self.assertEqual(rows[-1]["end_at"], half_segments[-1][1].isoformat())

    def test_sina_hk_archives_points_and_supplies_price_only_strategy_evidence(self):
        instrument, day = "1810.HK", "2026-12-01"
        at = utc("2026-12-01T01:32")
        self.select([instrument])
        task, = self.jobs(at, mode="trading", venue="HK")["tasks"]
        response = Mock()
        response.json.return_value = {"result": {"status": {"code": 0}, "data": [[
            {"date": day, "m": "09:30:00", "price": "25.9", "volume": "100"},
            {"m": "09:31:00", "price": "26.1", "volume": "37"},
            {"m": "09:32:00", "price": "999", "volume": "123"},
        ]]}}
        with connect(self.home) as db:
            monitor.change_strategy(db, instrument, {"body": "Review a price cross above 26."}, "en", at, confirm=True)
        with (patch.object(bars, "ak_bars", autospec=True, side_effect=TimeoutError("unavailable")),
              patch("requests.get", return_value=response), connect(self.home) as db):
            result = monitor.collect_task(db, self.home, settings(db), monitor.config(db), task["id"], at)
        observed, = result["observations"]
        self.assertEqual(observed["failures"][0]["status"], "source_error")
        packet = observed["evaluation"]
        self.assertTrue(packet["price_only"])
        self.assertEqual([row["close"] for row in packet["intraday_history"]], ["25.9"])
        saved = bars.history(self.home, "csv", instrument, day)
        self.assertEqual(len(saved), 2)
        latest = saved[-1]
        self.assertEqual((latest["source"], latest["data_kind"], latest["end_at"]), (
            bars.SINA_HK_POINTS, "price_point", at.isoformat(),
        ))
        self.assertEqual((latest["close"], latest["volume"]), ("26.1", "37"))
        self.assertEqual(latest["source_url"], f"{bars.SINA_HK_MINLINE}?symbol=01810")
        self.assertTrue(all(latest[key] == "" for key in ("open", "high", "low", "volume_unit", "turnover", "trade_count")))
        with connect(self.home) as db:
            decision = monitor.decide(db, packet["id"], {
                "status": "met", "reason": "Price crossed 26", "required_fields": ["close"],
                "evidence": [row["end_at"] for row in saved],
            }, monitor.config(db), [], at)
        self.assertIn("alert_id", decision)

    def test_sge_snapshot_uses_session_timestamps_without_moving_cutoff(self):
        day = "2026-12-01"
        segments = sessions.session("SGE", date.fromisoformat(day), {})["segments"]
        for label, at, clock, observed in (
            ("2026年12月01日 20:30:59", "2026-11-30T12:32", "20:30", "2026-11-30T12:30:59"),
            ("2026年12月01日 00:06:57", "2026-11-30T16:07", "00:06", "2026-11-30T16:06:57"),
            ("2026年12月01日 09:05:01", "2026-12-01T01:06", "09:05", "2026-12-01T01:05:01"),
            ("2026年11月30日 20:30:59", "2026-11-30T12:32", "20:30", "2026-11-30T12:30:59"),
        ):
            with self.subTest(label=label):
                payload = {"heyue": "Au99.99", "delaystr": label, "times": [clock], "data": ["770"]}
                row, = bars.sge_snapshot_points(payload, "SGE:AU99.99", day, segments, segments, utc(at),
                                                snapshot_as_of=utc(at))
                self.assertEqual(row["date"], day)
                self.assertEqual(row["observed_at"], utc(observed).isoformat())
                self.assertEqual(row["end_at"], utc(observed).replace(second=0).isoformat())

        response = Mock()
        response.json.return_value = {"heyue": "Au99.99", "delaystr": "2026年12月01日 20:30:59",
                                      "times": ["20:30"], "data": ["770"]}
        with patch("requests.get", return_value=response):
            cutoff = utc("2026-11-30T12:30:30")
            rows, _, failures = bars.collect_sge_bars("SGE:AU99.99", day, segments, segments, cutoff,
                                                     snapshot_as_of=cutoff)
        self.assertEqual(rows, [])
        self.assertIn("later than the requested cutoff", failures[0]["error"])

        reopening_day = date(2026, 10, 8)
        reopening = sessions.session("SGE", reopening_day, {})["segments"]
        response.json.return_value["delaystr"] = "2026年10月08日 20:30:59"
        with patch("requests.get", return_value=response):
            rows, _, failures = bars.collect_sge_bars("SGE:AU99.99", reopening_day.isoformat(),
                                                     reopening, reopening, reopening[-1][1])
        self.assertEqual(rows, [])
        self.assertIn("does not map to a unique requested session time", failures[0]["error"])
        ambiguous = [tuple(boundary - timedelta(days=1) for boundary in segments[0]), *segments]
        response.json.return_value["delaystr"] = "2026年12月01日 20:30:59"
        with patch("requests.get", return_value=response):
            rows, _, failures = bars.collect_sge_bars("SGE:AU99.99", day, ambiguous, ambiguous,
                                                     utc("2026-11-30T12:32"))
        self.assertEqual(rows, [])
        self.assertIn("does not map to a unique requested session time", failures[0]["error"])

        clocks = [(left + timedelta(minutes=minute)).astimezone(bars.SGE_ZONE).strftime("%H:%M")
                  for left, right in segments for minute in range((right - left) // timedelta(minutes=1) + 1)]
        payload = {"heyue": "Au99.99", "delaystr": "2026年12月01日 15:45:00",
                   "times": clocks, "data": ["780"] * len(clocks)}
        for scope, cutoff, expected in (
            (segments[1:], utc("2026-12-01T07:30"), 390),
            (segments, utc("2026-12-01T07:30"), 780),
            (segments[1:], utc("2026-12-01T07:00"), 360),
            (segments, utc("2026-12-01T07:00"), 750),
            (segments[:1], utc("2026-11-30T18:30"), 390),
        ):
            with self.subTest(segments=len(scope), cutoff=cutoff):
                archived = list(bars.sge_snapshot_points(payload, "SGE:AU99.99", day, segments, scope, cutoff))
                self.assertEqual(len(archived), expected)
                self.assertEqual(max(row["end_at"] for row in archived), cutoff.isoformat())
                self.assertEqual({row["observed_at"] for row in archived}, {utc("2026-12-01T07:45").isoformat()})
        with self.assertRaisesRegex(ValueError, "later than the requested cutoff"):
            list(bars.sge_snapshot_points(payload, "SGE:AU99.99", day, segments, segments,
                                          utc("2026-12-01T07:00"), snapshot_as_of=utc("2026-12-01T07:00")))
        with self.assertRaisesRegex(ValueError, "minute clock maps to multiple session times"):
            list(bars.sge_snapshot_points(payload, "SGE:AU99.99", day, ambiguous, segments, segments[-1][1]))

    def test_sge_close_backfills_both_segments_from_a_cumulative_snapshot(self):
        instrument, day = "SGE:AU99.99", "2026-12-01"
        self.select([instrument])
        segments = sessions.session("SGE", date.fromisoformat(day), {})["segments"]
        zone = ZoneInfo("Asia/Shanghai")
        clocks = [(left + timedelta(minutes=minute)).astimezone(zone).strftime("%H:%M")
                  for left, right in segments for minute in range((right - left) // timedelta(minutes=1) + 1)]
        self.assertEqual(len(clocks), 782)
        response = Mock()
        payload = {"heyue": "Au99.99", "delaystr": "2026年12月01日 02:03:00",
                   "times": clocks, "data": ["770"] * 781 + ["780.0"]}
        response.json.return_value = payload

        night_at = utc("2026-11-30T18:03")
        night, = self.jobs(night_at, mode="trading", venue="SGE")["tasks"]
        with patch("requests.get", return_value=response), connect(self.home) as db:
            monitor.collect_task(db, self.home, settings(db), monitor.config(db), night["id"], night_at)
        self.assertEqual(len(bars.history(self.home, "csv", instrument, day)), 363)

        # A cached night snapshot with the same trading label must not count as a completed day.
        payload["delaystr"] = "2026年12月01日 20:30:59"
        with patch("requests.get", return_value=response):
            stale, _, failures = bars.collect_sge_bars(instrument, day, segments, segments, segments[-1][1])
        self.assertEqual(len(stale), 30)
        self.assertEqual(failures, [])

        payload["delaystr"] = "2026年12月01日 15:45:00"
        close_at = utc("2026-12-01T08:13")
        close, = self.jobs(close_at, mode="trading", venue="SGE")["tasks"]
        self.assertEqual(close["kind"], "close")
        daily = bars.market_row({"instrument": instrument, "market": "SGE", "date": day,
                                 "currency": "CNY", "unit": "gram", "basis": "raw", "source": "test", "close": "780"})
        with (patch("requests.get", return_value=response),
              patch.object(monitor.market_batch, "collect", side_effect=[
                  {"daily": {"observations": [daily], "errors": []}}, {},
              ]), connect(self.home) as db):
            result = monitor.collect_task(db, self.home, settings(db), monitor.config(db), close["id"], close_at)
            self.assertFalse(result["archive_incomplete"])
            self.assertEqual(monitor.finish_task(db, close["id"], {"summary": "Close", "coverage": []},
                                                 close_at)["status"], "finished")
        observed, = result["observations"]
        self.assertEqual(observed["failures"], [])
        self.assertEqual(observed["coverage"]["missing"], [])
        self.assertEqual(observed["coverage"]["available"], 780)
        archived = bars.history(self.home, "csv", instrument, day)
        self.assertEqual(len(archived), 780)
        self.assertEqual(archived[-1]["end_at"], utc("2026-12-01T07:30").isoformat())
        self.assertEqual(archived[-1]["observed_at"], utc("2026-12-01T07:45").isoformat())
        self.assertEqual(archived[-1]["close"], "780")
        live_at = utc("2026-12-01T07:00")
        live, = self.jobs(live_at, mode="trading", venue="SGE")["tasks"]
        with patch("requests.get", return_value=response), connect(self.home) as db:
            replay = monitor.collect_task(db, self.home, settings(db), monitor.config(db), live["id"], live_at)
        observed, = replay["observations"]
        self.assertEqual(observed["coverage"]["available"], 0)
        self.assertIn("later than the requested cutoff", observed["failures"][0]["error"])

    def test_custom_gold_venue_uses_selected_imported_feed(self):
        def jobs(at):
            return self.jobs(at, mode="trading", venue="METALS", session_date="2026-11-30")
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
        task = next(item for item in jobs(at)["tasks"] if item["kind"] == "intraday")
        with patch.object(bars, "collect_bars") as network, connect(self.home) as db:
            result = monitor.collect_task(db, self.home, settings(db), monitor.config(db), task["id"], at)
        network.assert_not_called()
        row = result["observations"][0]["latest"]
        self.assertEqual((row["market"], row["unit"], row["source"]), ("METALS", "troy_ounce", "Licensed Feed"))

    def test_research_exposes_calendar_checks_even_when_feeds_fail(self):
        with connect(self.home) as db:
            db.executescript(monitor.SCHEMA)
            monitor.configure(db, {"research_timezone": "UTC"}, True)

        def jobs(at):
            return self.jobs(at, mode="research")
        self.select(["SH:600000", "AAPL", "BTC-USDT"])
        at = utc("2026-12-31T08:30")
        task = next(item for item in jobs(at)["tasks"] if item["kind"] == "research")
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
        def jobs(at):
            return self.jobs(at, mode="trading", venue="US", session_date="2026-11-27")
        self.select(["AAPL"])
        at = utc("2026-11-27T15:02")
        task = next(item for item in jobs(at)["tasks"] if item["kind"] == "intraday")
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
        self.assertEqual(jobs(at)["pending_evaluations"], [])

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
        def jobs(at):
            return self.jobs(at, mode="trading", venue="US", session_date="2026-11-27")
        self.select(["AAPL"])
        with connect(self.home) as db:
            configured = monitor.configure(db, {"close_bar_minutes": 90}, True)
            self.assertNotIn("warnings", monitor.with_config_warnings({**configured, "close_bar_minutes": 60}, "zh-hans"))
            self.assertEqual(monitor.with_config_warnings(configured, "zh-hans")["warnings"][0]["code"],
                             "close_bar_interval_over_one_hour")
        at = utc("2026-11-27T18:11")
        task = next(item for item in jobs(at)["tasks"] if item["kind"] == "close")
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
        self.assertNotIn(task["id"], {item["id"] for item in jobs(at + timedelta(hours=1))["tasks"]})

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
        with connect(self.home) as db:
            db.executescript(monitor.SCHEMA)
            monitor.configure(db, {"research_timezone": "UTC"}, True)

        def jobs(at):
            return self.jobs(at, mode="research")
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
        self.assertEqual(jobs(at)["pending_alerts"][0]["reason"], "upcoming")
        later = at + timedelta(minutes=1)
        with connect(self.home, public=True) as db:
            events.ingest(db, {**event, "status": "rescheduled", "starts_at": "2026-11-27T12:00:00-05:00"}, later)
            events.ingest(db, {**event, "id": "aapl:halt", "kind": "trading_halt", "importance": "normal",
                              "starts_at": "2026-11-27T09:45:00-05:00"}, later)
            self.assertEqual(len(events.records(db, "aapl:example", revisions=True)), 2)
        changed = jobs(later)
        alert, = [item for item in changed["pending_alerts"] if item["kind"] == "event"]
        self.assertEqual(alert["reason"], "event_changed")
        self.assertEqual(alert["event"]["starts_at"], utc("2026-11-27T17:00").isoformat())
        task = next(item for item in self.jobs(later, mode="trading", venue="US", session_date="2026-11-27")["tasks"] if item["kind"] == "intraday")
        with connect(self.home) as db:
            result = monitor.collect_task(db, self.home, settings(db), monitor.config(db), task["id"], later)
        self.assertEqual(result["observations"][0]["status"], "halted")


if __name__ == "__main__":
    unittest.main()
