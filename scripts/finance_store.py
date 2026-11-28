"""Local storage and common validation for the finance CLI."""

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

MODES = ("privacy", "approximate", "exact")
FORMATS = ("csv", "xlsx", "parquet")
DEFAULT_HOME = Path.home() / ".local/share/finance-skill"

PRIVATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    preferred_language TEXT NOT NULL,
    market_format TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'privacy',
    planning_enabled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS profile_versions (
    id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, language TEXT NOT NULL,
    document TEXT NOT NULL, preferences TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tracked_symbols (
    instrument TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('holding', 'watchlist')),
    PRIMARY KEY (instrument, role)
);
CREATE TABLE IF NOT EXISTS approx_snapshots (
    as_of TEXT PRIMARY KEY, currency TEXT NOT NULL, available_low TEXT NOT NULL,
    available_high TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approx_allocations (
    as_of TEXT NOT NULL REFERENCES approx_snapshots(as_of) ON DELETE CASCADE,
    asset_class TEXT NOT NULL, low_bps INTEGER NOT NULL, high_bps INTEGER NOT NULL,
    PRIMARY KEY (as_of, asset_class)
);
CREATE TABLE IF NOT EXISTS approx_monthly_activity (
    month TEXT NOT NULL, asset_class TEXT NOT NULL, direction TEXT NOT NULL,
    currency TEXT NOT NULL, amount_low TEXT NOT NULL, amount_high TEXT NOT NULL,
    PRIMARY KEY (month, asset_class, direction, currency)
);
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY, alias TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS opening_balances (
    account_id TEXT NOT NULL REFERENCES accounts(id), as_of TEXT NOT NULL,
    instrument TEXT NOT NULL, currency TEXT NOT NULL, asset_class TEXT NOT NULL,
    quantity TEXT NOT NULL, PRIMARY KEY (account_id, instrument, currency)
);
CREATE TABLE IF NOT EXISTS ledger_events (
    account_id TEXT NOT NULL REFERENCES accounts(id), external_id TEXT NOT NULL,
    occurred_at TEXT NOT NULL, event_type TEXT NOT NULL, instrument TEXT NOT NULL,
    currency TEXT NOT NULL, asset_class TEXT NOT NULL,
    quantity_delta TEXT NOT NULL, cash_delta TEXT NOT NULL, fee TEXT NOT NULL,
    transfer_id TEXT, PRIMARY KEY (account_id, external_id)
);
"""

REPORT_SCHEMA = """
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY, report_key TEXT NOT NULL, revision INTEGER NOT NULL,
    kind TEXT NOT NULL, region TEXT, issuer TEXT, source_language TEXT,
    content_language TEXT NOT NULL, title TEXT NOT NULL, summary TEXT NOT NULL,
    published_at TEXT, effective_at TEXT, collected_at TEXT NOT NULL, digest TEXT NOT NULL,
    minimum_mode TEXT NOT NULL DEFAULT 'privacy',
    UNIQUE (report_key, revision), UNIQUE(report_key, digest)
);
CREATE TABLE IF NOT EXISTS report_sections (
    id INTEGER PRIMARY KEY, report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    position INTEGER NOT NULL, heading TEXT NOT NULL, body TEXT NOT NULL,
    UNIQUE (report_id, position)
);
CREATE TABLE IF NOT EXISTS report_terms (
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    field TEXT NOT NULL, term TEXT NOT NULL, normalized TEXT NOT NULL,
    PRIMARY KEY (report_id, field, normalized)
);
CREATE TABLE IF NOT EXISTS report_sources (
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    url TEXT NOT NULL, title TEXT, source_language TEXT,
    PRIMARY KEY (report_id, url)
);
CREATE INDEX IF NOT EXISTS report_kind_date ON reports(kind, published_at);
CREATE INDEX IF NOT EXISTS report_search_date ON reports(COALESCE(published_at, collected_at));
CREATE INDEX IF NOT EXISTS report_term_lookup ON report_terms(field, normalized, report_id);
CREATE TABLE IF NOT EXISTS report_aliases (
    field TEXT NOT NULL, canonical_id TEXT NOT NULL, alias TEXT NOT NULL,
    PRIMARY KEY (field, canonical_id, alias)
);
CREATE INDEX IF NOT EXISTS report_alias_lookup ON report_aliases(alias);
"""


def data_home() -> Path:
    return Path(os.getenv("FINANCE_HOME") or DEFAULT_HOME).expanduser()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def iso_date(value: str) -> str:
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("date must be YYYY-MM-DD")
    return value


def timestamp(value: str) -> str:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include its UTC offset")
    return parsed.astimezone(timezone.utc).isoformat()


def language(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*", value):
        raise ValueError("expected a language tag such as en, zh-Hans, or ru")
    return value.lower()


def currency(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z]{3}", value):
        raise ValueError("expected a three-letter currency")
    return value.upper()


def decimal(value) -> Decimal:
    try:
        result = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError(f"invalid decimal: {value!r}") from error
    if not result.is_finite():
        raise ValueError("financial amounts must be finite")
    return result


def amount(value) -> str:
    value = decimal(value)
    if not value:
        return "0"
    fixed = format(value, "f")
    return fixed.rstrip("0").rstrip(".") if "." in fixed else fixed


def object_keys(record: dict, required, optional=()) -> None:
    if not isinstance(record, dict):
        raise ValueError("expected a JSON object")
    required = set(required)
    missing = required - record.keys()
    extra = record.keys() - required - set(optional)
    if missing or extra:
        raise ValueError(f"missing fields: {sorted(missing)}; unexpected fields: {sorted(extra)}")


@contextmanager
def connect(home: Path, *, public: bool = False):
    path = home / ("public-reports.sqlite3" if public else "private.sqlite3")
    if not path.is_file():
        raise ValueError("storage has not been initialized; run status and confirm init first")
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    if not public:
        connection.execute("PRAGMA secure_delete = ON")
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize(home: Path, preferred_language: str, market_format: str) -> None:
    preferred_language = language(preferred_language)
    if market_format not in FORMATS:
        raise ValueError("unsupported market format")
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    for filename, schema in (
        ("private.sqlite3", PRIVATE_SCHEMA + REPORT_SCHEMA),
        ("public-reports.sqlite3", REPORT_SCHEMA),
    ):
        path = home / filename
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        with connect(home, public=filename.startswith("public")) as db:
            db.executescript(schema)
            if filename.startswith("private"):
                db.execute(
                    "INSERT OR IGNORE INTO settings(id, preferred_language, market_format) VALUES (1, ?, ?)",
                    (preferred_language, market_format),
                )


def settings(db: sqlite3.Connection) -> dict:
    row = db.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    if row is None:
        raise ValueError("storage initialization is incomplete")
    return dict(row)


def read_json(path: str):
    if path == "-":
        import sys
        return json.load(sys.stdin, parse_float=str)
    with Path(path).open(encoding="utf-8-sig") as handle:
        return json.load(handle, parse_float=str)
