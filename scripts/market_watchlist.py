#!/usr/bin/env python3
"""Maintain the SQLite-backed watchlist and summarize public quotes."""

import argparse
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

from finance_portfolio import track, tracked
from finance_store import connect, data_home


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=data_home())
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("add", "remove"):
        commands.add_parser(name).add_argument("symbols", nargs="+")
    commands.add_parser("list")
    commands.add_parser("summary")
    args = parser.parse_args()
    try:
        with connect(Path(args.data_dir).expanduser()) as db:
            if args.command in ("add", "remove"):
                for symbol in args.symbols:
                    track(db, symbol, "watchlist", remove=args.command == "remove")
            items = [item["instrument"] for item in tracked(db) if item["role"] == "watchlist"]
    except (ValueError, OSError, sqlite3.Error) as error:
        raise SystemExit(str(error)) from error
    result = {"items": items}
    if args.command in ("add", "remove"):
        result["ok"] = True
    if args.command == "summary":
        result["summary"] = []
        for item in items:
            command = [sys.executable, str(Path(__file__).with_name("market_quote.py")), "--", item]
            try:
                quote = subprocess.run(command, text=True, capture_output=True, check=True, timeout=45)
                result["summary"].append(json.loads(quote.stdout))
            except (subprocess.SubprocessError, ValueError) as error:
                result["summary"].append({"symbol": item, "error": (getattr(error, "stderr", None) or str(error)).strip()})
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
