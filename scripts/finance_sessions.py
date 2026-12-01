"""Regular cash-market sessions with dated exchange notices and local overrides."""

import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import finance_crypto
from finance_quote import parse_fx_pair
from finance_reports import source_url
from finance_store import iso_date, object_keys, timestamp

ZONES = {"SH": "Asia/Shanghai", "SZ": "Asia/Shanghai", "BJ": "Asia/Shanghai",
         "HK": "Asia/Hong_Kong", "US": "America/New_York", "CRYPTO": "UTC", "SGE": "Asia/Shanghai"}
MAINLAND = "01-01 01-02 02-16 02-17 02-18 02-19 02-20 02-23 04-06 05-01 05-04 05-05 06-19 09-25 10-01 10-02 10-05 10-06 10-07"
CN_SOURCES = {
    "SH": "https://www.sse.com.cn/disclosure/dealinstruc/closed/",
    "SZ": "https://www.szse.cn/disclosure/notice/general/t20251222_618087.html",
    "BJ": "https://www.bse.cn/important_news/200027428.html",
}
US_SOURCE = "https://www.nyse.com/trade/hours-calendars"
SGE_HOLIDAYS = "https://www.sge.com.cn/jjsnotice/10007108"
SGE_NIGHT_OPEN = time(20)
OFFICIAL_CALENDAR_SOURCES = {
    **{market: [url] for market, url in CN_SOURCES.items()},
    "HK": ["https://www.hkex.com.hk/News/HKEX-Calendar?sc_lang=en",
           "https://www.hkex.com.hk/Services/Trading-hours-and-Severe-Weather-Arrangements/Trading-Hours/Securities-Market?sc_lang=en"],
    "US": [US_SOURCE, "https://www.nasdaq.com/holidayandtradinghours"],
    "SGE": ["https://www.sge.com.cn/jjsnotice", SGE_HOLIDAYS],
}
CALENDARS = {
    **{(market, 2026): (MAINLAND, {}, url) for market, url in CN_SOURCES.items()},
    ("SGE", 2026): (MAINLAND, {}, SGE_HOLIDAYS),
    ("HK", 2026): (
        "01-01 02-17 02-18 02-19 04-03 04-06 04-07 05-01 05-25 06-19 07-01 10-01 10-19 12-25",
        dict.fromkeys(("02-16", "12-24", "12-31"), "12:00"),
        "https://www.hkex.com.hk/-/media/HKEX-Market/Services/Circulars-and-Notices/Participant-and-Members-Circulars/SEHK/2025/ce_SEHK_CT_075_2025.pdf",
    ),
    ("HK", 2027): (
        "01-01 02-08 02-09 03-26 03-29 04-05 05-13 06-09 07-01 09-16 10-01 10-08 12-27",
        dict.fromkeys(("02-05", "12-24", "12-31"), "12:00"),
        "https://www.hkex.com.hk/-/media/HKEX-Market/Services/Circulars-and-Notices/Participant-and-Members-Circulars/SEHK/2026/cc_SEHK_CT_077_2026.pdf",
    ),
    ("US", 2026): ("01-01 01-19 02-16 04-03 05-25 06-19 07-03 09-07 11-26 12-25",
                   {"11-27": "13:00", "12-24": "13:00"}, US_SOURCE),
    ("US", 2027): ("01-01 01-18 02-15 03-26 05-31 06-18 07-05 09-06 11-25 12-24",
                   {"11-26": "13:00"}, US_SOURCE),
    ("US", 2028): ("01-17 02-21 04-14 05-29 06-19 07-04 09-04 11-23 12-25",
                   {"07-03": "13:00", "11-24": "13:00"}, US_SOURCE),
}
HOURS = {"SH": [("09:30", "11:30"), ("13:00", "15:00")],
         "SZ": [("09:30", "11:30"), ("13:00", "15:00")],
         "BJ": [("09:30", "11:30"), ("13:00", "15:00")],
         "HK": [("09:30", "12:00"), ("13:00", "16:00")],
         "US": [("09:30", "16:00")]}


def instrument_code(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Z0-9.^:/_=-]+", value.strip().upper()):
        raise ValueError("use a qualified public instrument code")
    return value.strip().upper()


def market_for(instrument, venues=None):
    if parse_fx_pair(instrument):
        return None
    if finance_crypto.pair(instrument):
        return "CRYPTO"
    prefix, _, contract = instrument.partition(":")
    if contract and prefix in (venues or {}):
        return prefix
    if re.fullmatch(r"(?:SH|SZ|BJ):[0-9]{6}", instrument):
        return instrument[:2]
    if instrument == "SGE:AU99.99":
        return "SGE"
    if re.fullmatch(r"(?:[0-9]{1,4}|0[0-9]{4})\.HK", instrument):
        return "HK"
    if re.fullmatch(r"[A-Z][A-Z0-9]{0,5}(?:-[A-Z])?", instrument):
        return "US"
    return None


def zone_for(market, venues=None):
    return ZoneInfo(venues[market]["timezone"] if market in (venues or {}) else ZONES[market])


def override(raw, venues=None):
    object_keys(raw, {"market", "date", "segments", "source"}, {"final_close", "verified_at", "windows"})
    market = raw["market"]
    if market not in OFFICIAL_CALENDAR_SOURCES and market not in (venues or {}):
        raise ValueError("market needs a built-in or configured exchange calendar")
    day = iso_date(raw["date"])
    segments = raw["segments"]
    if "windows" in raw:
        if segments or raw.get("final_close") or not isinstance(raw["windows"], list):
            raise ValueError("absolute windows require empty segments and no final_close")
        windows = []
        zone = zone_for(market, venues)
        for entry in raw["windows"]:
            if not isinstance(entry, list) or len(entry) != 2:
                raise ValueError("windows must be [start, end] timestamp pairs")
            left, right = (timestamp(value) for value in entry)
            if left >= right or windows and windows[-1][1] > left:
                raise ValueError("windows must be ordered, nonoverlapping and nonempty")
            windows.append([left, right])
        if windows:
            first = datetime.fromisoformat(windows[0][0]).astimezone(zone).date()
            last = datetime.fromisoformat(windows[-1][1]).astimezone(zone).date()
            if last.isoformat() != day or first < last - timedelta(days=7):
                raise ValueError("windows must end on the exchange trading date and begin within the previous seven days")
        segments = []
    elif market in (venues or {}):
        raise ValueError("configured venues require absolute windows")
    if not isinstance(segments, list):
        raise ValueError("segments must be an array of [open, close] pairs")
    previous = ""
    for segment in segments:
        if not isinstance(segment, list) or len(segment) != 2:
            raise ValueError("segments must be [open, close] pairs")
        start, end = segment
        clock(start)
        clock(end)
        if not previous <= start < end:
            raise ValueError("segments must be sorted, nonoverlapping and nonempty")
        previous = end
    final = raw.get("final_close")
    if market == "SGE":
        if segments:
            raise ValueError("SGE overrides use empty segments and an optional daily final_close")
        if final is not None:
            clock(final)
    elif final is not None and (not segments or clock(final) < clock(previous)):
        raise ValueError("final_close must follow the last segment")
    return {"market": market, "date": day, "segments": segments,
            "final_close": final, "source": source_url(raw["source"]),
            "verified_at": timestamp(raw["verified_at"]) if raw.get("verified_at") else None,
            **({"windows": windows} if "windows" in raw else {})}


def clock(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{2}:[0-9]{2}", value):
        raise ValueError("time must be HH:MM")
    return time.fromisoformat(value)


def session(market, day, overrides, venues=None):
    zone = zone_for(market, venues)

    def boundary(value):
        return datetime.combine(day, clock(value), zone).astimezone(timezone.utc)

    if market == "CRYPTO":
        start = boundary("00:00")
        return {"segments": [(start, start + timedelta(days=1))], "close": start + timedelta(days=1),
                "source": "https://developers.binance.com/en/docs/products/spot/rest-api/market-data-endpoints"}
    custom = overrides.get((market, day.isoformat()))
    if custom is not None:
        if "windows" in custom:
            intervals = [tuple(datetime.fromisoformat(value) for value in window) for window in custom["windows"]]
            return {"segments": intervals, "close": intervals[-1][1] if intervals else None, "source": custom["source"]}
        hours, final, source = custom["segments"], custom["final_close"], custom["source"]
    else:
        calendar = CALENDARS.get((market, day.year))
        if calendar is None:
            return None
        holidays, early, source = calendar
        short = day.strftime("%m-%d")
        final = None
        if day.weekday() >= 5 or short in holidays.split():
            hours = []
        elif market == "SGE":
            hours = [("09:00", "15:30")]
        elif short in early:
            hours = [(HOURS[market][0][0], early[short])]
        else:
            hours = HOURS[market]
    segments = [(boundary(start), boundary(end)) for start, end in hours]
    if market == "SGE" and segments and custom is None:
        previous = day - timedelta(days=3 if day.weekday() == 0 else 1)
        prior_calendar = CALENDARS.get((market, previous.year))
        override_prior = overrides.get((market, previous.isoformat()))
        prior_open = (bool(override_prior["segments"] or override_prior["final_close"] or override_prior.get("windows"))
                      if override_prior else prior_calendar and previous.strftime("%m-%d") not in prior_calendar[0].split())
        if prior_open:
            left = datetime.combine(previous, SGE_NIGHT_OPEN, zone).astimezone(timezone.utc)
            right = datetime.combine(previous + timedelta(days=1), time(2, 30), zone).astimezone(timezone.utc)
            segments.insert(0, (left, right))
    close = segments[-1][1] if segments else None
    if final:
        close = boundary(final)
    elif close and market == "HK":
        close += timedelta(minutes=10)
    return {"segments": segments, "close": close, "source": source}


def next_trading_days(instruments, at, overrides, venues=None):
    result = []
    for market in sorted({market_for(instrument, venues) for instrument in instruments} - {None}):
        zone = zone_for(market, venues)
        local_day = at.astimezone(zone).date()
        check = {"market": market, "timezone": zone.key, "after_date": local_day.isoformat()}
        if market == "CRYPTO":
            result.append({**check, "status": "continuous"})
            continue
        sources = OFFICIAL_CALENDAR_SOURCES.get(market) or [venues[market]["calendar_source"]]
        check.update(status="needs_verification", official_sources=sources)
        for offset in range(1, 32):
            day = local_day + timedelta(days=offset)
            current = session(market, day, overrides, venues)
            if current is None:
                if day.weekday() >= 5 and market in OFFICIAL_CALENDAR_SOURCES:
                    continue
                check["first_uncovered_date"] = day.isoformat()
                break
            if current["close"]:
                custom = overrides.get((market, day.isoformat()), {})
                check.update(status="local_candidate", date=day.isoformat(), source=current["source"],
                             verified_at=custom.get("verified_at"),
                             segments=[[start.astimezone(zone).isoformat(), end.astimezone(zone).isoformat()]
                                       for start, end in current["segments"]],
                             final_close=current["close"].astimezone(zone).isoformat())
                break
        result.append(check)
    return result
