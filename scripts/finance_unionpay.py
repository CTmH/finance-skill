"""Read dated card reference rates from UnionPay International."""

from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from finance_store import decimal, iso_date

QUERY_URL = "https://www.unionpayintl.com/en/rate/"
DATA_URL = "https://www.unionpayintl.com/upload/jfimg/"
SOURCE = "UnionPay International card reference rate"
SETTLEMENT_CURRENCIES = frozenset("AUD CAD CNY EUR GBP HKD HUF JPY MNT MOP NZD SGD THB USD VND".split())


def dated_rate(base, quote, day):
    """Return settlement currency units for one transaction currency unit."""
    if quote not in SETTLEMENT_CURRENCIES:
        return None
    import requests

    url = f"{DATA_URL}{iso_date(day).replace('-', '')}.json"
    response = requests.get(url, headers={"Accept": "application/json", "Referer": QUERY_URL}, timeout=(4, 8))
    if response.status_code == 404:
        return None
    response.raise_for_status()
    rows = response.json(parse_float=Decimal)["exchangeRateJson"]
    if not isinstance(rows, list):
        raise ValueError("invalid UnionPay exchange rate list")
    rates = {decimal(row["rateData"]) for row in rows if (row.get("transCur"), row.get("baseCur")) == (base, quote)}
    if len(rates) > 1:
        raise ValueError("conflicting UnionPay reference rates for the requested pair and date")
    if not rates:
        return None
    rate = rates.pop()
    if rate <= 0:
        raise ValueError("UnionPay reference FX rate must be positive")
    return rate, url


def recent_rate(base, quote):
    if quote not in SETTLEMENT_CURRENCIES:
        return None
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    for offset in range(7):
        day = today - timedelta(days=offset)
        if day.weekday() < 5 and (record := dated_rate(base, quote, day.isoformat())):
            rate, url = record
            return day.isoformat(), rate, url
    return None
