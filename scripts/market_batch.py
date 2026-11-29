#!/usr/bin/env python3
"""Run one market query across mixed instruments or a local watchlist."""

import argparse

import finance_akshare as ak
import finance_crypto
import finance_portfolio as portfolio
from finance_store import connect
from market_query import add_query_options, archive_config, options, output, parse_fx_pair, query, symbols


def collect(instruments, type_, since, until, *, include_news=False, include_yahoo_news=False, limit=10, use_cache=True):
    instruments = symbols(instruments)
    mainland = [item for item in instruments if ak.mainland(item)]
    reference_fx = [item for item in instruments if parse_fx_pair(item)]
    crypto = [item for item in instruments if item not in reference_fx and finance_crypto.pair(item)] if type_ != "news" else []
    yahoo = [item for item in instruments if item not in mainland and item not in reference_fx and item not in crypto]
    result = {
        "mainland_collection": query("akshare", mainland, type_, since, until, limit=limit,
                                     include_news=include_news),
        "yahoo_collection": query("yfinance", yahoo, type_, since, until, limit=limit,
                                  use_cache=use_cache, include_news=include_news and include_yahoo_news),
    }
    if crypto:
        result["crypto_collection"] = query("crypto", crypto, type_, since, until)
        if include_news and include_yahoo_news:
            news = query("yfinance", [item for item in crypto if not item.startswith("CRYPTO:")],
                         "news", since, until, limit=limit, use_cache=use_cache)
            result["crypto_collection"]["headlines"] = news["headlines"]
            result["crypto_collection"]["errors"].extend(news["errors"])
    if reference_fx and type_ in ("quote", "daily"):
        pairs = sorted({"/".join(parse_fx_pair(item)) for item in reference_fx}) if type_ == "daily" else reference_fx
        result["fx_collection"] = query("fx", pairs, type_, since, until, use_cache=use_cache)
    elif reference_fx:
        result["yahoo_collection"]["skipped_reference_fx"] = reference_fx
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_query_options(parser)
    parser.add_argument("symbols", nargs="*")
    parser.add_argument("--watchlist", action="store_true", help="use the configured holding and watchlist symbols")
    parser.add_argument("--include-news", action="store_true", help="retrieve headlines alongside daily bars")
    args = parser.parse_args()
    requested = symbols(args.symbols + args.instrument)
    if args.watchlist == bool(requested):
        parser.error("provide symbols or use --watchlist")
    if args.include_news and (args.type != "daily" or args.format == "csv"):
        parser.error("--include-news requires daily JSON output")
    try:
        since, until = options(args)
        storage = archive_config(args.data_dir) if args.save or args.watchlist else None
        if args.watchlist:
            with connect(storage[0]) as db:
                requested = [row["instrument"] for row in portfolio.tracked(db)]
        result = collect(requested, args.type, since, until, include_news=args.include_news,
                         include_yahoo_news=args.include_news, limit=args.limit, use_cache=not args.no_cache)
        output(result, args, storage)
    except (ValueError, OSError, ImportError) as error:
        raise SystemExit(str(error)) from error


if __name__ == "__main__":
    main()
