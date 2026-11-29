"""Public market data interchange and valuation inputs."""

import csv
import json
import os
import re
from collections import defaultdict
from pathlib import Path
from tempfile import NamedTemporaryFile

from finance_reports import source_url
from finance_store import amount, connect, currency, decimal, iso_date, object_keys, settings, timestamp

FIELDS = ("instrument", "market", "date", "currency", "unit", "basis", "source",
          "open", "high", "low", "close", "volume", "observed_at", "source_url", "volume_unit")


def table_read(path):
    path = Path(path)
    if path.suffix == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle, strict=True))
    if path.suffix == ".xlsx":
        from openpyxl import load_workbook
        book = load_workbook(path, read_only=True, data_only=True)
        try:
            rows = book.active.values
            headers = next(rows, ())
            return [dict(zip(headers, row)) for row in rows if any(value is not None for value in row)]
        finally:
            book.close()
    if path.suffix == ".parquet":
        from pyarrow.parquet import read_table
        return read_table(path).to_pylist()
    if path.suffix == ".json":
        return json.loads(path.read_text(encoding="utf-8-sig"), parse_float=str)
    raise ValueError("expected CSV, XLSX, Parquet, or JSON")


def table_write(path: Path, fields, rows):
    if path.suffix == ".csv":
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
    elif path.suffix == ".xlsx":
        from openpyxl import Workbook
        book = Workbook(write_only=True)
        sheet = book.create_sheet("Data")
        sheet.append(fields)
        from openpyxl.cell import WriteOnlyCell
        for row in rows:
            values = []
            for key in fields:
                cell = WriteOnlyCell(sheet, value=row.get(key))
                if isinstance(cell.value, str):
                    cell.data_type = "s"
                values.append(cell)
            sheet.append(values)
        book.save(path)
    elif path.suffix == ".parquet":
        from pyarrow import array, string, table
        from pyarrow.parquet import write_table
        write_table(table({key: array([row.get(key) for row in rows], type=string()) for key in fields}), path)
    else:
        raise ValueError("expected a CSV, XLSX, or Parquet destination")


def write_table_atomic(path, fields, rows):
    path = Path(path)
    with NamedTemporaryFile(dir=path.parent, suffix=path.suffix, delete=False) as handle:
        temp = Path(handle.name)
    try:
        table_write(temp, fields, rows)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def market_row(raw):
    object_keys(raw, FIELDS[:7] + ("close",), set(FIELDS) - set(FIELDS[:7]) - {"close"})
    row = {key: str(raw[key]) if raw.get(key) not in (None, "") else "" for key in FIELDS}
    row["instrument"] = row["instrument"].upper()
    row["market"] = row["market"].upper()
    if not re.fullmatch(r"[A-Z0-9.^:/_=-]+", row["instrument"]) or not row["market"].isalnum():
        raise ValueError("invalid instrument or market")
    row["date"] = iso_date(row["date"])
    if row["unit"] == "coin" and re.fullmatch(r"[A-Za-z][A-Za-z0-9]{2,9}", row["currency"]):
        row["currency"] = row["currency"].upper()
    else:
        row["currency"] = currency(row["currency"])
    if not row["source"] or not row["unit"] or row["basis"] not in ("raw", "forward_adjusted", "back_adjusted", "total_return", "reference"):
        raise ValueError("source, unit and price basis must be specified")
    for key in ("open", "high", "low", "close", "volume"):
        if row[key]:
            row[key] = amount(row[key])
    if not row["close"] or row["volume"] and decimal(row["volume"]) < 0:
        raise ValueError("close is required and volume must be nonnegative")
    if row["observed_at"]:
        row["observed_at"] = timestamp(row["observed_at"])
    if row["source_url"]:
        row["source_url"] = source_url(row["source_url"])
    return row


def market_key(row):
    return tuple(row[key] for key in FIELDS[:7])


def archive_config(path):
    home = path.expanduser().resolve()
    with connect(home) as db:
        return home, settings(db)["market_format"]


def ingest(home, records, file_format):
    from filelock import FileLock

    groups = defaultdict(dict)
    for raw in records:
        row = market_row(raw)
        groups[row["date"][:4]][market_key(row)] = row
    market = home / "market"
    market.mkdir(mode=0o700, exist_ok=True)
    count = 0
    with FileLock(str(market / ".write.lock"), timeout=10):
        for year, new in groups.items():
            path = market / f"daily-{year}.{file_format}"
            records = {market_key(row): row for row in table_read(path)} if path.exists() else {}
            records.update(new)
            write_table_atomic(path, FIELDS, [records[key] for key in sorted(records)])
            count += len(new)
    return {"received_unique": count, "format": file_format}


def history(home, file_format, *, instrument=None, since=None, until=None, limit=100):
    if since:
        iso_date(since)
    if until:
        iso_date(until)
    rows = []
    for path in sorted((home / "market").glob(f"daily-*.{file_format}"), reverse=True):
        year = path.stem[-4:]
        if since and year < since[:4] or until and year > until[:4]:
            continue
        rows.extend(row for row in table_read(path)
                    if (not instrument or row["instrument"] == instrument.upper())
                    and (not since or row["date"] >= since) and (not until or row["date"] <= until))
        if len(rows) >= limit:
            break
    return sorted(rows, key=lambda row: (row["date"], market_key(row)), reverse=True)[:limit]


def same_day(home, file_format, as_of):
    iso_date(as_of)
    path = home / "market" / f"daily-{as_of[:4]}.{file_format}"
    return [row for row in table_read(path) if row["date"] == as_of] if path.is_file() else []


def session_changes(home, file_format, as_of, current):
    def comparable(row):
        return tuple(row[key] for key in ("instrument", "market", "currency", "unit", "basis", "source"))

    today = {comparable(row): row for row in current if row["basis"] in ("raw", "reference")}
    previous = {}
    for year in (int(as_of[:4]), int(as_of[:4]) - 1):
        path = home / "market" / f"daily-{year:04d}.{file_format}"
        for row in table_read(path) if path.is_file() else ():
            key = comparable(row)
            if key in today and row["date"] < as_of and row["date"] > previous.get(key, {}).get("date", ""):
                previous[key] = row
    changes = []
    for key, row in today.items():
        if key not in previous:
            continue
        last = previous[key]
        close = decimal(last["close"])
        if close > 0:
            change = (decimal(row["close"]) / close - 1) * 100
            changes.append({"instrument": row["instrument"], "source": row["source"], "date": as_of,
                            "source_url": row.get("source_url") or None,
                            "comparison_date": last["date"], "change_pct": amount(round(change, 4))})
    return sorted(changes, key=lambda item: abs(decimal(item["change_pct"])), reverse=True)


def valuation(rows, as_of, base):
    prices = defaultdict(set)
    rates = defaultdict(set)
    for row in rows:
        instrument, code = row["instrument"], row["currency"]
        value = decimal(row["close"])
        if row["basis"] == "raw" and row["unit"] in ("share", "unit", "gram", "coin"):
            prices[instrument, code].add(value)
        if row["basis"] == "reference" and row["unit"] == "quote_per_base" and value > 0:
            first, separator, second = instrument.partition("/")
            if separator and second == code == base:
                rates[first].add(value)
    result = defaultdict(dict)
    for (instrument, code), values in prices.items():
        if len(values) == 1:
            result[instrument][code] = amount(next(iter(values)))
    return {"as_of": as_of, "prices": dict(result),
            "fx_to_base": {code: amount(next(iter(values))) for code, values in rates.items() if len(values) == 1}}
