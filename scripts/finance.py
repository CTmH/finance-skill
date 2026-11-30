#!/usr/bin/env python3
"""Harness-neutral entry point for the personal finance Skill."""

import argparse
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import finance_akshare as cn_market
import finance_events
import finance_intraday
import finance_market as market
import finance_monitor as monitor
import finance_portfolio as portfolio
import finance_reports as reports
import finance_sessions
import market_batch
from finance_store import FORMATS, MODES, connect, data_home, initialize, iso_date, language, object_keys, read_json, settings
from market_query import parse_fx_pair, query_window, symbols


def parser():
    main = argparse.ArgumentParser(description=__doc__)
    main.add_argument("--data-dir", type=Path, default=data_home())
    commands = main.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    init = commands.add_parser("init")
    init.add_argument("--language", required=True)
    init.add_argument("--market-format", choices=FORMATS, default="csv")
    init.add_argument("--confirm", action="store_true", required=True)
    mode = commands.add_parser("mode")
    mode.add_argument("value", choices=MODES)
    mode.add_argument("--history", choices=("retain", "delete"))
    mode.add_argument("--keep-symbols", action="store_true")
    mode.add_argument("--approximate-input")
    mode.add_argument("--confirm", action="store_true")
    lang = commands.add_parser("language")
    lang.add_argument("value")
    lang.add_argument("--confirm", action="store_true", required=True)
    track = commands.add_parser("track")
    track.add_argument("action", choices=("list", "add", "remove", "import-legacy"))
    track.add_argument("instrument", nargs="?")
    track.add_argument("--role", choices=("holding", "watchlist"), default="watchlist")
    track.add_argument("--input")
    track.add_argument("--confirm", action="store_true")
    commands.add_parser("presets")
    profile = commands.add_parser("profile")
    profile.add_argument("--input")
    profile.add_argument("--history", action="store_true")
    profile.add_argument("--confirm", action="store_true")
    approx = commands.add_parser("approximate")
    approx.add_argument("--input", required=True)
    approx.add_argument("--confirm", action="store_true")
    ledger = commands.add_parser("ledger")
    ledger.add_argument("action", choices=("import", "export"))
    ledger.add_argument("kind", choices=("accounts", "opening", "events"))
    ledger.add_argument("--input", required=True, help="input file or explicit export destination")
    ledger.add_argument("--confirm", action="store_true")
    for name in ("portfolio", "scheduled"):
        task = commands.add_parser(name)
        task.add_argument("--as-of", required=True)
        task.add_argument("--valuation")
        if name == "scheduled":
            task.add_argument("--collect", action="store_true", help="archive tracked mainland and Yahoo daily bars and retrieve mainland headlines")
            task.add_argument("--instrument", action="append", default=[], help="override the tracked symbols for this run")
            task.add_argument("--days", type=int, help="collection window including --as-of")
            task.add_argument("--no-news", action="store_true", help="skip mainland headlines")
    group = commands.add_parser("market").add_subparsers(dest="action", required=True)
    ingest = group.add_parser("ingest")
    ingest.add_argument("--input", required=True)
    collect = group.add_parser("collect", help="fetch mainland daily data directly with AKShare")
    collect.add_argument("--instrument", action="append", required=True)
    collect.add_argument("--save", action="store_true")
    headlines = group.add_parser("news", help="fetch mainland equity headlines directly with AKShare")
    headlines.add_argument("--instrument", required=True)
    for request in (collect, headlines):
        request.add_argument("--since")
        request.add_argument("--until")
    history = group.add_parser("history")
    for choice in ("instrument", "since", "until"):
        history.add_argument("--" + choice)
    history.add_argument("--limit", type=int, choices=range(1, 1001), default=100)

    group = commands.add_parser("report").add_subparsers(dest="action", required=True)
    ingest = group.add_parser("ingest")
    ingest.add_argument("--input", required=True)
    search = group.add_parser("search")
    search.add_argument("--query", default="")
    for choice in ("kind", "region", "issuer", "entity", "industry", "instrument", "tag", "content-language", "since", "until"):
        search.add_argument("--" + choice)
    search.add_argument("--limit", type=int, choices=range(1, 51), default=5)
    get = group.add_parser("get")
    get.add_argument("id", type=int)
    get.add_argument("--section", type=int)
    alias = group.add_parser("alias")
    alias.add_argument("field")
    alias.add_argument("id")
    alias.add_argument("value")
    for sub in (ingest, search, get, alias):
        sub.add_argument("--private", action="store_true")

    add_monitor_commands(commands)
    return main


def add_monitor_commands(commands):
    jobs = commands.add_parser("monitor").add_subparsers(dest="action", required=True)
    trading = jobs.add_parser("trading")
    trading.add_argument("market")
    trading.add_argument("--session-date", type=iso_date)
    trading.add_argument("--cron-expr")
    trading.add_argument("--cron-timezone")
    jobs.add_parser("research")
    jobs.add_parser("config")
    for name in ("configure", "calendar-import"):
        job = jobs.add_parser(name)
        job.add_argument("--input", required=True)
        job.add_argument("--confirm", action="store_true")
    for name in ("collect", "finish"):
        job = jobs.add_parser(name)
        job.add_argument("--task", required=True)
        if name == "finish":
            job.add_argument("--input", required=True)
    bars = jobs.add_parser("bars")
    bars.add_argument("--instrument", required=True)
    bars.add_argument("--date", required=True)
    jobs.add_parser("ingest-bars").add_argument("--input", required=True)
    decision = jobs.add_parser("decide")
    decision.add_argument("--evaluation", required=True)
    decision.add_argument("--input", required=True)
    alerts = jobs.add_parser("alerts")
    alerts.add_argument("scope", nargs="?", choices=("trading", "research"))
    alerts.add_argument("market", nargs="?")
    alerts.add_argument("--session-date", type=iso_date)
    jobs.add_parser("ack").add_argument("--id", required=True)

    strategies = commands.add_parser("strategy").add_subparsers(dest="action", required=True)
    for name in ("show", "set", "disable"):
        item = strategies.add_parser(name)
        item.add_argument("instrument")
        if name != "show":
            item.add_argument("--confirm", action="store_true")
        if name == "show":
            item.add_argument("--history", action="store_true")
        if name == "set":
            item.add_argument("--input", required=True)

    events = commands.add_parser("event").add_subparsers(dest="action", required=True)
    events.add_parser("ingest").add_argument("--input", required=True)
    listing = events.add_parser("list")
    listing.add_argument("--id")
    listing.add_argument("--instrument")
    listing.add_argument("--topic")
    listing.add_argument("--kind", choices=finance_events.KINDS)
    listing.add_argument("--status", choices=finance_events.STATES)
    listing.add_argument("--days", type=int, choices=range(1, 366))
    listing.add_argument("--history", action="store_true")


def run_monitor(args, home, db, storage):
    now = datetime.now(timezone.utc)
    action = args.action
    if args.command == "event":
        with connect(home, public=True) as public:
            public.executescript(finance_events.SCHEMA)
            if action == "ingest":
                raw = read_json(args.input)
                public.execute("BEGIN IMMEDIATE")
                return [finance_events.ingest(public, item, now) for item in (raw if isinstance(raw, list) else [raw])]
            records = finance_events.records(public, args.id, args.history)
        matches = [row for row in records if
                   (args.kind is None or row["kind"] == args.kind) and
                   (args.status is None or row["status"] == args.status) and
                   (args.topic is None or args.topic.casefold() in row["topics"]) and
                   (args.instrument is None or args.instrument.upper() in row["instruments"])]
        return finance_events.upcoming(matches, now, now + timedelta(days=args.days)) if args.days else matches

    if action == "alerts":
        return monitor.list_alerts(db, home, now, mode=args.scope, venue=args.market, session_date=args.session_date)
    db.executescript(monitor.SCHEMA)
    if args.command == "strategy":
        if action == "show":
            return monitor.strategy(db, args.instrument, history=args.history)
        return monitor.change_strategy(db, args.instrument, read_json(args.input) if action == "set" else None,
                                       storage["preferred_language"], now, disable=action == "disable",
                                       confirm=args.confirm)
    settings = monitor.config(db)
    if action == "config":
        return monitor.with_config_warnings(settings, storage["preferred_language"])
    if action == "configure":
        if args.confirm:
            db.execute("BEGIN IMMEDIATE")
        return monitor.with_config_warnings(monitor.configure(db, read_json(args.input), args.confirm),
                                            storage["preferred_language"])
    if action == "calendar-import":
        return monitor.import_calendar(db, read_json(args.input), args.confirm)
    if action == "trading":
        return monitor.tick(db, home, settings, now, mode=action, venue=args.market, session_date=args.session_date,
                            cron_expr=args.cron_expr, cron_timezone=args.cron_timezone)
    if action == "research":
        return monitor.tick(db, home, settings, now, mode=action)
    if action == "collect":
        return monitor.collect_task(db, home, storage, settings, args.task, now)
    if action == "finish":
        raw = read_json(args.input)
        if isinstance(raw, dict):
            raw.setdefault("language", storage["preferred_language"])
        with monitor.task_lock(db, home, args.task):
            result = monitor.finish_task(db, args.task, raw, now)
            db.commit()
            return result
    if action == "decide":
        return monitor.decide(db, args.evaluation, read_json(args.input), settings, monitor.public_events(home), now)
    if action == "bars":
        return finance_intraday.history(home, storage["market_format"],
                                        finance_sessions.instrument_code(args.instrument), iso_date(args.date))
    if action == "ingest-bars":
        return finance_intraday.import_bars(home, storage["market_format"], read_records(args.input),
                                            monitor.calendar_overrides(db), now, settings["venues"])
    matched = db.execute("UPDATE monitor_alerts SET acknowledged_at=coalesce(acknowledged_at,?) WHERE id=?",
                         (now.isoformat(), args.id)).rowcount
    return {"id": args.id, "acknowledged": bool(matched)}


def documents(args, home, config):
    with connect(home, public=not args.private) as db:
        if args.private:
            db.execute("BEGIN IMMEDIATE" if args.action in ("ingest", "alias") else "BEGIN")
            config = settings(db)
        mode = config["mode"] if args.private else "privacy"
        if args.action == "ingest":
            return reports.ingest(db, read_json(args.input), config["preferred_language"], mode, public=not args.private)
        if args.action == "search":
            filters = vars(args).copy()
            if args.content_language:
                filters["content_language"] = language(args.content_language)
            return reports.search(db, args.query, mode, filters=filters, limit=args.limit)
        if args.action == "get":
            return reports.get(db, args.id, mode, args.section)
        reports.add_alias(db, args.field, args.id, args.value)
        return {"saved": True}


def read_records(path):
    records = read_json(path) if path == "-" else market.table_read(path)
    if isinstance(records, dict):
        object_keys(records, {"schema_version", "rows"})
        if type(records["schema_version"]) is not int or records["schema_version"] != 1:
            raise ValueError("unsupported table schema version")
        records = records["rows"]
    if not isinstance(records, list):
        raise ValueError("expected an array of records")
    return records


def collect_market(args, home=None, config=None):
    since, until = cn_market.window(args.since, args.until)
    result = cn_market.collect(args.instrument, since, until)
    if args.save and result["observations"]:
        result["archive"] = market.ingest(home, result["observations"], config["market_format"])
    return result


def run(args):
    home = args.data_dir.expanduser().resolve()
    command = args.command
    if command == "scheduled" and not args.collect and (args.instrument or args.days is not None or args.no_news):
        raise ValueError("--instrument, --days and --no-news require scheduled --collect")
    if command == "init":
        initialize(home, args.language, args.market_format)
    if command == "presets":
        return {name: dict(zip(("stock", "bond", "cash"), (item * 100 for item in allocation)))
                for name, allocation in portfolio.PRESETS.items()}
    if command == "market" and args.action == "news":
        since, until = cn_market.window(args.since, args.until)
        try:
            return cn_market.news(cn_market.client(), args.instrument.upper(), since, until, limit=20)
        except Exception as error:
            raise ValueError(f"AKShare headlines failed for {args.instrument}: {error}") from error
    if command == "market" and args.action == "collect" and not args.save:
        return collect_market(args)
    if not (home / "private.sqlite3").exists():
        if command in ("status", "scheduled") or command == "monitor" and args.action in ("trading", "research"):
            return {"status": "needs_setup", "data_dir": str(home), "formats": FORMATS}
        raise ValueError("first confirm the storage path, format and language with init --confirm")
    with connect(home) as db:
        config = settings(db)
        if command in ("status", "init"):
            return {"status": "ready", "data_dir": str(home), **config}
        if command in ("monitor", "strategy", "event"):
            return run_monitor(args, home, db, config)
        if command == "report":
            return documents(args, home, config)
        if command == "market":
            if args.action == "ingest":
                return market.ingest(home, read_records(args.input), config["market_format"])
            if args.action == "collect":
                return collect_market(args, home, config)
            return market.history(home, config["market_format"], instrument=args.instrument,
                                  since=args.since, until=args.until, limit=args.limit)
        if command == "mode":
            snapshot = read_json(args.approximate_input) if args.approximate_input else None
            if args.confirm:
                return portfolio.set_mode(db, args.value, args.history, keep_symbols=args.keep_symbols, snapshot=snapshot)
            db.execute("BEGIN")
            config = settings(db)
            return {"preview": True, "current_mode": config["mode"], "requested_mode": args.value,
                    "tracked": portfolio.tracked(db), "history_options": ["retain", "delete"],
                    "eligible_holding_symbols": portfolio.exact_symbols(db) if config["mode"] == "exact" else []}
        if command == "language":
            value = language(args.value)
            db.execute("UPDATE settings SET preferred_language=? WHERE id=1", (value,))
            return {"preferred_language": value}
        if command == "track":
            if args.action == "import-legacy":
                if not args.input:
                    raise ValueError("provide the legacy watchlist JSON file with --input")
                items = read_json(args.input)["items"]
                if not isinstance(items, list):
                    raise ValueError("legacy watchlist items must be an array")
                if args.confirm:
                    for item in items:
                        portfolio.track(db, item, "watchlist")
                return {"preview": not args.confirm, "items": items}
            if args.action != "list":
                if not args.instrument:
                    raise ValueError("a public instrument code is required")
                portfolio.track(db, args.instrument, args.role, remove=args.action == "remove")
            return portfolio.tracked(db)
        if command in ("profile", "approximate", "ledger"):
            if command == "profile" and not args.input:
                if args.history:
                    return [dict(row) for row in db.execute(
                        "SELECT id, created_at, language, document FROM profile_versions ORDER BY id DESC"
                    )]
                return portfolio.current_profile(db)
            db.execute("BEGIN IMMEDIATE")
            if command == "profile":
                record = read_json(args.input)
                result = {"version": portfolio.profile(db, record, config["preferred_language"])}
            elif command == "approximate":
                portfolio.require(db, "approximate")
                result = portfolio.approximate(db, read_json(args.input))
            else:
                portfolio.require(db, "exact")
                if args.action == "export":
                    if not args.confirm:
                        raise ValueError("export creates a private file; confirm the destination with --confirm")
                    table = {"accounts": "accounts", "opening": "opening_balances", "events": "ledger_events"}[args.kind]
                    records = db.execute(f"SELECT * FROM {table}")
                    market.write_table_atomic(Path(args.input), [field[0] for field in records.description],
                                              [{k: str(v) if v is not None else None for k, v in dict(row).items()}
                                               for row in records])
                    return {"exported": True}
                result = portfolio.import_ledger(db, read_records(args.input), args.kind)
            if not args.confirm:
                db.rollback()
            return {"preview": not args.confirm, **result}
        if command in ("portfolio", "scheduled"):
            valuation = read_json(args.valuation) if args.valuation else None
            collection = {}
            yahoo_collection = {}
            crypto_collection = {}
            fx_collection = {}
            if command == "scheduled" and args.collect:
                since, until = query_window(until=args.as_of, days=args.days)
                instruments = symbols(args.instrument) if args.instrument else [row["instrument"] for row in portfolio.tracked(db)]
                batches = market_batch.collect(instruments, "daily", since, until, include_news=not args.no_news, limit=5)
                collection = batches["mainland_collection"]
                yahoo_collection = batches["yahoo_collection"]
                crypto_collection = batches.get("crypto_collection", {})
                fx_collection = batches.get("fx_collection", {})
                for batch in batches.values():
                    fetched = batch.pop("observations")
                    if fetched:
                        batch["archive"] = market.ingest(home, fetched, config["market_format"])
            db.execute("BEGIN")
            config = settings(db)
            observations = []
            if command == "scheduled" or valuation is None and config["mode"] == "exact":
                observations = market.same_day(home, config["market_format"], args.as_of)
            if valuation is None and config["mode"] == "exact":
                prefs = (portfolio.current_profile(db) or {}).get("preferences", {})
                if prefs.get("base_currency"):
                    valuation = market.valuation(observations, args.as_of, prefs["base_currency"])
            result = portfolio.analyze(db, args.as_of, valuation, redacted=command == "scheduled")
            if command == "portfolio":
                return result
            selected = set(instruments) if args.collect else {item["instrument"] for item in portfolio.tracked(db)}
            selected.update("/".join(pair) for item in tuple(selected) if (pair := parse_fx_pair(item)))
            if selected:
                observations = [row for row in observations if row["instrument"] in selected]
            with connect(home, public=True) as public:
                evidence = reports.search(public, "", "privacy", filters={"since": args.as_of, "until": args.as_of}, limit=10)
            return {"as_of": args.as_of, "language": config["preferred_language"],
                    "portfolio": result, "public_reports": evidence,
                    **({"mainland_collection": collection, "yahoo_collection": yahoo_collection} if args.collect else {}),
                    **({"crypto_collection": crypto_collection} if crypto_collection else {}),
                    **({"fx_collection": fx_collection} if fx_collection else {}),
                    "market_changes": market.session_changes(home, config["market_format"], args.as_of, observations)[:10] if observations else [],
                    "public_observations": observations[:20], "public_observation_count": len(observations)}
    raise ValueError("unsupported command")


def main():
    args = parser().parse_args()
    try:
        result = run(args)
    except (ValueError, OSError, ImportError, sqlite3.Error, KeyError, TypeError, AttributeError, RuntimeError) as error:
        raise SystemExit(str(error)) from error
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
