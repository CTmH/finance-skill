"""Common read-only query options and provider operations."""

import argparse
import csv
import json
import sys
from dataclasses import asdict
from datetime import date, datetime, timedelta
from pathlib import Path

import finance_akshare as ak
import finance_crypto
import finance_fx_history
import finance_yahoo as yf
from finance_market import FIELDS, archive_config, ingest
from finance_quote import fetch_fx, fetch_quote, fetch_sina_quote, parse_fx_pair
from finance_reports import source_url
from finance_store import data_home, iso_date, timestamp


def add_query_options(parser):
    parser.add_argument("--type", choices=("daily", "quote", "news"), default="daily")
    parser.add_argument("--instrument", action="append", default=[], metavar="SYMBOL")
    parser.add_argument("--since", metavar="YYYY-MM-DD")
    parser.add_argument("--until", metavar="YYYY-MM-DD")
    parser.add_argument("--days", type=int, help="rolling calendar window including the end date")
    parser.add_argument("--limit", type=int, default=10, help="maximum headlines per symbol")
    parser.add_argument("--format", choices=("json", "csv"), default="json", help="CSV is for daily bars")
    parser.add_argument("--no-cache", action="store_true", help="use temporary Yahoo provider state")
    parser.add_argument("--save", action="store_true", help="archive completed daily bars")
    parser.add_argument("--data-dir", type=Path, default=data_home())


def query_window(since=None, until=None, days=None):
    if since is not None and days is not None:
        raise ValueError("--since and --days are mutually exclusive")
    if days is not None:
        if days <= 0:
            raise ValueError("--days must be positive")
        end = date.fromisoformat(iso_date(until)) if until else ak.local_date()
        since = (end - timedelta(days=days - 1)).isoformat()
        until = end.isoformat()
    return ak.window(since, until)


def options(args):
    if args.limit <= 0:
        raise ValueError("--limit must be positive")
    if args.type == "quote" and any(value is not None for value in (args.since, args.until, args.days)):
        raise ValueError("date ranges apply to daily bars and news; quotes are the latest available")
    if args.type != "daily" and (args.save or args.format == "csv"):
        raise ValueError("--save and CSV output are available for daily bars only")
    if args.type == "quote":
        return None, None
    return query_window(args.since, args.until, args.days)


def symbols(values):
    return sorted({value.strip().upper() for value in values if value.strip()})


def query_result():
    return {key: [] for key in ("results", "errors", "observations", "quotes", "headlines")}


def yahoo_news(client, instrument, since, until, limit):
    results = {}
    for row in client.Ticker(instrument).get_news(count=limit):
        content = row.get("content") or {}
        raw_time = content.get("pubDate")
        url = (content.get("canonicalUrl") or {}).get("url") or (content.get("clickThroughUrl") or {}).get("url")
        if not (raw_time and url and content.get("title")):
            continue
        published = timestamp(raw_time)
        if not since <= published[:10] <= until:
            continue
        url = source_url(url)
        results[url] = {
            "instrument": instrument, "title": content["title"], "published_at": published, "url": url,
            "publisher": (content.get("provider") or {}).get("displayName"), "source": "Yahoo Finance news via yfinance",
        }
    return sorted(results.values(), key=lambda item: item["published_at"], reverse=True)


def records(provider, instrument, type_, since, until, client, limit, use_cache):
    if provider == "fx":
        pair = parse_fx_pair(instrument)
        if type_ == "daily":
            return finance_fx_history.historical(*pair, since, until)
        return [asdict(fetch_fx(*pair, use_cache=use_cache))]
    if provider == "crypto":
        return finance_crypto.market_data(instrument, since, until)
    if provider == "akshare" and ak.sina_symbol(instrument) and not parse_fx_pair(instrument):
        if type_ == "quote":
            return [asdict(fetch_sina_quote(instrument, client))]
        if type_ == "daily":
            return ak.sina_daily(client, instrument, since, until)
        raise ValueError("AKShare headlines here are available for mainland stocks")
    if type_ == "quote":
        return [asdict(fetch_quote(instrument, use_cache=use_cache, client=client))]
    if provider == "akshare":
        if type_ == "daily":
            return ak.daily(client, instrument, since, until)
        return ak.news(client, instrument, since, until, limit=limit)
    if type_ == "daily":
        return yf.daily_observations(instrument, since, until, client=client)
    return yahoo_news(client, instrument, since, until, limit)


def query(provider, instruments, type_, since, until, *, limit=10, use_cache=True, include_news=False, client=None):
    result = query_result()
    instruments = symbols(instruments)
    if not instruments:
        return result

    if client is None and provider in ("akshare", "yfinance"):
        try:
            if provider == "akshare":
                with_client = ak.client()
                return query(provider, instruments, type_, since, until, limit=limit,
                             use_cache=use_cache, include_news=include_news, client=with_client)
            with yf.yahoo_client(use_cache) as with_client:
                return query(provider, instruments, type_, since, until, limit=limit,
                             use_cache=use_cache, include_news=include_news, client=with_client)
        except Exception as error:
            result["errors"] = [{"instrument": item, "stage": type_, "error": str(error)} for item in instruments]
            return result

    target = {"daily": "observations", "quote": "quotes", "news": "headlines"}[type_]
    for instrument in instruments:
        try:
            if provider == "akshare" and (not ak.sina_symbol(instrument) or parse_fx_pair(instrument)):
                ak.route(instrument)
            if provider == "yfinance" and (ak.mainland(instrument) or parse_fx_pair(instrument)):
                raise ValueError("use a Yahoo ticker such as AAPL, BTC-USD, or 600000.SS")
            collected = records(provider, instrument, type_, since, until, client, limit, use_cache)
            result[target].extend(collected)
            summary = {"instrument": instrument, "rows": len(collected)}
            if type_ == "daily":
                summary["latest_session"] = collected[-1]["date"] if collected else None
                if provider in ("crypto", "fx"):
                    summary["first_session"] = collected[0]["date"] if collected else None
            if type_ in ("daily", "quote") and collected:
                summary["source"] = collected[-1]["source"]
            result["results"].append(summary)
        except Exception as error:
            result["errors"].append({"instrument": instrument, "stage": type_, "error": str(error)})
        if include_news and (provider == "yfinance" or provider == "akshare" and ak.mainland(instrument)):
            try:
                if provider == "yfinance" or ak.route(instrument)[0] == "stock":
                    result["headlines"].extend(records(provider, instrument, "news", since, until,
                                                        client, limit, use_cache))
            except Exception as error:
                result["errors"].append({"instrument": instrument, "stage": "news", "error": str(error)})
    return result


def output(result, args, storage=None):
    parts = [result] if "observations" in result else [
        value for value in result.values() if isinstance(value, dict) and "observations" in value
    ]
    observations = [row for part in parts for row in part["observations"]]
    errors = [error for part in parts for error in part["errors"]]
    if args.save and observations:
        home, file_format = storage
        result["archive"] = ingest(home, observations, file_format)
    if args.format == "csv":
        writer = csv.DictWriter(sys.stdout, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(observations)
        if errors:
            print(json.dumps({"errors": errors}, ensure_ascii=False), file=sys.stderr)
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    if errors and all(not part["results"] for part in parts):
        raise SystemExit(1)


def main(provider):
    parser = argparse.ArgumentParser(description=f"Query public market data directly using {provider}.")
    add_query_options(parser)
    parser.add_argument("symbols", nargs="*")
    args = parser.parse_args()
    instruments = symbols(args.symbols + args.instrument)
    if not instruments:
        parser.error("provide at least one symbol or --instrument")
    try:
        since, until = options(args)
        storage = archive_config(args.data_dir) if args.save else None
        result = query(provider, instruments, args.type, since, until,
                       limit=args.limit, use_cache=not args.no_cache)
        output(result, args, storage)
    except (ValueError, OSError, ImportError) as error:
        raise SystemExit(str(error)) from error
