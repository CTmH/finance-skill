"""Due monitor tasks, scheduling inputs, strategy evaluations and delivery state."""

import hashlib
import json
import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from filelock import FileLock

import finance_events as events
import finance_intraday as intraday
import finance_market as market
import finance_portfolio as portfolio
import finance_sessions as sessions
import market_batch
from finance_quote import parse_fx_pair
from finance_reports import source_url
from finance_store import connect, decimal, language, object_keys

SCHEMA = """
CREATE TABLE IF NOT EXISTS monitor_config (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS monitor_session_overrides (
    market TEXT NOT NULL, day TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY (market, day)
);
CREATE TABLE IF NOT EXISTS monitor_tasks (
    id TEXT PRIMARY KEY, data TEXT NOT NULL, result TEXT, attempted_at TEXT, finished_at TEXT
);
CREATE INDEX IF NOT EXISTS monitor_task_attempts ON monitor_tasks
    (json_extract(data,'$.kind'), json_extract(data,'$.market'), attempted_at DESC)
    WHERE attempted_at IS NOT NULL;
CREATE TABLE IF NOT EXISTS monitor_research_clock (
    id INTEGER PRIMARY KEY CHECK(id=1), started_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS instrument_strategies (
    instrument TEXT NOT NULL, revision INTEGER NOT NULL, body TEXT NOT NULL, language TEXT NOT NULL,
    enabled INTEGER NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY (instrument, revision)
);
CREATE TABLE IF NOT EXISTS monitor_evaluations (
    id TEXT PRIMARY KEY, instrument TEXT NOT NULL, revision INTEGER NOT NULL, bar_end TEXT NOT NULL,
    expires_at TEXT NOT NULL, data TEXT NOT NULL, result TEXT,
    UNIQUE (instrument, revision, bar_end)
);
CREATE INDEX IF NOT EXISTS monitor_evaluations_session ON monitor_evaluations(instrument, bar_end);
CREATE TABLE IF NOT EXISTS monitor_alerts (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, data TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT,
    acknowledged_at TEXT
);
"""
DEFAULTS = {"interval_minutes": 15, "close_bar_minutes": 5, "research_hours": 6, "event_days": 30, "event_hours": 24,
            "max_age_minutes": 10, "daily_lookback": 20, "instruments": [], "topics": [],
            "crypto_alert_window": None, "venues": {}, "data_sources": {}, "research_timezone": None,
            "research_cron_times": ["03:00", "09:00", "15:00", "21:00"], "trading_day_reminder_time": "22:00"}
FX_CUTOVER = time(17)
SEGMENT_CLOSE_DELAY_MINUTES = 1
ARCHIVE_RETRY_MINUTES = 30
RESEARCH_MAX_HOURS = 24


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def key(*values):
    return hashlib.sha256(dump(values).encode()).hexdigest()[:32]


def config(db):
    row = db.execute("SELECT data FROM monitor_config WHERE id=1").fetchone()
    return {**DEFAULTS, **(json.loads(row["data"]) if row else {})}


def with_config_warnings(data, preferred_language):
    if data["close_bar_minutes"] <= 60:
        return data
    message = (
        "收盘后已另行归档日线。分钟 OHLCV 超过 1 小时会丢失较多盘内细节，建议设为 60 分钟或更短。"
        if preferred_language.split("-")[0] == "zh" else
        "Daily bars are archived separately. Close bars longer than one hour lose intraday detail. "
        "Consider an interval of 60 minutes or less."
    )
    return {**data, "warnings": [{"code": "close_bar_interval_over_one_hour", "message": message}]}


def configure(db, raw, confirm):
    object_keys(raw, set(), set(DEFAULTS))
    data = {**config(db), **raw}
    limits = {"interval_minutes": (5, 120), "research_hours": (1, 48), "event_days": (1, 365),
              "event_hours": (1, 168), "max_age_minutes": (1, 60), "daily_lookback": (1, 250)}
    for name, (low, high) in limits.items():
        if type(data[name]) is not int or not low <= data[name] <= high:
            raise ValueError(f"{name} must be an integer from {low} to {high}")
    intraday.validate_interval(data["close_bar_minutes"])
    if not isinstance(data["instruments"], list):
        raise ValueError("instruments must be an array")
    data["instruments"] = sorted({sessions.instrument_code(item) for item in data["instruments"]})
    data["topics"] = events.labels(data["topics"])
    if data["research_timezone"] is not None:
        try:
            ZoneInfo(data["research_timezone"])
        except (TypeError, ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError("research_timezone must be an IANA timezone") from error
    times = data["research_cron_times"]
    cutoff = sessions.clock(data["trading_day_reminder_time"])
    if not isinstance(times, list) or not times:
        raise ValueError("research_cron_times must be a nonempty array")
    clocks = {sessions.clock(value) for value in times}
    if min(clocks) >= cutoff:
        raise ValueError("research_cron_times needs at least one time before trading_day_reminder_time")
    data["research_cron_times"] = [clock.strftime("%H:%M") for clock in sorted(clocks)]
    if not isinstance(data["venues"], dict) or not isinstance(data["data_sources"], dict):
        raise ValueError("venues and data_sources must be objects")
    for code, venue in data["venues"].items():
        if not re.fullmatch(r"[A-Z][A-Z0-9]{1,11}", code) or code in {*sessions.ZONES, "FX"}:
            raise ValueError("use a new uppercase exchange code")
        object_keys(venue, {"timezone", "calendar_source", "unit"}, set())
        ZoneInfo(venue["timezone"])
        source_url(venue["calendar_source"])
        if venue["unit"] not in ("gram", "troy_ounce", "unit", "share"):
            raise ValueError("unsupported venue price unit")
    data["data_sources"] = {sessions.instrument_code(code): source.strip()
                            for code, source in data["data_sources"].items()}
    if not all(data["data_sources"].values()):
        raise ValueError("an external data source needs a nonempty source label")
    window = data["crypto_alert_window"]
    if window is not None:
        object_keys(window, {"timezone", "start", "end"}, set())
        ZoneInfo(window["timezone"])
        sessions.clock(window["start"])
        sessions.clock(window["end"])
        if window["start"] == window["end"]:
            raise ValueError("use a null crypto_alert_window for all hours")
    if confirm:
        db.execute("INSERT OR REPLACE INTO monitor_config VALUES (1, ?)", (dump(data),))
    return {"preview": not confirm, **data}


def active_instruments(db, settings):
    return settings["instruments"] or sorted({row["instrument"] for row in portfolio.tracked(db)})


def strategy(db, instrument, *, history=False):
    rows = db.execute("SELECT * FROM instrument_strategies WHERE instrument=? ORDER BY revision DESC",
                      (sessions.instrument_code(instrument),))
    if history:
        return [dict(row) for row in rows]
    return dict(row) if (row := rows.fetchone()) else None


def change_strategy(db, instrument, raw, preferred_language, at, *, disable=False, confirm=False):
    instrument = sessions.instrument_code(instrument)
    if confirm:
        db.execute("BEGIN IMMEDIATE")
    previous = strategy(db, instrument)
    if disable:
        if previous is None:
            raise ValueError("no strategy for this instrument")
        body, lang = previous["body"], previous["language"]
    else:
        object_keys(raw, {"body"}, {"language"})
        body = raw["body"].strip()
        if not 1 <= len(body) <= 12000:
            raise ValueError("strategy body must contain 1 to 12000 characters")
        lang = language(raw.get("language", preferred_language))
    enabled = not disable
    if previous and (previous["body"], previous["language"], bool(previous["enabled"])) == (body, lang, enabled):
        return {**previous, "preview": not confirm, "reused": True}
    record = {"instrument": instrument, "revision": previous["revision"] + 1 if previous else 1,
              "body": body, "language": lang, "enabled": enabled, "updated_at": at.isoformat()}
    if confirm:
        db.execute("INSERT INTO instrument_strategies VALUES (:instrument,:revision,:body,:language,:enabled,:updated_at)",
                   record)
        db.execute("UPDATE monitor_alerts SET expires_at=? WHERE kind='trade_review' AND acknowledged_at IS NULL "
                   "AND json_extract(data,'$.instrument')=?", (at.isoformat(), instrument))
    return {**record, "preview": not confirm}


def queue(db, alert_id, kind, data, at, expires=None):
    db.execute("INSERT OR IGNORE INTO monitor_alerts VALUES (?, ?, ?, ?, ?, NULL)",
               (alert_id, kind, dump(data), at.isoformat(), expires.isoformat() if expires else None))
    return alert_id


def pending(db, at, records=(), instruments=None):
    result = []
    for row in db.execute("""SELECT * FROM monitor_alerts WHERE acknowledged_at IS NULL
                            AND (expires_at IS NULL OR expires_at>?) ORDER BY created_at,id""", (at.isoformat(),)):
        data = json.loads(row["data"])
        if row["kind"] == "trade_review":
            instrument = data["instrument"]
            if (instruments is not None and instrument not in instruments) or events.halts(records, instrument, at, at):
                continue
        result.append({"id": row["id"], "kind": row["kind"], "created_at": row["created_at"], **data})
    return result


def pending_evaluations(db, instruments, at):
    rows = db.execute("""SELECT * FROM monitor_evaluations WHERE result IS NULL AND expires_at>?
                         ORDER BY bar_end DESC""", (at.isoformat(),))
    newest = {}
    for row in rows:
        if row["instrument"] in instruments and row["instrument"] not in newest:
            current = strategy(db, row["instrument"])
            if current and current["enabled"] and current["revision"] == row["revision"]:
                newest[row["instrument"]] = json.loads(row["data"])
    return list(newest.values())


def public_events(home):
    with connect(home, public=True) as public:
        public.executescript(events.SCHEMA)
        return events.records(public)


def event_alerts(db, records, instruments, settings, at):
    if not instruments and not settings["topics"]:
        return
    hours = timedelta(hours=settings["event_hours"])
    for event in records:
        if event["importance"] != "high" or not event["verified_at"] or not events.relevant(event, instruments, settings["topics"]):
            continue
        start, end = events.bounds(event)
        changed_at = event["material_changed_at"] or event["recorded_at"]
        fresh = at - intraday.moment(changed_at) <= hours
        active = event["status"] in ("tentative", "confirmed", "rescheduled")
        if fresh and (event["material_changed_at"] or event["status"] == "released" and (end is None or at - end <= hours)):
            change = (event["status"], event["starts_at"], event["ends_at"], event["timezone"], event["precision"])
            alert_id = key("event_change", event["id"], changed_at, change)
            db.execute("""UPDATE monitor_alerts SET expires_at=? WHERE kind='event' AND acknowledged_at IS NULL
                          AND json_extract(data,'$.event.id')=? AND created_at<? AND id!=?""",
                       (at.isoformat(), event["id"], changed_at, alert_id))
            queue(db, alert_id, "event", {"reason": "event_changed", "event": event}, at,
                  intraday.moment(changed_at) + hours)
        elif start is not None and end >= at and start <= at + hours and active:
            # A revised source note alone does not generate a new timing reminder.
            timing = (event["starts_at"], event["ends_at"], event["timezone"])
            queue(db, key("event_upcoming", event["id"], timing), "event", {"reason": "upcoming", "event": event},
                  at, end if end > at else at + hours)


def task_data(kind, market_code, day, instruments, session, slot, expires=None):
    identifier = key(kind, market_code, day, slot.isoformat(), instruments)
    return {"id": identifier, "kind": kind, "market": market_code, "session_date": day, "instruments": instruments,
            "due_at": slot.isoformat(), "expires_at": expires.isoformat() if expires else None,
            "calendar_source": session["source"] if session else None,
            "segments": [[left.isoformat(), right.isoformat()] for left, right in session["segments"]] if session else []}


def latest_attempt(db, kind, at, *, place=None, since=None):
    row = db.execute("""SELECT attempted_at FROM monitor_tasks
                        WHERE json_extract(data,'$.kind')=? AND json_extract(data,'$.market') IS ?
                          AND attempted_at IS NOT NULL AND attempted_at<=?
                          AND (? IS NULL OR attempted_at>=?)
                        ORDER BY attempted_at DESC LIMIT 1""",
                     (kind, place, at.isoformat(), since, since)).fetchone()
    return intraday.moment(row["attempted_at"]) if row else None


def clock_occurrences(day, clock, zone):
    local = datetime.combine(day, clock)
    instants = {local.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc) for fold in (0, 1)}
    return sorted(at for at in instants if at.astimezone(zone).replace(tzinfo=None) == local)


def recurring_research(settings, at, deadline, attempted, pace):
    zone = ZoneInfo(settings["research_timezone"])
    day = at.astimezone(zone).date()
    slots = sorted(
        slot for offset in (-2, -1, 0, 1, 2)
        for clock in settings["research_cron_times"]
        for slot in clock_occurrences(day + timedelta(days=offset), sessions.clock(clock), zone)
    )
    if attempted is None:
        return "routine"
    current = max(slot for slot in slots if slot <= at)
    started = intraday.moment(attempted)
    if current <= started:
        return None
    nominal = max((slot for slot in slots if slot <= started), default=started)
    if current >= nominal + pace:
        return "routine"
    return None if any(at < slot <= deadline for slot in slots) else "deadline"


def queue_opening_reminder(db, settings, grouped, overrides, at):
    zone = ZoneInfo(settings["research_timezone"])
    day = at.astimezone(zone).date()
    cutoff = sessions.clock(settings["trading_day_reminder_time"])
    slots = [slot for value in settings["research_cron_times"] if sessions.clock(value) < cutoff
             for slot in clock_occurrences(day, sessions.clock(value), zone)]
    if (slots and at < max(slots)) or (not slots and at.astimezone(zone).time() < cutoff):
        return
    tomorrow = day + timedelta(days=1)
    left = datetime.combine(tomorrow, time.min, zone)
    right = datetime.combine(tomorrow + timedelta(days=1), time.min, zone)
    venues = settings["venues"]
    markets = []
    for place, selected in sorted(grouped.items()):
        entry = {"market": place, "instruments": selected, "status": "closed", "openings": []}
        markets.append(entry)
        if place == "CRYPTO":
            entry["status"] = "continuous"
            continue
        exchange_zone = sessions.zone_for(place, venues)
        exchange_day = left.astimezone(exchange_zone).date()
        last_day = (right.astimezone(timezone.utc) - timedelta(microseconds=1)).astimezone(exchange_zone).date()
        lookahead = 7 if place == "SGE" or place in venues else 0
        while exchange_day <= last_day + timedelta(days=lookahead):
            session = sessions.session(place, exchange_day, overrides, venues)
            if session:
                for opened, _ in session["segments"]:
                    if left <= opened < right:
                        entry["openings"].append({"opens_at": opened.astimezone(zone).isoformat(),
                                                  "session_date": exchange_day.isoformat(), "source": session["source"]})
                if exchange_day <= last_day and session["close"] and not session["segments"]:
                    entry["status"] = "needs_verification"
            elif exchange_day <= last_day:
                entry["status"] = "needs_verification"
            exchange_day += timedelta(days=1)
        if entry["openings"]:
            entry["status"] = "opens"
            entry["openings"].sort(key=lambda item: intraday.moment(item["opens_at"]))
        if entry["status"] == "needs_verification":
            entry["official_sources"] = sessions.OFFICIAL_CALENDAR_SOURCES.get(place) or [venues[place]["calendar_source"]]
    queue(db, key("market_open_reminder", day.isoformat()), "market_open_reminder",
          {"date": tomorrow.isoformat(), "timezone": zone.key, "markets": markets}, at, left.astimezone(timezone.utc))


def research_schedule(db, settings, instruments, at):
    enabled = bool(instruments or settings["topics"])
    context = {"enabled": enabled, "last_attempted_at": None,
               "last_finished_at": None, "max_interval_hours": RESEARCH_MAX_HOURS,
               "deadline_at": None, "due_reason": None}
    if not enabled:
        return context, None

    latest = db.execute("""SELECT * FROM monitor_tasks
                           WHERE json_extract(data,'$.kind')='research'
                             AND json_extract(data,'$.market') IS NULL AND attempted_at<=?
                           ORDER BY attempted_at DESC LIMIT 1""", (at.isoformat(),)).fetchone()
    completed = db.execute("""SELECT max(finished_at) FROM monitor_tasks
                              WHERE json_extract(data,'$.kind')='research' AND json_extract(data,'$.market') IS NULL
                                AND attempted_at IS NOT NULL AND finished_at<=?""",
                           (at.isoformat(),)).fetchone()[0]
    attempted = latest["attempted_at"] if latest else None
    anchor_value = completed
    if anchor_value is None:
        db.execute("INSERT OR IGNORE INTO monitor_research_clock VALUES (1, ?)", (attempted or at.isoformat(),))
        anchor_value = db.execute("SELECT started_at FROM monitor_research_clock").fetchone()[0]
    anchor = intraday.moment(anchor_value)
    deadline = (anchor + timedelta(hours=RESEARCH_MAX_HOURS)).replace(second=0, microsecond=0)
    pace = timedelta(hours=min(settings["research_hours"], RESEARCH_MAX_HOURS))
    context.update(last_attempted_at=attempted, last_finished_at=completed, deadline_at=deadline.isoformat())

    reason = ("deadline" if at >= deadline else
              recurring_research(settings, at, deadline, attempted, pace))
    context["due_reason"] = reason
    if not reason:
        return context, None
    if latest and not latest["finished_at"]:
        unfinished = json.loads(latest["data"])
        if unfinished["instruments"] == instruments and (
            not unfinished["expires_at"] or at < intraday.moment(unfinished["expires_at"])
        ):
            return context, unfinished
    task = task_data("research", None, at.date().isoformat(), instruments, None, at)
    task.update(id=key("research", attempted, settings["research_hours"], instruments, settings["topics"]),
                research_anchor=attempted)
    return context, task


def tick(db, home, settings, at, *, mode, venue=None, session_date=None):
    at = at.astimezone(timezone.utc)
    pinned = date.fromisoformat(session_date) if session_date else None
    venues = settings["venues"]
    if mode not in ("trading", "research"):
        raise ValueError("tick requires trading or research mode")
    if mode == "trading":
        venue = (venue or "").upper()
        if venue not in sessions.ZONES and venue not in venues:
            raise ValueError("trading mode requires a supported --market")
        if pinned is None and venue != "CRYPTO":
            raise ValueError("trading mode requires --session-date except for continuous CRYPTO")
    elif venue or pinned:
        raise ValueError("--market and --session-date are only for trading mode")
    if mode == "research" and not settings["research_timezone"]:
        raise ValueError("configure research_timezone before running research mode")
    instruments = active_instruments(db, settings)
    grouped, issues, fx_pairs = {}, [], []
    for instrument in instruments:
        if mode == "trading" and sessions.market_for(instrument, venues) != venue:
            continue
        if parse_fx_pair(instrument):
            fx_pairs.append(instrument)
            continue
        place = sessions.market_for(instrument, settings["venues"])
        if place:
            grouped.setdefault(place, []).append(instrument)
        else:
            issues.append({"instrument": instrument, "status": "unsupported_market"})
    if mode == "trading":
        instruments = grouped.get(venue, [])
        if not instruments:
            issues.append({"market": venue, "status": "no_selected_instruments"})
    overrides = calendar_overrides(db)
    due, active_segments = [], {}
    records = public_events(home)
    db.execute("BEGIN IMMEDIATE")
    if fx_pairs:
        slot = datetime.combine(at.date(), FX_CUTOVER, timezone.utc)
        if at < slot:
            slot -= timedelta(days=1)
        while slot.weekday() >= 5:
            slot -= timedelta(days=1)
        due.append(task_data("fx_daily", "FX", slot.date().isoformat(), fx_pairs, None, slot))
    step = timedelta(minutes=settings["interval_minutes"])
    for place, selected in sorted(grouped.items()):
        zone = sessions.zone_for(place, venues)
        day = at.astimezone(zone).date()
        today = sessions.session(place, pinned or day, overrides, venues)
        if today is None:
            issues.append({"market": place, "date": (pinned or day).isoformat(), "status": "calendar_missing"})
        elif pinned and not today["close"]:
            issues.append({"market": place, "date": session_date, "status": "non_trading_day"})
        if mode == "research":
            continue
        offsets = range(8) if place == "SGE" or place in venues else range(1)
        trading_days = [pinned] if pinned else [day + timedelta(days=offset) for offset in offsets]
        for trading_day in trading_days:
            active = today if trading_day == (pinned or day) else sessions.session(place, trading_day, overrides, venues)
            if not active or not active["segments"]:
                continue
            for index, (left, right) in enumerate(active["segments"]):
                if left <= at < right:
                    last = latest_attempt(db, "intraday", at, place=place,
                                          since=left.astimezone(timezone.utc).isoformat())
                    active_segments[place] = {"trading_day": trading_day.isoformat(), "start_at": left.isoformat(),
                                              "end_at": right.isoformat(),
                                              "last_attempted_at": last.isoformat() if last else None}
                    if at >= left + step:
                        slot = left + ((at - left) // step) * step
                        due.append(task_data("intraday", place, trading_day.isoformat(), selected, active, slot,
                                             min(right, slot + step)))
                following = active["segments"][index + 1][0] if index + 1 < len(active["segments"]) else None
                if day_break(left, following, trading_day, zone) and right <= at < following:
                    due.append(task_data("break", place, trading_day.isoformat(), selected, active, right, following))
                elif following and not day_break(left, following, trading_day, zone):
                    snapshot_at = right + timedelta(minutes=SEGMENT_CLOSE_DELAY_MINUTES)
                    if snapshot_at <= at < following:
                        due.append(task_data("segment_close", place, trading_day.isoformat(), selected,
                                             {**active, "segments": [(left, right)]}, snapshot_at, following))
        # Recover the latest completed trading day after missed schedule calls or holidays.
        close_days = [pinned] if pinned else [
            day - timedelta(days=offset) for offset in range(8)
        ]
        for recent in close_days:
            past = sessions.session(place, recent, overrides, venues)
            if past and (closing := past["close"]) and closing <= at:
                due.append(task_data("close", place, recent.isoformat(), selected, past, closing))
                break
    research = None
    if mode == "research":
        research, research_task = research_schedule(db, settings, instruments, at)
        if research_task:
            due.append(research_task)
        event_alerts(db, records, instruments, settings, at)
    if mode == "research" and grouped:
        queue_opening_reminder(db, settings, grouped, overrides, at)
    tasks, task_state = [], []
    for task in due:
        row = db.execute("SELECT * FROM monitor_tasks WHERE id=?", (task["id"],)).fetchone()
        if row is None and task["kind"] == "close":
            # Reuse saved work for the same session when its close task's due time changes.
            row = db.execute("""SELECT * FROM monitor_tasks
                                WHERE json_extract(data,'$.kind')='close' AND json_extract(data,'$.market')=?
                                  AND json_extract(data,'$.session_date')=?
                                  AND json_extract(data,'$.instruments')=json(?)
                                ORDER BY finished_at IS NULL, attempted_at DESC, id LIMIT 1""",
                             (task["market"], task["session_date"], dump(task["instruments"]))).fetchone()
        if not row:
            db.execute("INSERT INTO monitor_tasks(id,data) VALUES (?,?)", (task["id"], dump(task)))
        else:
            if task["kind"] == "close":
                task["id"] = row["id"]
                if (data := dump(task)) != row["data"]:
                    db.execute("UPDATE monitor_tasks SET data=? WHERE id=?", (data, row["id"]))
            else:
                task = json.loads(row["data"])
            if mode == "trading" and pinned and task["kind"] == "close" and row["result"]:
                result = json.loads(row["result"])
                if result.get("brief"):
                    queue(db, key("trading_stop", venue, session_date), "trading_stop",
                          {"market": venue, "session_date": session_date,
                           "archive_incomplete": result["archive_incomplete"]}, at)
        attempted = row["attempted_at"] if row else None
        finished = row["finished_at"] if row else None
        if task["kind"] in ("close", "fx_daily", "research"):
            task_state.append({**{field: task[field] for field in
                                 ("id", "kind", "market", "session_date", "due_at", "expires_at")},
                               "attempted_at": attempted, "finished_at": finished})
        if not finished and retry_ready(attempted, task, at):
            tasks.append(task)
    upcoming = []
    if instruments or settings["topics"]:
        upcoming = [event for event in task_events(records, {"instruments": instruments}, settings, at)
                    if event["importance"] == "high" and event["verified_at"]]
    enabled_strategies = [instrument for selected in grouped.values() for instrument in selected
                          if (current := strategy(db, instrument)) and current["enabled"]]
    context = {"as_of": at.isoformat(),
               "interval_minutes": settings["interval_minutes"], "research_hours": settings["research_hours"],
               "event_hours": settings["event_hours"],
               "segment_close_delay_minutes": SEGMENT_CLOSE_DELAY_MINUTES,
               "archive_retry_minutes": ARCHIVE_RETRY_MINUTES, "crypto_alert_window": settings["crypto_alert_window"],
               "research": research,
               "topics": settings["topics"], "enabled_strategies": enabled_strategies, "task_state": task_state,
               "markets": [{**market_schedule(place, selected, at, overrides, venues),
                            "active_segment": active_segments.get(place)}
                           for place, selected in sorted(grouped.items())],
               "fx": {"instruments": fx_pairs, "weekday_cutover_utc": FX_CUTOVER.isoformat()} if fx_pairs else None,
               "upcoming_events": upcoming}
    alerts = pending(db, at, records, instruments)
    evaluations = [] if mode == "research" else pending_evaluations(db, instruments, at)
    if mode == "trading":
        alerts = [alert for alert in alerts if (
            (alert["kind"] == "trade_review" and (not pinned or alert["latest"]["date"] == session_date)) or
            alert.get("market") == venue and
            alert["kind"] in ("brief", "trading_stop") and (not pinned or alert.get("session_date") == session_date)
        )]
        if pinned:
            evaluations = [evaluation for evaluation in evaluations if evaluation["latest"]["date"] == session_date]
    elif mode == "research":
        alerts = [alert for alert in alerts if alert["kind"] in ("event", "market_open_reminder")
                  or alert["kind"] == "brief" and alert.get("task_kind") == "research"]
    return {"tasks": tasks, "issues": issues, "pending_alerts": alerts,
            "pending_evaluations": evaluations,
            "schedule_context": context}


def market_schedule(place, instruments, at, overrides, venues):
    zone = sessions.zone_for(place, venues)
    today = at.astimezone(zone).date()
    calendar = []
    for offset in range(8):
        trading_day = today + timedelta(days=offset)
        session = sessions.session(place, trading_day, overrides, venues)
        day = {"trading_day": trading_day.isoformat(), "status": "calendar_missing"}
        if session is not None:
            close = session["close"]
            day.update(status="trading_day" if close else "closed", source=session["source"],
                       verified_at=overrides.get((place, trading_day.isoformat()), {}).get("verified_at"),
                       close=close.isoformat() if close else None,
                       segments=[[left.isoformat(), right.isoformat()] for left, right in session["segments"]])
        calendar.append(day)
    sources = sessions.OFFICIAL_CALENDAR_SOURCES.get(place)
    if place in venues:
        sources = [venues[place]["calendar_source"]]
    return {"market": place, "timezone": zone.key, "instruments": instruments, "calendar": calendar,
            "official_calendar_sources": sources or []}


def day_break(left, following, trading_day, zone):
    return following is not None and left.astimezone(zone).date() == following.astimezone(zone).date() == trading_day


def calendar_overrides(db):
    return {(row["market"], row["day"]): json.loads(row["data"])
            for row in db.execute("SELECT * FROM monitor_session_overrides")}


def import_calendar(db, raw, confirm):
    venues = config(db)["venues"]
    entries = [sessions.override(item, venues) for item in (raw if isinstance(raw, list) else [raw])]
    if confirm:
        db.executemany("INSERT OR REPLACE INTO monitor_session_overrides VALUES (?, ?, ?)",
                       [(row["market"], row["date"], dump(row)) for row in entries])
    return {"preview": not confirm, "sessions": entries}


def source_key(row):
    return (row["source"], row["currency"], row["basis"], row["interval_minutes"], row["volume_unit"] or "",
            row.get("data_kind") or "ohlcv", row["unit"])


def retry_ready(attempted, task, at):
    minutes = ARCHIVE_RETRY_MINUTES if task["kind"] in ("close", "fx_daily") else 5
    return attempted is None or at - intraday.moment(attempted) >= timedelta(minutes=minutes)


def crypto_alert_allowed(settings, at):
    window = settings["crypto_alert_window"]
    if not window:
        return True
    now = at.astimezone(ZoneInfo(window["timezone"])).time()
    opening, closing = sessions.clock(window["start"]), sessions.clock(window["end"])
    return opening <= now < closing if opening < closing else now >= opening or now < closing


def candidate(db, home, file_format, instrument, selected_strategy, rows, quality, day, settings, at, expires):
    if not selected_strategy or not selected_strategy["enabled"]:
        return {"status": "no_strategy"}
    if not rows:
        return {"status": "no_completed_data"}
    latest = max(rows, key=lambda row: row["end_at"])
    if latest["market"] == "CRYPTO" and not crypto_alert_allowed(settings, at):
        return {"status": "outside_alert_window"}
    age = timedelta(minutes=settings["max_age_minutes"])
    if at - intraday.moment(latest["end_at"]) > age:
        return {"status": "stale", "latest": latest}
    price_only = latest.get("data_kind") == "price_point"
    if not price_only and (not latest["volume"] or decimal(latest["volume"]) == 0):
        return {"status": "no_confirmed_trades", "latest": latest}
    prior = [row for row in rows if row["end_at"] < latest["end_at"] and source_key(row) == source_key(latest)]
    prior_session = datetime.fromisoformat(day).date()
    for offset in range(1, 8):
        date_key = (prior_session - timedelta(days=offset)).isoformat()
        archived = intraday.history(home, file_format, instrument, date_key)
        compatible = [row for row in archived if source_key(row) == source_key(latest)]
        if compatible:
            prior = compatible + prior
            break
    daily_source = {"AKShare/stock_zh_a_hist_min_em": "AKShare/stock_zh_a_hist_em",
                    "AKShare/fund_etf_hist_min_em": "AKShare/fund_etf_hist_em",
                    intraday.SGE_POINTS: "AKShare/spot_hist_sge"}.get(latest["source"], latest["source"])
    daily = market.history(home, file_format, instrument=instrument, until=day, limit=settings["daily_lookback"] * 3)
    daily = [row for row in daily if row["date"] < day and row["currency"] == latest["currency"]
             and row["basis"] == "raw" and row["unit"] == latest["unit"]
             and row["source"] == daily_source][:settings["daily_lookback"]]
    if not prior and not daily:
        return {"status": "insufficient_history", "latest": latest}
    identifier = key("evaluation", instrument, selected_strategy["revision"], latest["end_at"])
    packet = {"id": identifier, "instrument": instrument, "strategy": selected_strategy, "latest": latest,
              "intraday_coverage": quality, "intraday_history": prior[-120:], "daily_history": daily,
              "price_only": price_only, "configured_source": settings["data_sources"].get(instrument, "builtin")}
    expiry = min(expires, intraday.moment(latest["end_at"]) + age)
    if expiry <= at:
        return {"status": "stale", "latest": latest}
    db.execute("INSERT OR IGNORE INTO monitor_evaluations VALUES (?, ?, ?, ?, ?, ?, NULL)",
               (identifier, instrument, selected_strategy["revision"], latest["end_at"], expiry.isoformat(), dump(packet)))
    stored = db.execute("SELECT * FROM monitor_evaluations WHERE id=?", (identifier,)).fetchone()
    if stored["result"] or stored["expires_at"] <= at.isoformat():
        return {"status": "already_evaluated", "latest": latest}
    return {"status": "evaluate", "evaluation": json.loads(stored["data"])}


def decide(db, identifier, raw, settings, records, at):
    object_keys(raw, {"status", "reason"}, {"evidence", "required_fields"})
    status = raw["status"]
    if status not in ("met", "not_met", "insufficient_evidence") or not raw["reason"].strip():
        raise ValueError("provide an evaluation status and explanation")
    db.execute("BEGIN IMMEDIATE")
    row = db.execute("SELECT * FROM monitor_evaluations WHERE id=?", (identifier,)).fetchone()
    if row is None:
        raise ValueError("unknown evaluation")
    if row["result"]:
        return {**json.loads(row["result"]), "reused": True}
    current = strategy(db, row["instrument"])
    packet = json.loads(row["data"])
    if row["expires_at"] <= at.isoformat() or not current or not current["enabled"] or current["revision"] != row["revision"]:
        raise ValueError("evaluation expired or strategy has changed")
    if row["instrument"] not in active_instruments(db, settings):
        raise ValueError("instrument is no longer monitored")
    latest = packet["latest"]
    place = latest["market"]
    chosen_source = settings["data_sources"].get(row["instrument"], "builtin")
    if chosen_source != packet.get("configured_source", "builtin"):
        raise ValueError("the instrument's data source has changed")
    session = sessions.session(place, datetime.fromisoformat(latest["date"]).date(), calendar_overrides(db), settings["venues"])
    if not session or not any(left <= at < right for left, right in session["segments"]):
        raise ValueError("market is no longer in a monitored session")
    if place == "CRYPTO" and not crypto_alert_allowed(settings, at):
        raise ValueError("outside the configured crypto alert window")
    if events.halts(records, row["instrument"], at, at):
        raise ValueError("the instrument is under a verified trading halt")
    allowed = {item["end_at"] for item in [packet["latest"], *packet["intraday_history"]]}
    allowed.update(item["date"] for item in packet["daily_history"])
    evidence = raw.get("evidence", [])
    if not isinstance(evidence, list) or set(evidence) - allowed:
        raise ValueError("evidence must reference a supplied bar end timestamp or daily date")
    if status == "met" and (row["bar_end"] not in evidence or not set(evidence) - {row["bar_end"]}):
        raise ValueError("a trade review needs current and historical evidence")
    if status == "met" and packet.get("price_only") and raw.get("required_fields") != ["close"]:
        raise ValueError("price-only inputs require required_fields ['close']; use insufficient_evidence for other fields")
    previous = db.execute("""SELECT bar_end,result FROM monitor_evaluations WHERE instrument=? AND revision=?
                            AND result IS NOT NULL AND json_extract(result,'$.status')!='insufficient_evidence'
                            ORDER BY bar_end DESC LIMIT 1""", (row["instrument"], row["revision"])).fetchone()
    if previous and previous["bar_end"] > row["bar_end"]:
        raise ValueError("a newer observation has already been evaluated")
    result = {"id": identifier, "status": status, "reason": raw["reason"], "evidence": evidence}
    if status == "met" and (not previous or json.loads(previous["result"])["status"] != "met"):
        result["alert_id"] = queue(db, key("trade_review", identifier), "trade_review",
                                   {"instrument": row["instrument"], "reason": raw["reason"], "evidence": evidence,
                                    "latest": latest, "strategy_revision": row["revision"]}, at,
                                   intraday.moment(row["expires_at"]))
    db.execute("UPDATE monitor_evaluations SET result=? WHERE id=?", (dump(result), identifier))
    return result


def recent_evidence(db, instruments, lower, upper):
    records = []
    for instrument in instruments:
        for row in db.execute("""SELECT result FROM monitor_evaluations WHERE instrument=? AND bar_end>? AND bar_end<=?
                                AND result IS NOT NULL ORDER BY bar_end""", (instrument, lower, upper)):
            evaluation = json.loads(row["result"])
            if evaluation["status"] == "met":
                records.append({"instrument": instrument, **evaluation})
    return records


def task_lock(db, home, task_id):
    row = db.execute("SELECT data FROM monitor_tasks WHERE id=?", (task_id,)).fetchone()
    if row is None:
        raise ValueError("unknown monitor task")
    task = json.loads(row["data"])
    return FileLock(str(home / f'.monitor-{task["market"] or "global"}-{task["kind"]}.lock'), timeout=15)


def collect_task(db, home, storage, settings, task_id, at):
    with task_lock(db, home, task_id):
        row = db.execute("SELECT * FROM monitor_tasks WHERE id=?", (task_id,)).fetchone()
        task = json.loads(row["data"])
        previous = json.loads(row["result"]) if row["result"] else None
        if row["finished_at"]:
            if task["kind"] == "intraday" and previous:
                # Return an undecided packet again if the caller lost the first response.
                for item in previous["observations"]:
                    packet = item.get("evaluation")
                    if not packet:
                        continue
                    evaluation = db.execute("SELECT result,expires_at FROM monitor_evaluations WHERE id=?",
                                            (packet["id"],)).fetchone()
                    current = strategy(db, item["instrument"])
                    if evaluation["result"] or evaluation["expires_at"] <= at.isoformat() or (
                        not current or current["revision"] != packet["strategy"]["revision"]
                    ):
                        item.pop("evaluation")
                        item["strategy_status"] = "already_collected"
            return {**task, **(previous or {}), "reused": True}
        if task["expires_at"] and at >= intraday.moment(task["expires_at"]):
            return {**task, "status": "expired"}
        if not set(task["instruments"]) <= set(active_instruments(db, settings)):
            raise ValueError("task selection changed; run monitor tick again")
        if previous and (task["kind"] == "research" or not retry_ready(row["attempted_at"], task, at)):
            return {**task, **previous, "reused": True}
        if task["kind"] == "research":
            last = latest_attempt(db, "research", at)
            if task.get("research_anchor") != (last.isoformat() if last else None):
                return {**task, "status": "superseded"}
            result = run_research(db, home, settings, task, at)
        elif task["kind"] == "fx_daily":
            result = collect_daily_fx(home, storage["market_format"], task)
        else:
            result = collect_prices(db, home, storage, settings, task, at)
        finished = (at.isoformat() if task["kind"] in ("intraday", "fx_daily", "segment_close")
                    and result["status"] == "collected" else None)
        db.execute("UPDATE monitor_tasks SET attempted_at=?, result=?, finished_at=? WHERE id=?",
                   (at.isoformat(), dump(result), finished, task_id))
        db.commit()
        return {**task, **result}


def collect_daily_fx(home, file_format, task):
    day = task["session_date"]
    pairs = {"/".join(parse_fx_pair(item)) for item in task["instruments"]}
    saved = {row["instrument"] for row in market.same_day(home, file_format, day)
             if row["instrument"] in pairs and row["basis"] == "reference" and row["unit"] == "quote_per_base"
             and row["currency"] == row["instrument"].split("/")[1] and decimal(row["close"]) > 0}
    missing = pairs - saved
    result = (market_batch.collect(sorted(missing), "daily", day, day)["fx_collection"]
              if missing else {"results": [], "errors": [], "observations": []})
    rows = [row for row in result["observations"] if row["date"] == day and row["instrument"] in missing]
    if rows:
        result["archive"] = market.ingest(home, rows, file_format)
    missing -= {row["instrument"] for row in rows}
    return {"status": "partial" if missing else "collected", "fx_collection": result, "daily_missing": sorted(missing)}


def run_research(db, home, settings, task, at):
    collected, coverage = [], []
    for source, collect in ((events.FED_CALENDAR, events.fed_events),
                            (events.ECB_CALENDAR, events.ecb_events), (events.BLS_ICS, events.bls_events)):
        try:
            updates = collect(at, settings["event_days"])
            with connect(home, public=True) as public:
                public.executescript(events.SCHEMA)
                public.execute("BEGIN IMMEDIATE")
                saved = [events.ingest(public, item, at, automatic=True) for item in updates]
            collected.extend(saved)
            coverage.append({"source": source, "status": "checked", "received": len(saved)})
        except Exception as error:
            coverage.append({"source": source, "status": "unavailable", "error": str(error)})
    records = public_events(home)
    event_alerts(db, records, task["instruments"], settings, at)
    return {"status": "awaiting_research", "coverage": coverage, "event_updates": collected,
            "sources": events.SOURCE_GROUPS, "topics": settings["topics"],
            "upcoming": task_events(records, task, settings, at),
            "calendar_review": sessions.next_trading_days(task["instruments"], at, calendar_overrides(db), settings["venues"]),
            "event_review": {"from_utc": at.isoformat(),
                             "through_utc": (at + timedelta(days=settings["event_days"])).isoformat(),
                             "kinds": ["central_bank", "policy", "election", "earnings", "company", "economic_release"]}}


def task_events(records, task, settings, at):
    selected = [item for item in records if events.relevant(item, task["instruments"], settings["topics"])]
    return events.upcoming(selected, at, at + timedelta(days=settings["event_days"]))


def collect_prices(db, home, storage, settings, task, at):
    kind, place, day = task["kind"], task["market"], task["session_date"]
    segments = [(intraday.moment(left), intraday.moment(right)) for left, right in task["segments"]]
    if kind == "break":
        segments = [(left, right) for left, right in segments if right <= intraday.moment(task["due_at"])]
    end = min(at, segments[-1][1]) if segments else at
    requested = settings["close_bar_minutes"] if kind == "close" else 5
    observations = []
    # Gather public inputs before opening a private write transaction.
    collected = []
    records = public_events(home)
    for instrument in task["instruments"]:
        if not segments:
            observations.append({"instrument": instrument, "status": "daily_only"})
            continue
        if kind == "intraday" and (halts := events.halts(records, instrument, at, at)):
            observations.append({"instrument": instrument, "status": "halted", "halts": halts})
            continue
        provider = settings["data_sources"].get(instrument, "builtin")
        if provider == "builtin" and place not in settings["venues"]:
            rows, quality, failures = intraday.collect_bars(instrument, place, day, segments, end, backfill=kind == "close")
        else:
            rows, quality = [], intraday.coverage([], segments, end, requested)
            failures = [] if provider != "builtin" else [{"source": "external", "status": "source_not_configured"}]
        stored = intraday.archive_bars(home, storage["market_format"], instrument, day, rows)
        candidates = {}
        for row in stored:
            if provider != "builtin" and row["source"] != provider:
                continue
            start_at, end_at = intraday.moment(row["start_at"]), intraday.moment(row["end_at"])
            size = timedelta(minutes=int(row["interval_minutes"]))
            if end_at <= end and any(
                left <= start_at < end_at == min(start_at + size, right) and (start_at - left) % size == timedelta()
                for left, right in segments
            ):
                candidates.setdefault(source_key(row), []).append(row)
        if kind == "close":
            rollups = {}
            for series in sorted(candidates.values(), key=lambda items: int(items[0]["interval_minutes"]), reverse=True):
                if series[0].get("data_kind") != "price_point" and int(series[0]["interval_minutes"]) < requested:
                    for row in intraday.aggregate_bars(series, segments, end, requested):
                        rollups[source_key(row), row["start_at"]] = row
            for (identity, start_at), row in rollups.items():
                native = candidates.setdefault(identity, [])
                native[:] = [item for item in native if item["start_at"] != start_at]
                native.append(row)
        if candidates:
            # Compare compatible series against their own expected session coverage.
            choices = []
            for series in candidates.values():
                checked = intraday.coverage(series, segments, end, int(series[0]["interval_minutes"]))
                missing_minutes = checked["missing_minutes"]
                latest_at = max(intraday.moment(item["end_at"]).timestamp() for item in series)
                rank = (missing_minutes, checked["interval_minutes"] != requested,
                        checked["interval_minutes"], -latest_at) if kind == "close" else (
                    -latest_at, checked["interval_minutes"], missing_minutes,
                )
                choices.append((rank, series, checked))
            _, rows, quality = min(choices, key=lambda item: item[0])
            if kind == "close" and quality["interval_minutes"] == requested:
                selected_rollups = [row for row in rows if (source_key(row), row["start_at"]) in rollups]
                if selected_rollups:
                    intraday.archive_bars(home, storage["market_format"], instrument, day, selected_rollups)
        elif kind == "close":
            quality = intraday.coverage([], segments, end, requested)
        rows.sort(key=lambda item: item["end_at"])
        observed = {"instrument": instrument, "coverage": quality, "failures": failures}
        if kind == "close":
            observed["requested_interval_minutes"] = requested
        if rows:
            last = rows[-1]
            observed["latest"] = last
            summary = {"source": last["source"], "currency": last["currency"], "close": last["close"]}
            if last.get("data_kind") == "price_point":
                summary.update(data_kind="price_point", first_price=rows[0]["close"], last_price=last["close"])
            else:
                summary.update(open=rows[0]["open"], high=max((item["high"] for item in rows), key=decimal),
                               low=min((item["low"] for item in rows), key=decimal))
                summary.update({name: str(sum(decimal(item[name]) for item in rows)) if all(item[name] for item in rows) else None
                                for name in ("volume", "turnover", "trade_count")})
            observed["session_summary"] = summary
        observed["status"] = ("available" if not quality["missing"] else "partial") if rows else (
            "source_error" if any(item["status"] == "source_error" for item in failures) else "no_data"
        )
        if rows and all(row["volume"] and decimal(row["volume"]) == 0 for row in rows):
            observed["status"] = "no_reported_trades"
        if known_halts := events.halts(records, instrument, segments[0][0], end):
            observed["halts"] = known_halts
        if kind == "intraday":
            collected.append((instrument, observed, rows))
        observations.append(observed)

    if kind == "intraday":
        db.execute("BEGIN IMMEDIATE")
        for instrument, observed, rows in collected:
            opt = candidate(db, home, storage["market_format"], instrument, strategy(db, instrument), rows,
                            observed["coverage"], day, settings, at, intraday.moment(task["expires_at"]))
            if "latest" in opt:
                opt.pop("latest")
            observed["strategy_status"] = opt.pop("status")
            observed.update(opt)
        return {"status": "collected", "observations": observations}
    if kind == "segment_close":
        return {"status": "collected", "observations": observations}

    daily = []
    day_errors = []
    builtin = [code for code in task["instruments"] if place not in settings["venues"]
               and settings["data_sources"].get(code, "builtin") == "builtin"]
    if kind == "close":
        batches = market_batch.collect(builtin, "daily", day, day)
        for batch in batches.values():
            daily.extend(item for item in batch["observations"] if item["date"] == day)
            day_errors.extend(batch["errors"])
        if daily:
            market.ingest(home, daily, storage["market_format"])
        daily = [item for item in market.same_day(home, storage["market_format"], day)
                 if item["instrument"] in task["instruments"] and
                 (item["instrument"] in builtin or item["source"] == settings["data_sources"].get(item["instrument"]))]
    news = market_batch.collect(builtin if place != "SGE" else [], "news", day, day)
    headlines = [item for part in news.values() for item in part["headlines"]]
    news_errors = [item for part in news.values() for item in part["errors"]]
    lower = segments[0][0].isoformat() if segments else f"{day}T00:00:00+00:00"
    bars_missing = any(item.get("coverage", {}).get("missing") for item in observations)
    daily_missing = sorted(set(task["instruments"]) - {row["instrument"] for row in daily}) if kind == "close" else []
    return {"status": "awaiting_research", "observations": observations, "daily": daily, "daily_missing": daily_missing,
            "daily_errors": day_errors, "headlines": headlines, "news_errors": news_errors,
            "strategy_matches": recent_evidence(db, task["instruments"], lower, end.isoformat()),
            "upcoming": task_events(records, task, settings, at), "sources": events.SOURCE_GROUPS,
            "topics": settings["topics"], "archive_incomplete": bool(bars_missing or daily_missing)}


def finish_task(db, task_id, raw, at):
    object_keys(raw, {"summary", "coverage"}, {"language", "report_ids", "changed"})
    if not isinstance(raw["summary"], str) or not isinstance(raw["coverage"], list):
        raise ValueError("provide a summary string and source coverage array")
    changed = raw.get("changed", True)
    if type(changed) is not bool:
        raise ValueError("changed must be true or false")
    if changed and not raw["summary"].strip():
        raise ValueError("a changed summary requires text")
    if raw.get("language"):
        language(raw["language"])
    report_ids = raw.get("report_ids", [])
    if not isinstance(report_ids, list) or any(type(item) is not int or item <= 0 for item in report_ids):
        raise ValueError("report_ids must contain positive public report IDs")
    for item in raw["coverage"]:
        object_keys(item, {"source", "status"}, {"detail"})
        if item["status"] not in ("checked", "unavailable", "not_checked") or not item["source"].strip():
            raise ValueError("record source coverage as checked, unavailable or not_checked")

    db.execute("BEGIN IMMEDIATE")
    row = db.execute("SELECT * FROM monitor_tasks WHERE id=?", (task_id,)).fetchone()
    if not row or not row["result"] or json.loads(row["data"])["kind"] in ("intraday", "fx_daily", "segment_close"):
        raise ValueError("collect the research or session task before finishing it")
    task, result = json.loads(row["data"]), json.loads(row["result"])
    prior = result.get("brief")
    if row["finished_at"] or prior == raw:
        return {"id": task_id, "status": "finished" if row["finished_at"] else "archive_incomplete", "reused": True}
    result["brief"] = raw
    incomplete = task["kind"] == "close" and result["archive_incomplete"]
    if changed:
        # A partial close digest can be followed by one final digest when missing data arrives.
        alert_id = (key("brief", "close", task["market"], task["session_date"], incomplete)
                    if task["kind"] == "close" else key("brief", task_id, incomplete))
        queue(db, alert_id, "brief", {"task_id": task_id, "task_kind": task["kind"],
                                     "market": task["market"], "session_date": task["session_date"],
                                     "archive_incomplete": incomplete, "summary": raw["summary"]}, at)
    else:
        alert_id = None
    db.execute("UPDATE monitor_tasks SET result=?, finished_at=? WHERE id=?",
               (dump(result), None if incomplete else at.isoformat(), task_id))
    return {"id": task_id, "status": "archive_incomplete" if incomplete else "finished", "alert_id": alert_id}
