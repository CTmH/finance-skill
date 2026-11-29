"""Dated reference exchange rates for the daily market archive."""

import csv
from datetime import date, timedelta
from io import StringIO
from urllib.parse import urlencode

import finance_unionpay
from finance_market import market_row
from finance_store import decimal

CFETS_URL = "https://www.safe.gov.cn/AppStructured/hlw/RMBQuery.do"
CFETS_SOURCE = "CFETS central parity via SAFE"
ECB_URL = "https://data-api.ecb.europa.eu/service/data/EXR/"
ECB_SOURCE = "ECB euro foreign exchange reference rates"
ECB_CROSS_SOURCE = "ECB same-date EUR cross"
UNIONPAY_MAX_DATES = 31


def weekdays(since, until):
    first, last = date.fromisoformat(since), date.fromisoformat(until)
    return {(first + timedelta(days=offset)).isoformat() for offset in range((last - first).days + 1)
            if (first + timedelta(days=offset)).weekday() < 5}


def observation(base, quote, day, rate, source, url):
    if decimal(rate) <= 0:
        raise ValueError("reference FX rate must be positive")
    return market_row({
        "instrument": f"{base}/{quote}", "market": "FX", "date": day, "currency": quote,
        "basis": "reference", "unit": "quote_per_base", "close": rate,
        "source": source, "source_url": url,
    })


def cfets_hkd_cny(since, until):
    """SAFE republishes CFETS parity in CNY per 100 HKD."""
    import pandas
    import requests

    start, end = date.fromisoformat(since), date.fromisoformat(until)
    records = {}
    while start <= end:
        stop = min(start + timedelta(days=365), end)
        params = {"startDate": start.isoformat(), "endDate": stop.isoformat(), "queryYN": "true"}
        response = requests.get(CFETS_URL, params=params, timeout=(5, 12))
        response.raise_for_status()
        tables = pandas.read_html(StringIO(response.content.decode("utf-8")), match="港元", header=0,
                                  converters={"日期": str, "港元": str}, keep_default_na=False)
        table = next((table for table in tables if {"日期", "港元"} <= set(table.columns)), None)
        if table is None:
            raise ValueError("SAFE central parity table is missing the date or HKD column")
        source_url = f"{CFETS_URL}?{urlencode(params)}"
        for day, value in table[["日期", "港元"]].itertuples(index=False, name=None):
            if params["startDate"] <= day <= params["endDate"] and value not in ("", "-", "--"):
                records[day] = observation("HKD", "CNY", day, decimal(value) / 100, CFETS_SOURCE, source_url)
        start = stop + timedelta(days=1)
    return records


def ecb_rates(base, quote, since, until):
    import requests

    currencies = sorted({base, quote} - {"EUR"})
    if not currencies:
        return {}
    url = f"{ECB_URL}D.{'+'.join(currencies)}.EUR.SP00.A"
    params = {"startPeriod": since, "endPeriod": until, "format": "csvdata"}
    response = requests.get(url, params=params, timeout=(5, 12))
    if response.status_code == 404:
        return {}
    response.raise_for_status()
    rows = csv.DictReader(StringIO(response.content.decode("utf-8-sig")))
    if not {"CURRENCY", "CURRENCY_DENOM", "TIME_PERIOD", "OBS_VALUE"} <= set(rows.fieldnames or []):
        raise ValueError("ECB response is missing reference-rate columns")
    legs = {}
    for row in rows:
        day, code, value = row["TIME_PERIOD"], row["CURRENCY"], row["OBS_VALUE"]
        if since <= day <= until and code in currencies and row["CURRENCY_DENOM"] == "EUR" and value:
            rate = decimal(value)
            if rate <= 0:
                raise ValueError("ECB reference FX rate must be positive")
            daily = legs.setdefault(day, {"EUR": decimal(1)})
            if code in daily and daily[code] != rate:
                raise ValueError(f"conflicting ECB observations for {code} on {day}")
            daily[code] = rate
    source = ECB_SOURCE if "EUR" in (base, quote) else ECB_CROSS_SOURCE
    source_url = f"{url}?{urlencode(params)}"
    return {day: observation(base, quote, day, rates[quote] / rates[base], source, source_url)
            for day, rates in legs.items() if base in rates and quote in rates}


def historical(base, quote, since, until):
    requested = weekdays(since, until)
    if not requested or base == quote:
        return []
    records = {}
    failures = []
    if (base, quote) == ("HKD", "CNY"):
        try:
            records = cfets_hkd_cny(since, until)
        except Exception as error:
            failures.append(f"{CFETS_SOURCE}: {error}")
    if requested - records.keys():
        try:
            records = ecb_rates(base, quote, since, until) | records
        except Exception as error:
            failures.append(f"{ECB_SOURCE}: {error}")
    if quote in finance_unionpay.SETTLEMENT_CURRENCIES:
        missing = sorted(requested - records.keys(), reverse=True)
        try:
            for day in missing[:UNIONPAY_MAX_DATES]:
                if record := finance_unionpay.dated_rate(base, quote, day):
                    rate, url = record
                    records[day] = observation(base, quote, day, rate, finance_unionpay.SOURCE, url)
        except Exception as error:
            failures.append(f"{finance_unionpay.SOURCE}: {error}")
    if not records and failures:
        raise RuntimeError("Historical FX unavailable. " + " | ".join(failures))
    return [records[day] for day in sorted(records)]
