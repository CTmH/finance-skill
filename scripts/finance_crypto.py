"""Read public spot prices and UTC daily observations from crypto data providers."""

import os
import re
from datetime import date, datetime, time, timedelta, timezone

from finance_market import market_row
from finance_store import decimal

BINANCE = ("https://api.binance.com", "https://data-api.binance.vision")
KRAKEN = "https://api.kraken.com/0/public"
COINGECKO = "https://api.coingecko.com/api/v3"
DAY_SECONDS = 86_400
QUOTE_CODES = frozenset("USD EUR GBP JPY CNY HKD SGD AUD CAD CHF BRL TRY USDT USDC FDUSD DAI BTC ETH".split())
COIN_IDS = {
    "BTC": "bitcoin", "ETH": "ethereum", "SOL": "solana", "BNB": "binancecoin",
    "XRP": "ripple", "DOGE": "dogecoin", "ADA": "cardano", "LTC": "litecoin",
    "AVAX": "avalanche-2", "LINK": "chainlink", "DOT": "polkadot",
    "USDT": "tether", "USDC": "usd-coin",
}


def pair(instrument):
    prefix, _, symbol = instrument.strip().upper().rpartition(":")
    match = re.fullmatch(r"([A-Z0-9]{2,15})-([A-Z][A-Z0-9]{2,9})", symbol)
    if match and (prefix == "CRYPTO" or not prefix and match[2] in QUOTE_CODES):
        return match[1], match[2]
    return None


def get_json(url, params, **kwargs):
    import requests

    response = requests.get(url, params=params, timeout=(4, 8), **kwargs)
    response.raise_for_status()
    return response.json()


def midnight(day):
    return int(datetime.combine(day, time.min, timezone.utc).timestamp())


def instant(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc)


def binance_data(host, base, currency, start, end):
    params = {"symbol": base + currency}
    if start is None:
        trade, = get_json(f"{host}/api/v3/trades", {**params, "limit": 1})
        return trade["price"], trade["time"] // 1000

    step = DAY_SECONDS * 1000
    cursor, stop = midnight(start) * 1000, midnight(end) * 1000
    bars = []
    while cursor < stop:
        page = get_json(f"{host}/api/v3/klines", {
            **params, "interval": "1d", "startTime": cursor, "endTime": stop - 1, "limit": 1000,
        })
        if not isinstance(page, list):
            raise ValueError("invalid Binance kline response")
        bars.extend((row[0] // 1000, row[1:6]) for row in page)
        if len(page) < 1000:
            break
        next_cursor = page[-1][0] + step
        if next_cursor <= cursor:
            raise ValueError("Binance kline pagination did not advance")
        cursor = next_cursor
    return bars


def kraken_data(base, currency, start, end):
    pair_code = "".join("XBT" if code == "BTC" else code for code in (base, currency))
    params = {"pair": pair_code}
    if start is None:
        payload = get_json(f"{KRAKEN}/Ticker", params)
    else:
        payload = get_json(f"{KRAKEN}/OHLC", {**params, "interval": 1440, "since": midnight(start) - 1})
    if payload["error"]:
        raise ValueError(", ".join(payload["error"]))
    data, = (value for key, value in payload["result"].items() if key != "last")
    if start is None:
        return data["c"][0], None
    return [(row[0], [*row[1:5], row[6]]) for row in data[:-1]]


def coingecko_data(base, currency, start, end):
    coin_id = COIN_IDS.get(base)
    if coin_id is None:
        raise ValueError(f"no CoinGecko ID mapping for {base}")
    currency = currency.lower()
    key = os.environ.get("COINGECKO_DEMO_API_KEY")
    headers = {"x-cg-demo-api-key": key} if key else {}
    if start is None:
        data = get_json(f"{COINGECKO}/simple/price", {
            "ids": coin_id, "vs_currencies": currency, "include_last_updated_at": "true",
        }, headers=headers)[coin_id]
        return data[currency], data.get("last_updated_at")
    earliest = datetime.now(timezone.utc).date() - timedelta(days=364)
    start = max(start, earliest)
    if start >= end:
        return []
    # Each midnight sample is a reference observation at the end of the preceding UTC day.
    data = get_json(f"{COINGECKO}/coins/{coin_id}/market_chart/range", {
        "vs_currency": currency, "from": midnight(start) + 1, "to": midnight(end) + 1,
        "interval": "daily",
    }, headers=headers)["prices"]
    return [(ms // 1000 - DAY_SECONDS, [None, None, None, price, None])
            for ms, price in data if ms % (DAY_SECONDS * 1000) == 0]


def market_data(instrument, since=None, until=None):
    parsed_pair = pair(instrument)
    if parsed_pair is None:
        raise ValueError(f"invalid crypto pair: {instrument}")
    base, currency = parsed_pair
    start = date.fromisoformat(since) if since is not None else None
    end = min(date.fromisoformat(until) + timedelta(days=1), datetime.now(timezone.utc).date()) if start else None
    if start and start >= end:
        return []
    providers = [
        (f"Binance Spot ({host.removeprefix('https://')})", "BINANCE", host, binance_data)
        for host in BINANCE
    ] + [
        ("Kraken Spot", "KRAKEN", None, kraken_data),
        ("CoinGecko", "COINGECKO", None, coingecko_data),
    ]
    errors = []
    for source, market, host, fetch in providers:
        try:
            args = (base, currency, start, end)
            data = fetch(host, *args) if host else fetch(*args)
            reference = market == "COINGECKO"
            if start is None:
                price, asof = data
                if decimal(price) <= 0:
                    raise ValueError("invalid price")
                return [{
                    "symbol": instrument, "kind": "crypto", "price": float(price), "currency": currency,
                    "asof_unix": asof, "source": source,
                    "extra": {"market": market, "unit": "coin",
                              "price_type": "aggregate_reference" if reference else "last_trade"},
                }]
            records = {}
            for seconds, values in data:
                day = instant(seconds).date()
                if start <= day < end:
                    opening, high, low, close, volume = values
                    if decimal(close) <= 0:
                        raise ValueError("invalid closing price")
                    records[day] = market_row({
                        "instrument": instrument, "market": market, "date": day.isoformat(),
                        "currency": currency, "unit": "coin", "source": source,
                        "basis": "reference" if reference else "raw",
                        "open": opening, "high": high, "low": low, "close": close, "volume": volume,
                        "volume_unit": "coin" if volume is not None else None,
                        "observed_at": instant(seconds + DAY_SECONDS).isoformat() if reference else None,
                    })
            if records:
                return [records[day] for day in sorted(records)]
            raise ValueError("no completed observations in the requested range")
        except Exception as error:
            errors.append(f"{source}: {error}")
    raise RuntimeError(f"No crypto prices for {instrument} ({' | '.join(errors)})")
