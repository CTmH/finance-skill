"""Compare a recurring collection expression with an exchange calendar."""

import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter, croniter_range

import finance_sessions as sessions


def schedule(expression, timezone_name, default_zone):
    if not expression:
        if timezone_name:
            raise ValueError("--cron-timezone requires --cron-expr")
        return None
    expression = " ".join(expression.split())
    if len(expression.split()) != 5 or re.search(r"\b[HR](?:\b|\()", expression, re.IGNORECASE) or not croniter.is_valid(expression):
        raise ValueError("--cron-expr must be a valid five-field cron expression")
    try:
        zone = ZoneInfo(timezone_name) if timezone_name else default_zone
    except (ValueError, ZoneInfoNotFoundError) as error:
        raise ValueError("--cron-timezone must be an IANA timezone") from error
    return {"expression": expression, "timezone": zone.key}


def slots(expression, zone, start, end):
    return [value.astimezone(timezone.utc) for value in
            croniter_range(start.astimezone(zone), end.astimezone(zone), expression, exclude_ends=False)]


def missing_slots(session, scheduled, end):
    missing = ["segment" for left, right in session["segments"] if not any(left <= at < right for at in scheduled)]
    if not any(session["close"] <= at < end for at in scheduled):
        missing.append("close")
    return missing


def weekday_expression(days):
    ranges = []
    for day in sorted(days):
        if ranges and ranges[-1][-1] + 1 == day:
            ranges[-1].append(day)
        else:
            ranges.append([day])
    return ",".join(str(group[0]) if len(group) == 1 else f"{group[0]}-{group[-1]}" for group in ranges)


def review(task, overrides, venues):
    venue, day = task["market"], date.fromisoformat(task["session_date"])
    zone = sessions.zone_for(venue, venues)
    cron = task.get("cron")
    result = {"status": "schedule_not_provided", "next_trading_day": None, "missing": [],
              "closed_triggers": [], "unverified": []}
    if venue == "CRYPTO":
        return {**result, "status": "continuous"}

    calendar = [(day + timedelta(days=offset), sessions.session(venue, day + timedelta(days=offset), overrides, venues))
                for offset in range(1, 32)]
    for trading_day, session in calendar:
        if session is None:
            break
        if session["close"]:
            result["next_trading_day"] = {
                "date": trading_day.isoformat(), "source": session["source"],
                "segments": [[left.isoformat(), right.isoformat()] for left, right in session["segments"]],
                "close": session["close"].isoformat(),
            }
            break
    week = calendar[:7]
    result["unverified"] = [value.isoformat() for value, session in week if session is None]
    if result["unverified"]:
        result["official_sources"] = sessions.OFFICIAL_CALENDAR_SOURCES.get(venue) or [venues[venue]["calendar_source"]]
    if not cron:
        return result

    cron_zone = ZoneInfo(cron["timezone"])
    start = datetime.combine(week[0][0], time.min, zone)
    end = datetime.combine(week[-1][0] + timedelta(days=1), time.min, zone)
    windows = [window for _, session in calendar if session for window in session["segments"]]
    if windows:
        start = min(start, min(left for left, _ in windows))
    scheduled = slots(cron["expression"], cron_zone, start, end)
    open_days = set()
    all_local = True
    for value, session in week:
        if session is None:
            continue
        left = datetime.combine(value, time.min, zone)
        right = datetime.combine(value + timedelta(days=1), time.min, zone)
        if session["close"]:
            open_days.add(value.isoweekday() % 7)
            all_local &= all(left <= opened < closed <= right for opened, closed in session["segments"])
            missing = missing_slots(session, scheduled, right)
            if missing:
                result["missing"].append({"date": value.isoformat(), "missing": missing})
        elif any(left <= at < right and not any(a <= at < b for a, b in windows) for at in scheduled):
            result["closed_triggers"].append(value.isoformat())

    result["status"] = "review" if any(result[name] for name in ("unverified", "missing", "closed_triggers")) else "covered"
    result["cron"] = cron
    fields = cron["expression"].split()
    if (result["status"] == "review" and not result["unverified"] and open_days and all_local and zone == cron_zone
            and fields[2:4] == ["*", "*"]):
        proposed = " ".join([*fields[:4], weekday_expression(open_days)])
        times = slots(proposed, zone, start, end)
        if proposed != cron["expression"] and all(
            not missing_slots(session, times, datetime.combine(value + timedelta(days=1), time.min, zone))
            for value, session in week if session and session["close"]
        ):
            result["suggested_expression"] = proposed
    return result
