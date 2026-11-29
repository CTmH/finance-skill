"""Yahoo daily observations for the interactive and scheduled entry points."""

from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import finance_akshare as ak
from finance_market import market_row

SOURCE = "Yahoo Finance via yfinance (unofficial; best-effort)"
CSV_COLUMNS = {
    "Date": "date", "Open": "open", "High": "high", "Low": "low",
    "Close": "close", "Adj Close": "adj_close", "Volume": "volume",
}


@contextmanager
def yahoo_client(use_cache):
    import yfinance as yf

    if use_cache:
        yield yf
    else:
        with TemporaryDirectory(prefix="finance-yahoo-") as temporary:
            yf.set_tz_cache_location(temporary)
            yield yf


def daily_history(symbol, start, end, *, use_cache=True, metadata=False, client=None):
    with (nullcontext(client) if client is not None else yahoo_client(use_cache)) as yf:
        ticker = yf.Ticker(symbol)
        frame = ticker.history(start=start, end=end, interval="1d", auto_adjust=False,
                               actions=False, raise_errors=True, timeout=15)
        info = ticker.get_history_metadata() if metadata and not frame.empty else {}
    if frame.empty:
        raise RuntimeError(f"No daily data for {symbol} in the requested window")
    frame = frame.rename_axis("Date").reset_index()
    frame["Date"] = frame["Date"].dt.date
    return frame.reindex(columns=list(CSV_COLUMNS)).rename(columns=CSV_COLUMNS), info


def sina_fallback(symbol, yahoo_error, fetch):
    if ak.sina_symbol(symbol) is None:
        raise yahoo_error
    try:
        from yfinance.exceptions import YFRateLimitError
    except ImportError:
        raise yahoo_error from None
    response = getattr(yahoo_error, "response", None)
    if not isinstance(yahoo_error, YFRateLimitError) and getattr(response, "status_code", None) != 429:
        raise yahoo_error
    try:
        return fetch(ak.client())
    except Exception as sina_error:
        raise RuntimeError(f"Yahoo Finance rate limited {symbol}: {yahoo_error}; Sina fallback failed: {sina_error}") from sina_error


def provider_time(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else None
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(value, timezone.utc)
    return None


def completed_today(row_date, metadata, now):
    period = (metadata.get("currentTradingPeriod") or {}).get("regular") or {}
    start = provider_time(period.get("start"))
    end = provider_time(period.get("end"))
    return bool(start and end and start.astimezone(now.tzinfo).date() == row_date and end <= now)


def archive_rows(symbol, frame, metadata, *, now=None):
    currency = metadata.get("currency")
    if not currency:
        raise ValueError("Yahoo did not provide the quote currency")
    currency, scale = {"GBp": ("GBP", "0.01"), "GBX": ("GBP", "0.01"),
                       "ZAc": ("ZAR", "0.01"), "ILA": ("ILS", "0.01")}.get(currency, (currency, "1"))
    if currency != currency.upper():
        raise ValueError(f"unrecognized Yahoo quote currency: {currency}")
    market = metadata.get("exchangeName") or "YAHOO"
    kind = (metadata.get("instrumentType") or metadata.get("quoteType") or "").upper()
    unit = {"EQUITY": "share", "ETF": "share", "MUTUALFUND": "unit", "CRYPTOCURRENCY": "coin",
            "INDEX": "index_point", "FUTURE": "contract"}.get(kind, "unknown")
    zone = ZoneInfo(metadata.get("exchangeTimezoneName") or "UTC")
    now = now.astimezone(zone) if now else datetime.now(zone)
    data = frame.astype(object).where(frame.notna(), None).to_dict("records")
    result = []
    for bar in data:
        session = bar["date"]
        if session > now.date() or session == now.date() and not completed_today(session, metadata, now):
            continue
        if bar["close"] is None:
            continue
        values = {key: Decimal(str(bar[key])) * Decimal(scale) if bar[key] is not None else None
                  for key in ("open", "high", "low", "close")}
        result.append(market_row({
            **values, "instrument": symbol, "date": session.isoformat(), "currency": currency, "unit": unit,
            "market": market if market.isalnum() else "YAHOO", "basis": "raw", "source": SOURCE,
            "volume": bar["volume"],
        }))
    return result


def daily_observations(symbol, since, until, *, use_cache=True, client=None):
    end = (date.fromisoformat(until) + timedelta(days=1)).isoformat()
    try:
        frame, metadata = daily_history(symbol, since, end, use_cache=use_cache, metadata=True, client=client)
    except Exception as error:
        return sina_daily_fallback(symbol, since, until, error)
    return archive_rows(symbol, frame, metadata)


def sina_daily_fallback(symbol, since, until, error):
    observations = sina_fallback(symbol, error, lambda client: ak.sina_daily(client, symbol, since, until))
    if not observations:
        raise RuntimeError(f"Yahoo Finance rate limited {symbol}: {error}; Sina has no completed bars in the requested range") from error
    return observations
