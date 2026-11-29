#!/usr/bin/env python3
"""Fetch a market quote or a daily ExchangeRate-API reference rate."""

import argparse
import json
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import finance_akshare
import finance_crypto
import finance_market
import finance_yahoo
from finance_quote import fetch_fx, fetch_quote, parse_fx_pair
from finance_store import data_home
from finance_yahoo import yahoo_client


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("symbol", help="Yahoo ticker (AAPL, ^GSPC, BTC-USD) or FX pair (USD/ZAR, EURUSD)")
    parser.add_argument("--no-cache", action="store_true", help="use temporary provider state and skip persistent quote caching")
    parser.add_argument("--save", action="store_true", help="archive the latest completed daily bar")
    parser.add_argument("--data-dir", type=Path, default=data_home())
    args = parser.parse_args()
    symbol = args.symbol.strip().upper()
    if not symbol:
        parser.error("symbol is required")
    pair = parse_fx_pair(symbol)
    if args.save and pair:
        parser.error("use market_batch.py with --type daily --save for historical FX")
    if args.save and finance_akshare.mainland(symbol):
        parser.error("--save here is for Yahoo or crypto symbols; use market collect --save for mainland symbols")
    try:
        if args.save:
            home, file_format = finance_market.archive_config(args.data_dir)
            today = datetime.now(timezone.utc).date()
            since, until = (today - timedelta(days=10)).isoformat(), today.isoformat()
        if not pair and finance_crypto.pair(symbol):
            output, = finance_crypto.market_data(symbol)
            if args.save:
                rows = finance_crypto.market_data(symbol, since, until)
        elif args.save:
            with yahoo_client(not args.no_cache) as yf:
                output = asdict(fetch_quote(symbol, use_cache=not args.no_cache, client=yf))
                rows = finance_yahoo.daily_observations(symbol, since, until, client=yf)
        else:
            fetch = fetch_fx if pair else fetch_quote
            output = asdict(fetch(*(pair or (symbol,)), use_cache=not args.no_cache))
        if args.save:
            if not rows:
                raise ValueError(f"No completed session available to archive for {symbol}")
            output["archive"] = {
                **finance_market.ingest(home, rows[-1:], file_format),
                "session": rows[-1]["date"], "source": rows[-1]["source"],
            }
    except Exception as error:
        raise SystemExit(str(error)) from error
    print(json.dumps(output, ensure_ascii=False, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
