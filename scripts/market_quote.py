#!/usr/bin/env python3
"""Fetch a market quote or a daily ExchangeRate-API reference rate."""

import argparse
import json
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import finance_akshare
import finance_market
import finance_yahoo
from finance_quote import fetch_fx, fetch_quote, parse_fx_pair
from finance_store import data_home
from finance_yahoo import yahoo_client


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("symbol", help="Yahoo ticker (AAPL, ^GSPC, BTC-USD) or FX pair (USD/ZAR, EURUSD)")
    parser.add_argument("--no-cache", action="store_true", help="use temporary provider state and skip persistent quote caching")
    parser.add_argument("--save", action="store_true", help="archive the latest completed Yahoo daily bar")
    parser.add_argument("--data-dir", type=Path, default=data_home())
    args = parser.parse_args()
    symbol = args.symbol.strip().upper()
    if not symbol:
        parser.error("symbol is required")
    pair = parse_fx_pair(symbol)
    if args.save and (pair or finance_akshare.mainland(symbol)):
        parser.error("--save here is for Yahoo Finance symbols; use market collect --save for mainland symbols")
    try:
        if args.save:
            home, file_format = finance_market.archive_config(args.data_dir)
            with yahoo_client(not args.no_cache) as yf:
                output = asdict(fetch_quote(symbol, use_cache=not args.no_cache, client=yf))
                today = datetime.now(timezone.utc).date()
                rows = finance_yahoo.daily_observations(symbol, (today - timedelta(days=10)).isoformat(),
                                                       today.isoformat(), client=yf)
            if not rows:
                raise ValueError(f"No completed Yahoo session available to archive for {symbol}")
            output["archive"] = {**finance_market.ingest(home, rows[-1:], file_format), "session": rows[-1]["date"]}
        else:
            fetch = fetch_fx if pair else fetch_quote
            output = asdict(fetch(*(pair or (symbol,)), use_cache=not args.no_cache))
    except Exception as error:
        raise SystemExit(str(error)) from error
    print(json.dumps(output, ensure_ascii=False, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
