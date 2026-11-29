#!/usr/bin/env python3
"""Fetch daily historical prices as CSV."""

import argparse
import csv
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import finance_akshare
import finance_crypto
import finance_market
import finance_yahoo
from finance_quote import parse_fx_pair
from finance_store import data_home


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("symbol", help="Yahoo ticker (AAPL, ^GSPC, BTC-USD)")
    parser.add_argument("--days", type=int, default=30, help="calendar days to request, excluding today (Shanghai for mainland data, UTC otherwise)")
    parser.add_argument("--no-cache", action="store_true", help="use temporary provider state")
    parser.add_argument("--save", action="store_true", help="archive completed daily bars")
    parser.add_argument("--data-dir", type=Path, default=data_home())
    args = parser.parse_args()
    symbol = args.symbol.strip().upper()
    if not symbol or args.days <= 0:
        parser.error("a symbol and a positive --days are required")
    if parse_fx_pair(symbol):
        raise SystemExit(
            "Historical FX is unavailable from the no-key ExchangeRate-API endpoint. "
            "Use market_quote.py for the current daily reference rate."
        )
    if finance_akshare.mainland(symbol):
        if args.save:
            parser.error("use finance.py market collect --save to archive mainland daily bars")
        end = finance_akshare.local_date()
        start = end - timedelta(days=args.days)
        result = finance_akshare.collect([symbol], start.isoformat(), (end - timedelta(days=1)).isoformat())
        if not result["observations"]:
            message = result["errors"][0]["error"] if result["errors"] else "no daily data"
            raise SystemExit(f"AKShare history failed for {symbol}: {message}")
        writer = csv.DictWriter(sys.stdout, fieldnames=list(finance_yahoo.CSV_COLUMNS.values()), extrasaction="ignore")
        writer.writeheader()
        writer.writerows(result["observations"])
        return
    try:
        if args.save:
            home, file_format = finance_market.archive_config(args.data_dir)
        end = datetime.now(timezone.utc).date()
        start = end - timedelta(days=args.days)
        last_complete = (end - timedelta(days=1)).isoformat()
        if finance_crypto.pair(symbol):
            observations = finance_crypto.market_data(symbol, start.isoformat(), last_complete)
            history = None
        else:
            try:
                history, metadata = finance_yahoo.daily_history(symbol, start.isoformat(), end.isoformat(),
                                                                use_cache=not args.no_cache, metadata=args.save)
            except Exception as error:
                observations = finance_yahoo.sina_daily_fallback(symbol, start.isoformat(), last_complete, error)
                history = None
        if history is None:
            if args.save:
                finance_market.ingest(home, observations, file_format)
            print(f"Source: {observations[-1]['source']}", file=sys.stderr)
            writer = csv.DictWriter(sys.stdout, fieldnames=list(finance_yahoo.CSV_COLUMNS.values()), extrasaction="ignore")
            writer.writeheader()
            writer.writerows(observations)
            return
        if args.save:
            observations = finance_yahoo.archive_rows(symbol, history, metadata)
            if not observations:
                raise ValueError(f"No completed Yahoo sessions available to archive for {symbol}")
            finance_market.ingest(home, observations, file_format)
    except Exception as error:
        raise SystemExit(f"History failed for {symbol}: {error}") from error
    history.to_csv(sys.stdout, index=False)


if __name__ == "__main__":
    main()
