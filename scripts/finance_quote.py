"""Fetch quotes from Yahoo Finance, AKShare, and ExchangeRate-API."""

import json
import math
import re
import time
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote as escape_filename

import finance_akshare
import finance_unionpay
import finance_yahoo
from finance_yahoo import yahoo_client

CACHE_DIR = Path(".cache/market-tracker")
DEFAULT_TTL_SECONDS_STOCKS = 60
DEFAULT_TTL_SECONDS_FX = 12 * 60 * 60
# Explicit BASE/QUOTE also accepts new provider codes before this list is updated.
FX_CODES = frozenset("""
AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BRL
BSD BTN BWP BYN BZD CAD CDF CHF CLF CLP CNH CNY COP CRC CUP CVE CZK DJF DKK DOP
DZD EGP ERN ETB EUR FJD FKP FOK GBP GEL GGP GHS GIP GMD GNF GTQ GYD HKD HNL HRK
HTG HUF IDR ILS IMP INR IQD IRR ISK JEP JMD JOD JPY KES KGS KHR KID KMF KRW KWD
KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK MXN
MYR MZN NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD RUB
RWF SAR SBD SCR SDG SEK SGD SHP SLE SLL SOS SRD SSP STN SYP SZL THB TJS TMT TND
TOP TRY TTD TVD TWD TZS UAH UGX USD UYU UZS VES VND VUV WST XAF XCD XCG XDR XOF
XPF YER ZAR ZMW ZWG ZWL
""".split())


@dataclass
class Quote:
    symbol: str
    kind: str
    price: float
    currency: str | None
    asof_unix: int | None
    source: str
    extra: dict


def _cache_path(key: str) -> Path:
    return CACHE_DIR / f"{escape_filename(key, safe='')}.json"


def _cache_get(key: str, ttl: int) -> dict | None:
    try:
        payload = json.loads(_cache_path(key).read_text(encoding="utf-8"))
        age = time.time() - int(payload.pop("_cached_at"))
        if 0 <= age <= ttl:
            return payload
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    return None


def _cache_set(key: str, data: dict) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    payload = {**data, "_cached_at": int(time.time())}
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=CACHE_DIR, delete=False) as handle:
        temporary_path = Path(handle.name)
        try:
            json.dump(payload, handle, ensure_ascii=False, allow_nan=False)
            handle.close()
            temporary_path.replace(_cache_path(key))
        finally:
            temporary_path.unlink(missing_ok=True)


def parse_fx_pair(symbol: str) -> tuple[str, str] | None:
    compact = "".join(symbol.upper().split())
    explicit = re.fullmatch(r"([A-Z]{3})/([A-Z]{3})", compact)
    if explicit:
        return explicit[1], explicit[2]
    shorthand = re.fullmatch(r"([A-Z]{3})-?([A-Z]{3})", compact)
    if shorthand and shorthand[1] in FX_CODES and shorthand[2] in FX_CODES:
        return shorthand[1], shorthand[2]
    return None


def fetch_fx(base: str, target: str, *, use_cache=True) -> Quote:
    try:
        return exchange_rate_api_quote(base, target, use_cache=use_cache)
    except Exception as primary_error:
        try:
            fallback = finance_unionpay.recent_rate(base, target)
        except Exception as secondary_error:
            raise RuntimeError(f"ExchangeRate-API: {primary_error}; UnionPay: {secondary_error}") from secondary_error
        if fallback is None:
            raise
        day, rate, url = fallback
        return Quote(
            symbol=f"{base}/{target}", kind="fx", price=float(rate), currency=target, asof_unix=None,
            source=finance_unionpay.SOURCE,
            extra={"base": base, "quote": target, "price_date": day, "price_type": "card_reference",
                   "source_url": url},
        )


def exchange_rate_api_quote(base: str, target: str, *, use_cache: bool) -> Quote:
    # Rates for one base currency share a provider response and cache window.
    cache_key = f"fx_table_{base}"
    data = _cache_get(cache_key, DEFAULT_TTL_SECONDS_FX) if use_cache else None
    if data is None or time.time() >= (data.get("time_next_update_unix") or math.inf):
        import requests

        response = requests.get(f"https://open.er-api.com/v6/latest/{base}", timeout=20)
        response.raise_for_status()
        data = response.json()
        if data.get("result") != "success":
            raise RuntimeError(f"FX provider error: {data.get('error-type', 'unknown error')}")
        if use_cache:
            _cache_set(cache_key, data)

    rates = data["rates"]
    if target not in rates:
        raise RuntimeError(f"FX pair not supported by provider: {base}/{target}")
    rate = float(rates[target])
    if not math.isfinite(rate) or rate <= 0:
        raise RuntimeError(f"Invalid FX rate from provider: {base}/{target}")
    return Quote(
        symbol=f"{base}/{target}", kind="fx", price=rate, currency=target,
        asof_unix=data.get("time_last_update_unix"),
        source="ExchangeRate-API Open Access (open.er-api.com)",
        extra={
            "base": base,
            "quote": target,
            "time_last_update_utc": data.get("time_last_update_utc"),
            "time_next_update_utc": data.get("time_next_update_utc"),
            "attribution_required": True,
            "provider": "https://www.exchangerate-api.com/",
            "documentation": "https://www.exchangerate-api.com/docs/free",
        },
    )


def quote_from_bars(symbol, bars) -> Quote:
    if not bars:
        raise RuntimeError(f"AKShare returned no daily data for {symbol}")
    latest = bars[-1]
    close = float(latest["close"])
    previous = float(bars[-2]["close"]) if len(bars) > 1 else None
    return Quote(
        symbol, "stock", close, latest["currency"], None, latest["source"],
        {"exchange": latest["market"], "price_date": latest["date"], "price_type": "daily_bar_close",
         "unit": latest["unit"], "change_pct": (close / previous - 1) * 100 if previous and previous > 0 else None},
    )


def fetch_sina_quote(symbol, client) -> Quote:
    return quote_from_bars(symbol, finance_akshare.sina_daily(client, symbol))


def fetch_quote(symbol: str, *, use_cache=True, client=None) -> Quote:
    if finance_akshare.mainland(symbol):
        since, until = finance_akshare.window()
        ak = client if client is not None else finance_akshare.client()
        return quote_from_bars(symbol, finance_akshare.daily(ak, symbol, since, until))
    cache_key = f"market_{symbol}"
    cached = _cache_get(cache_key, DEFAULT_TTL_SECONDS_STOCKS) if use_cache else None
    if cached is not None:
        return Quote(**cached)

    try:
        with (nullcontext(client) if client is not None else yahoo_client(use_cache)) as yf:
            ticker = yf.Ticker(symbol)
            history = ticker.history(period="5d", interval="1d", auto_adjust=False, actions=False, raise_errors=True)
            metadata = ticker.get_history_metadata()
    except Exception as error:
        try:
            return finance_yahoo.sina_fallback(symbol, error, lambda ak: fetch_sina_quote(symbol, ak))
        except Exception as provider_error:
            raise RuntimeError(f"Could not fetch quote for {symbol}: {provider_error}") from provider_error

    closes = history["Close"].dropna()
    closes = closes[closes.map(math.isfinite)]
    market_price = metadata.get("regularMarketPrice")
    market_time = metadata.get("regularMarketTime")
    asof = None
    change_pct = None
    if market_price is not None and math.isfinite(market_price):
        price = float(market_price)
        price_type = "regular_market"
        # yfinance may expose the provider timestamp as seconds or a localized timestamp.
        if isinstance(market_time, datetime):
            market_time = market_time.timestamp()
        price_date = None
        if market_time:
            asof = int(market_time)
            price_date = datetime.fromtimestamp(asof, tz=closes.index.tz or timezone.utc).date()
    elif not closes.empty:
        price = float(closes.iloc[-1])
        price_type = "daily_bar_close"
        price_date = closes.index[-1].date()
    else:
        raise RuntimeError(f"Could not resolve price for symbol: {symbol}")

    if len(closes) >= 2 and price_date == closes.index[-1].date():
        previous_close = float(closes.iloc[-2])
        if previous_close > 0:
            change_pct = (price / previous_close - 1) * 100

    quote = Quote(
        symbol=symbol, kind="stock", price=price, currency=metadata.get("currency"), asof_unix=asof,
        source=finance_yahoo.SOURCE,
        extra={
            "exchange": metadata.get("fullExchangeName") or metadata.get("exchangeName"),
            "timezone": metadata.get("exchangeTimezoneName"),
            "price_type": price_type,
            "price_date": price_date.isoformat() if price_date else None,
            "change_pct": change_pct,
        },
    )
    if use_cache:
        _cache_set(cache_key, asdict(quote))
    return quote
