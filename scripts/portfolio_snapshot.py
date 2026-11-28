#!/usr/bin/env python3
"""Value a CSV of long positions and cash in a single reporting currency."""

import argparse
import csv
import json
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal, DecimalException
from pathlib import Path

FIELDS = {"symbol", "asset_class", "quantity", "unit_price", "currency", "fx_to_base"}


def currency_code(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z]{3}", value):
        raise ValueError(f"invalid currency code: {value!r}")
    return value.upper()


def decimal_field(row: dict, field: str, *, allow_zero: bool = False) -> Decimal:
    raw = row[field]
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?|\.[0-9]+", raw):
        raise ValueError(f"{field} must be a decimal number")
    value = Decimal(raw)
    if not allow_zero and value == 0:
        raise ValueError(f"{field} must be positive")
    return value


def build_snapshot(path: Path, base: str, as_of: date) -> dict:
    positions = []
    asset_classes = defaultdict(Decimal)
    seen = set()
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = csv.DictReader(handle, strict=True)
        headers = rows.fieldnames or []
        if len(headers) != len(set(headers)) or not FIELDS.issubset(headers):
            raise ValueError(f"CSV headers must be unique and include: {', '.join(sorted(FIELDS))}")

        for row in rows:
            try:
                if None in row or any(row[field] is None for field in FIELDS):
                    raise ValueError("number of fields does not match the header")
                row = {field: row[field].strip() for field in FIELDS}
                symbol = row["symbol"].upper()
                asset_class = row["asset_class"]
                if not symbol or not asset_class:
                    raise ValueError("symbol and asset_class are required")
                currency = currency_code(row["currency"])
                key = (symbol, currency)
                if key in seen:
                    raise ValueError(f"duplicate position: {symbol} ({currency})")

                if currency == base and not row["fx_to_base"]:
                    rate = Decimal(1)
                else:
                    rate = decimal_field(row, "fx_to_base")
                if currency == base and rate != 1:
                    raise ValueError("fx_to_base must be 1 or blank for the base currency")
                quantity = decimal_field(row, "quantity")
                price = decimal_field(row, "unit_price", allow_zero=True)
                value = quantity * price * rate
            except ValueError as error:
                raise ValueError(f"CSV line {rows.line_num}: {error}") from error

            seen.add(key)
            asset_classes[asset_class] += value
            positions.append({"symbol": symbol, "asset_class": asset_class, "currency": currency, "value_base": value})

    total = sum(asset_classes.values(), Decimal(0))
    if total <= 0:
        raise ValueError("total portfolio value must be positive")

    def allocation(value: Decimal) -> dict:
        return {"value_base": format(value, "f"), "weight_pct": format(value * 100 / total, ".2f")}

    return {
        "as_of": as_of.isoformat(),
        "base_currency": base,
        "total_value_base": format(total, "f"),
        "positions": [
            {**position, **allocation(position["value_base"])}
            for position in sorted(positions, key=lambda position: position["value_base"], reverse=True)
        ],
        "asset_classes": [
            {"asset_class": asset_class, **allocation(value)}
            for asset_class, value in sorted(asset_classes.items(), key=lambda item: item[1], reverse=True)
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("holdings", type=Path, help="local holdings CSV")
    parser.add_argument("--base", required=True, help="reporting currency, e.g. CNY")
    parser.add_argument("--as-of", type=date.fromisoformat, required=True, help="valuation date, YYYY-MM-DD")
    args = parser.parse_args()
    try:
        snapshot = build_snapshot(args.holdings, currency_code(args.base.strip()), args.as_of)
    except (ValueError, OSError, csv.Error, DecimalException) as error:
        parser.error(str(error))
    print(json.dumps(snapshot, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
