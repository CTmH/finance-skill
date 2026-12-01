"""Completed intraday bars and an archive separate from daily valuations."""

import hashlib
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import finance_akshare as ak
import finance_crypto as crypto
import finance_yahoo as yahoo
from finance_market import FIELDS, market_row, table_read, write_table_atomic
from finance_reports import source_url
from finance_sessions import SGE_NIGHT_OPEN, ZONES, instrument_code, market_for, session
from finance_store import decimal, iso_date, object_keys, timestamp

BAR_FIELDS = FIELDS + ("start_at", "end_at", "interval_minutes", "turnover", "trade_count", "data_kind")
PRICE_KEYS = ("open", "high", "low", "close", "volume")
SGE_GRAPH = "https://www.sge.com.cn/graph/quotations"
SGE_POINTS = "SGE minute price points"
SGE_ZONE = ZoneInfo(ZONES["SGE"])


def validate_interval(minutes):
    if type(minutes) is not int or not 5 <= minutes <= 1440 or minutes % 5:
        raise ValueError("bar interval must be a multiple of 5 between 5 and 1440 minutes")
    return minutes


def moment(value):
    return datetime.fromisoformat(timestamp(value))


def bar(instrument, market, day, start, minutes, currency, source, fields, *, end=None, unit=None):
    end = end or (start + timedelta(minutes=minutes))
    row = market_row({"instrument": instrument, "market": market, "date": day, "currency": currency,
                      "unit": unit or {"CRYPTO": "coin", "SGE": "gram"}.get(market, "share"),
                      "basis": "raw", "source": source,
                      **{key: fields.get(key) for key in (*PRICE_KEYS, "volume_unit")}})
    if any(not row[key] or decimal(row[key]) <= 0 for key in PRICE_KEYS[:4]):
        raise ValueError("bar requires positive OHLC prices")
    opening, high, low, close = (decimal(row[key]) for key in PRICE_KEYS[:4])
    if low > min(opening, close) or high < max(opening, close):
        raise ValueError("inconsistent bar high or low")
    activity = {}
    for key in ("turnover", "trade_count"):
        value = fields.get(key)
        number = decimal(value) if value not in (None, "") else None
        if number is not None and (number < 0 or key == "trade_count" and number != int(number)):
            raise ValueError(f"invalid {key}")
        activity[key] = str(number) if number is not None else ""
    return {**row, "start_at": start.isoformat(), "end_at": end.isoformat(),
            "interval_minutes": str(minutes), "data_kind": "ohlcv", **activity}


def sge_snapshot_at(delaystr, day, session_segments):
    reported = datetime.strptime(delaystr, "%Y年%m月%d日 %H:%M:%S").replace(tzinfo=SGE_ZONE)
    if any(left <= reported <= right for left, right in session_segments):
        return reported

    if reported.date().isoformat() == day:
        # The trading-date label can accompany a clock from an earlier night session.
        candidates = set()
        for left, right in session_segments:
            first = left.astimezone(SGE_ZONE).date()
            last = right.astimezone(SGE_ZONE).date()
            if first == last:
                continue
            for offset in range((last - first).days + 1):
                candidate = datetime.combine(first + timedelta(days=offset), reported.time(), SGE_ZONE)
                if left <= candidate <= right:
                    candidates.add(candidate)
        if len(candidates) == 1:
            return candidates.pop()
        if not candidates:
            left, close = max(session_segments, key=lambda segment: segment[1])
            # A publication after the day session belongs to it until the evening handover.
            if (left.astimezone(SGE_ZONE).date() == close.astimezone(SGE_ZONE).date() == reported.date()
                    and reported > close and reported.time() < SGE_NIGHT_OPEN):
                return reported
    raise ValueError("SGE feed update does not map to a unique requested session time")


def sge_snapshot_points(payload, instrument, day, session_segments, segments, bars_until, *, snapshot_as_of=None):
    if (payload["heyue"].upper() != instrument.split(":")[-1] or not isinstance(payload["times"], list)
            or not isinstance(payload["data"], list) or len(payload["times"]) != len(payload["data"])):
        raise ValueError("unexpected SGE instrument or time series shape")
    updated = sge_snapshot_at(payload["delaystr"], day, session_segments)
    if snapshot_as_of is not None and updated > snapshot_as_of:
        raise ValueError("SGE feed update is later than the requested cutoff")

    # Check for ambiguous clocks across the full trading day, even for a partial archive.
    by_clock = {}
    minute = timedelta(minutes=1)
    session_end = max(right for _, right in session_segments)
    for start, end in intervals(session_segments, 1, session_end):
        stamp = moment(end)
        if stamp - moment(start) != minute:
            continue
        clock = stamp.astimezone(SGE_ZONE).strftime("%H:%M")
        if clock in by_clock:
            raise ValueError(f"SGE minute clock maps to multiple session times: {clock}")
        by_clock[clock] = (start, end)

    requested = intervals(segments, 1, min(bars_until, updated))
    seen = {}
    for clock, value in zip(payload["times"], payload["data"]):
        window = by_clock.get(clock)
        if window not in requested or value in ("", "-", "--", None):
            continue
        price = decimal(value)
        if price <= 0:
            continue
        if window in seen:
            if seen[window] != price:
                raise ValueError(f"conflicting SGE prices for minute clock: {clock}")
            continue
        seen[window] = price
        start, end = window
        row = market_row({"instrument": instrument, "market": "SGE", "date": day, "currency": "CNY",
                          "unit": "gram", "basis": "raw", "source": SGE_POINTS, "close": value,
                          "observed_at": updated.isoformat(), "source_url": SGE_GRAPH})
        yield {**row, "start_at": start, "end_at": end, "interval_minutes": "1",
               "turnover": "", "trade_count": "", "data_kind": "price_point"}


def collect_sge_bars(instrument, day, session_segments, segments, bars_until, *, snapshot_as_of=None):
    import requests

    rows, failures = [], []
    if session_segments and segments:
        try:
            response = requests.get(SGE_GRAPH, params={"instid": "Au99.99"}, timeout=(4, 10), headers={
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Referer": "https://www.sge.com.cn/", "Origin": "https://www.sge.com.cn",
                "X-Requested-With": "XMLHttpRequest", "User-Agent": "Mozilla/5.0",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            })
            response.raise_for_status()
            rows = list(sge_snapshot_points(response.json(), instrument, day, session_segments, segments, bars_until,
                                            snapshot_as_of=snapshot_as_of))
        except Exception as error:
            failures = [{"source": SGE_POINTS, "status": "source_error", "error": str(error)}]
    if not rows and not failures:
        failures = [{"source": SGE_POINTS, "status": "no_data"}]
    return rows, coverage(rows, segments, bars_until, 1), failures


def ak_bars(instrument, market, day, segments, until, minutes):
    client = ak.client()
    code = instrument.split(":")[-1] if market != "HK" else instrument.split(".")[0].zfill(5)
    currency = "HKD" if market == "HK" else "CNY"
    if market == "HK":
        endpoint = "stock_hk_hist_min_em"
    else:
        kind, _, _ = ak.route(instrument)
        if kind not in ("stock", "etf"):
            raise ValueError("the AKShare minute adapter supports mainland stocks and ETFs")
        endpoint = "stock_zh_a_hist_min_em" if kind == "stock" else "fund_etf_hist_min_em"
    zone = ZoneInfo(ZONES[market])
    frame = getattr(client, endpoint)(symbol=code, period=str(minutes), adjust="",
                                      start_date=segments[0][0].astimezone(zone).strftime("%Y-%m-%d %H:%M:%S"),
                                      end_date=until.astimezone(zone).strftime("%Y-%m-%d %H:%M:%S"))
    for row in ak.rows(frame):
        if not row.get("收盘"):
            continue
        end = datetime.fromisoformat(str(row["时间"])).replace(tzinfo=zone).astimezone(timezone.utc)
        start = end - timedelta(minutes=minutes)
        if any(left <= start < end <= right for left, right in segments) and end <= until:
            yield bar(instrument, market, day, start, minutes, currency, f"AKShare/{endpoint}",
                      {**{key: row.get(label) for key, label in ak.PRICE_COLUMNS.items()},
                       "volume": row.get("成交量"), "turnover": row.get("成交额")})


def yahoo_bars(instrument, market, day, segments, until, minutes):
    with yahoo.yahoo_client(True) as client:
        ticker = client.Ticker(instrument)
        frame = ticker.history(start=segments[0][0], end=until, interval=f"{minutes}m",
                               auto_adjust=False, actions=False, prepost=False, raise_errors=True, timeout=12)
        meta = ticker.get_history_metadata()
    if meta.get("exchangeTimezoneName") != ZONES[market] or meta.get("currency") != "USD":
        raise ValueError("Yahoo did not verify the US regular session and USD quote basis")
    for row in ak.rows(frame.reset_index()):
        if not row.get("Close"):
            continue
        start = row["Datetime"].to_pydatetime().astimezone(timezone.utc)
        for left, right in segments:
            if left <= start < right:
                end = min(right, start + timedelta(minutes=minutes))
                if end <= until:
                    yield bar(instrument, market, day, start, minutes, "USD", yahoo.SOURCE,
                              {**{key: row.get(key.title()) for key in PRICE_KEYS}, "volume_unit": "share"}, end=end)
                break


def crypto_bars(instrument, day, segments, until, minutes, base_url):
    base, currency = crypto.pair(instrument)
    start = int(segments[0][0].timestamp())
    stop = int(until.timestamp())
    if base_url:
        rows = crypto.get_json(f"{base_url}/api/v3/klines", {
            "symbol": base + currency, "interval": f"{minutes}m",
            "startTime": start * 1000, "endTime": stop * 1000 - 1, "limit": 1000,
        })
        if not isinstance(rows, list):
            raise ValueError("invalid Binance kline payload")
        source = f"Binance Spot ({base_url.removeprefix('https://')})"
        records = [(row[0] // 1000, row[1:6], row[7], row[8]) for row in rows]
    else:
        pair = "".join("XBT" if code == "BTC" else code for code in (base, currency))
        result = crypto.get_json(f"{crypto.KRAKEN}/OHLC", {"pair": pair, "interval": minutes, "since": start - 1})
        if result["error"]:
            raise ValueError(", ".join(result["error"]))
        rows, = (value for key, value in result["result"].items() if key != "last")
        source = "Kraken Spot"
        records = [(row[0], [*row[1:5], row[6]], None, row[7]) for row in rows[:-1]]
    for seconds, values, turnover, trades in records:
        opening = crypto.instant(seconds)
        if seconds >= start and seconds + minutes * 60 <= stop:
            yield bar(instrument, "CRYPTO", day, opening, minutes, currency, source,
                      {**dict(zip(PRICE_KEYS, values)), "turnover": turnover, "trade_count": trades,
                       "volume_unit": "coin"})


def intervals(segments, minutes, until):
    step = timedelta(minutes=minutes)
    expected = set()
    for left, right in segments:
        point = left
        while point < right:
            end = min(point + step, right)
            if end > until:
                break
            expected.add((point.isoformat(), end.isoformat()))
            point = end
    return expected


def coverage(rows, segments, until, minutes):
    expected = intervals(segments, minutes, until)
    present = {(row["start_at"], row["end_at"]) for row in rows}
    return {"interval_minutes": minutes, "expected": len(expected), "available": len(expected & present),
            "missing": sorted(start for start, end in expected - present),
            "missing_minutes": sum(int((moment(end) - moment(start)).total_seconds() // 60)
                                   for start, end in expected - present)}


def aggregate_bars(rows, segments, until, minutes):
    """Roll up a compatible series without crossing breaks or filling gaps."""
    by_start = {row["start_at"]: row for row in rows}
    for start, end in sorted(intervals(segments, minutes, until)):
        group = []
        cursor = start
        while cursor < end and (row := by_start.get(cursor)) and cursor < row["end_at"] <= end:
            group.append(row)
            cursor = row["end_at"]
        if cursor != end:
            continue
        yield {
            **group[-1], "start_at": start, "end_at": end, "interval_minutes": str(minutes),
            "open": group[0]["open"], "high": max((row["high"] for row in group), key=decimal),
            "low": min((row["low"] for row in group), key=decimal),
            **{field: str(sum(decimal(row[field]) for row in group)) if all(row[field] for row in group) else ""
               for field in ("volume", "turnover", "trade_count")},
        }


def collect_bars(instrument, market, day, segments, until, *, backfill=False):
    best, best_quality, failures = [], None, []
    for minutes in (5, 15, 30) if backfill else (5,):
        if market == "CRYPTO":
            providers = [(host or "Kraken", crypto_bars, (instrument, day, segments, until, minutes, host))
                         for host in (*crypto.BINANCE, None)]
        else:
            provider = yahoo_bars if market == "US" else ak_bars
            providers = [(provider.__name__, provider, (instrument, market, day, segments, until, minutes))]
        for source, fetch, args in providers:
            try:
                records = list(fetch(*args))
                quality = coverage(records, segments, until, minutes)
                if records and (best_quality is None or
                                len(quality["missing"]) * minutes <
                                len(best_quality["missing"]) * best_quality["interval_minutes"]):
                    best, best_quality = records, quality
                if records and (not backfill or not quality["missing"]):
                    return records, quality, failures
                if not records:
                    failures.append({"source": source, "status": "no_data"})
            except Exception as error:
                failures.append({"source": source, "status": "source_error", "error": str(error)})
    return best, best_quality or coverage([], segments, until, 5), failures


def archive_path(home, file_format, instrument, day):
    key = hashlib.sha256(instrument.encode()).hexdigest()[:24]
    return home / "market" / "intraday" / day[:7] / key / f"{day}.{file_format}"


def archive_bars(home, file_format, instrument, day, rows):
    from filelock import FileLock

    path = archive_path(home, file_format, instrument, day)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with FileLock(str(path) + ".lock", timeout=10):
        records = {}
        prior = table_read(path) if path.exists() else []
        for row in [*prior, *rows]:
            records[row["source"], row["interval_minutes"], row["start_at"]] = row
        if rows:
            write_table_atomic(path, BAR_FIELDS, [records[key] for key in sorted(records)])
        return list(records.values())


def history(home, file_format, instrument, day):
    path = archive_path(home, file_format, instrument, day)
    return sorted(table_read(path), key=lambda row: (row["start_at"], row["source"])) if path.is_file() else []


def import_bars(home, file_format, records, overrides, at, venues=None):
    groups = defaultdict(list)
    required = {"instrument", "date", "start_at", "end_at", "interval_minutes", "currency", "source",
                "source_url", "open", "high", "low", "close"}
    for raw in records:
        object_keys(raw, required, {"volume", "volume_unit", "turnover", "trade_count", "unit"})
        instrument = instrument_code(raw["instrument"])
        place = market_for(instrument, venues)
        if place is None:
            raise ValueError("minute bars require a supported instrument")
        day = iso_date(raw["date"])
        window = session(place, date.fromisoformat(day), overrides, venues)
        opening, closing = moment(raw["start_at"]), moment(raw["end_at"])
        minutes = raw["interval_minutes"]
        if type(minutes) is not int or minutes != 1:
            minutes = validate_interval(minutes)
        if not window or closing > at or (opening.isoformat(), closing.isoformat()) not in intervals(
            window["segments"], minutes, at,
        ):
            raise ValueError("imported bar must match a completed regular-session interval")
        unit = raw.get("unit") or (venues or {}).get(place, {}).get("unit")
        if place == "SGE" and (unit not in (None, "gram") or raw["currency"].upper() != "CNY"):
            raise ValueError("SGE Au99.99 must be quoted in CNY per gram")
        row = bar(instrument, place, day, opening, minutes, raw["currency"], raw["source"], raw, end=closing, unit=unit)
        row["source_url"] = source_url(raw["source_url"])
        groups[instrument, day].append(row)
    for (instrument, day), rows in groups.items():
        archive_bars(home, file_format, instrument, day, rows)
    return {"received": len(records), "sessions": len(groups)}
