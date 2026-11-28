"""Private profiles, portfolio records, and allocation checks."""

import json
import re
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from finance_reports import remove_above_mode
from finance_store import MODES, amount, currency, decimal, iso_date, language, now, object_keys, settings, timestamp

ASSETS = ("stock", "bond", "cash", "gold", "crypto", "other")
PRESETS = {"conservative": (30, 50, 20), "balanced": (60, 30, 10), "growth": (80, 15, 5)}
EVENTS = ("buy", "sell", "deposit", "withdrawal", "dividend", "fee", "transfer", "corporate_action")


def require(db, mode):
    current = settings(db)
    if not current["planning_enabled"] or current["mode"] != mode:
        raise ValueError(f"this operation requires the enabled {mode} planning mode")
    return current


def set_mode(db, mode, history, *, keep_symbols=False, snapshot=None):
    db.execute("BEGIN IMMEDIATE")
    old = settings(db)
    if MODES.index(mode) < MODES.index(old["mode"]):
        if history is None:
            raise ValueError("select --history retain or --history delete when reducing precision")
        if keep_symbols and old["mode"] == "exact":
            for symbol in exact_symbols(db):
                track(db, symbol, "holding")
        if history == "delete":
            remove_above_mode(db, mode)
            db.execute("DELETE FROM ledger_events")
            db.execute("DELETE FROM opening_balances")
            db.execute("DELETE FROM accounts")
            if mode == "privacy":
                db.execute("DELETE FROM approx_monthly_activity")
                db.execute("DELETE FROM approx_snapshots")
    if snapshot is not None:
        if mode != "approximate" or not old["planning_enabled"]:
            raise ValueError("an allocation snapshot requires enabled approximate planning")
        approximate(db, snapshot)
    db.execute("UPDATE settings SET mode=? WHERE id=1", (mode,))
    return {"mode": mode, "previous_mode": old["mode"], "history": history}


def track(db, instrument, role, remove=False):
    instrument = instrument.strip().upper()
    if not instrument or not re.fullmatch(r"[A-Z0-9.^:/_=-]+", instrument):
        raise ValueError("use a qualified public instrument code")
    db.execute(
        "DELETE FROM tracked_symbols WHERE instrument=? AND role=?" if remove else
        "INSERT OR IGNORE INTO tracked_symbols VALUES (?, ?)", (instrument, role),
    )


def tracked(db):
    return [dict(row) for row in db.execute("SELECT * FROM tracked_symbols ORDER BY instrument, role")]


def profile(db, record, preferred_language):
    object_keys(record, {"document", "base_currency", "goals", "horizon", "risk_tolerance",
                         "loss_capacity", "emergency_reserve", "preferences", "jurisdiction",
                         "timezone", "trading_window", "response_time"}, {"language", "policy"})
    ZoneInfo(record["timezone"])
    lang = language(record.get("language", preferred_language))
    base = currency(record["base_currency"])
    for key in ("document", "goals", "horizon", "risk_tolerance", "loss_capacity", "emergency_reserve",
                "preferences", "jurisdiction", "trading_window", "response_time"):
        if not isinstance(record[key], str) or not record[key].strip():
            raise ValueError(f"{key} must be a nonempty description")
    policy = record.get("policy")
    if policy is not None:
        object_keys(policy, {"weights", "drift_bps"}, {"crypto_risk_accepted", "crypto_channel", "caps"})
        weights = policy["weights"]
        caps = policy.get("caps", {})
        if set(weights) - set(ASSETS) or set(caps) - set(ASSETS):
            raise ValueError("unknown asset class")
        if any(type(value) is not int or not 0 <= value <= 10000 for value in [*weights.values(), *caps.values()]):
            raise ValueError("weights and caps must use integer basis points")
        if sum(weights.values()) != 10000 or any(weights.get(key, 0) > cap for key, cap in caps.items()):
            raise ValueError("weights must sum to 10000 bps and respect caps")
        if type(policy["drift_bps"]) is not int or not 0 <= policy["drift_bps"] <= 10000:
            raise ValueError("drift_bps must be an integer between 0 and 10000")
        if weights.get("crypto", 0) and (
            policy.get("crypto_risk_accepted") is not True or not policy.get("crypto_channel") or "crypto" not in caps
        ):
            raise ValueError("a crypto allocation requires explicit risk acceptance, a verified channel, and a cap")
    preferences = {**record, "base_currency": base}
    document = preferences.pop("document")
    preferences.pop("language", None)
    cursor = db.execute("INSERT INTO profile_versions(created_at, language, document, preferences) VALUES (?, ?, ?, ?)",
                        (now(), lang, document, json.dumps(preferences, ensure_ascii=False)))
    db.execute("UPDATE settings SET planning_enabled=1 WHERE id=1")
    return cursor.lastrowid


def current_profile(db):
    row = db.execute("SELECT * FROM profile_versions ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        return None
    return {**dict(row), "preferences": json.loads(row["preferences"])}


def bounds(low, high):
    low, high = decimal(low), decimal(high)
    if low < 0 or high < low:
        raise ValueError("invalid nonnegative interval")
    return amount(low), amount(high)


def approximate(db, data):
    object_keys(data, {"as_of", "currency", "available_low", "available_high", "allocations"}, {"activity"})
    as_of = iso_date(data["as_of"])
    base = currency(data["currency"])
    funds = bounds(data["available_low"], data["available_high"])
    allocations = []
    for asset, band in data["allocations"].items():
        if asset not in ASSETS or len(band) != 2:
            raise ValueError("invalid allocation asset or bounds")
        low, high = band
        if any(type(value) is not int or not 0 <= value <= 10000 for value in band) or low > high:
            raise ValueError("allocation bounds must use integer basis points")
        allocations.append((as_of, asset, low, high))
    if sum(row[2] for row in allocations) > 10000 or sum(row[3] for row in allocations) < 10000:
        raise ValueError("allocation intervals must permit a total of 10000 bps")
    rows = []
    for row in data.get("activity", []):
        object_keys(row, {"month", "asset_class", "direction", "amount_low", "amount_high"})
        iso_date(row["month"] + "-01")
        if row["asset_class"] not in ASSETS or row["direction"] not in ("buy", "sell", "in", "out"):
            raise ValueError("invalid monthly activity category or direction")
        rows.append((row["month"], row["asset_class"], row["direction"], base,
                     *bounds(row["amount_low"], row["amount_high"])))
    db.execute("INSERT OR REPLACE INTO approx_snapshots VALUES (?, ?, ?, ?)", (as_of, base, *funds))
    db.executemany("INSERT INTO approx_allocations VALUES (?, ?, ?, ?)", allocations)
    db.executemany("INSERT OR REPLACE INTO approx_monthly_activity VALUES (?, ?, ?, ?, ?, ?)", rows)
    return {"as_of": as_of, "allocation_count": len(allocations), "activity_count": len(rows)}


def import_ledger(db, records, kind):
    inserted = 0
    for raw in records:
        if kind == "accounts":
            object_keys(raw, {"id", "alias"})
            row = tuple(raw[k].strip() for k in ("id", "alias"))
            if not all(row):
                raise ValueError("account id and alias must be nonempty")
            sql = "INSERT INTO accounts VALUES (?, ?) ON CONFLICT(id) DO NOTHING"
            lookup = ("SELECT * FROM accounts WHERE id=?", row[:1])
        elif kind == "opening":
            object_keys(raw, {"account_id", "as_of", "instrument", "currency", "asset_class", "quantity"})
            row = (raw["account_id"], iso_date(raw["as_of"]), raw["instrument"].upper(), currency(raw["currency"]),
                   raw["asset_class"], amount(raw["quantity"]))
            if not row[2] or row[4] not in ASSETS or decimal(row[5]) < 0:
                raise ValueError("invalid opening balance")
            sql = "INSERT INTO opening_balances VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING"
            lookup = ("SELECT * FROM opening_balances WHERE account_id=? AND instrument=? AND currency=?",
                      (row[0], row[2], row[3]))
        else:
            object_keys(raw, {"account_id", "external_id", "occurred_at", "event_type", "currency"},
                        {"instrument", "asset_class", "quantity_delta", "cash_delta", "fee", "transfer_id"})
            row = (raw["account_id"], raw["external_id"], timestamp(raw["occurred_at"]), raw["event_type"],
                   (raw.get("instrument") or "").upper(), currency(raw["currency"]), raw.get("asset_class") or "cash",
                   amount(raw.get("quantity_delta") or 0), amount(raw.get("cash_delta") or 0),
                   amount(raw.get("fee") or 0), raw.get("transfer_id") or None)
            if not row[1] or row[3] not in EVENTS or row[6] not in ASSETS or decimal(row[9]) < 0:
                raise ValueError("invalid ledger event")
            quantity, cash = decimal(row[7]), decimal(row[8])
            if (quantity and (not row[4] or row[6] == "cash")
                    or not any((quantity, cash, decimal(row[9])))
                    or row[3] == "buy" and (quantity <= 0 or cash >= 0)
                    or row[3] == "sell" and (quantity >= 0 or cash <= 0)
                    or row[3] in ("deposit", "dividend") and cash <= 0
                    or row[3] == "withdrawal" and cash >= 0
                    or row[3] == "fee" and (cash or not decimal(row[9]))
                    or row[3] == "transfer" and not row[10]
                    or row[3] in ("deposit", "withdrawal", "dividend", "fee") and quantity):
                raise ValueError("ledger event amounts disagree with its event type")
            sql = "INSERT INTO ledger_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING"
            lookup = ("SELECT * FROM ledger_events WHERE account_id=? AND external_id=?", row[:2])
        cursor = db.execute(sql, row)
        if cursor.rowcount:
            inserted += 1
        elif tuple(db.execute(*lookup).fetchone()) != row:
            raise ValueError("an existing record has the same ID but different data")
    return {"inserted": inserted, "duplicates": len(records) - inserted}


def holdings(db, as_of, time_zone="UTC"):
    quantities = defaultdict(Decimal)
    asset_classes = {}
    following_day = date.fromisoformat(as_of) + timedelta(days=1)
    cutoff = datetime.combine(following_day, time.min, tzinfo=ZoneInfo(time_zone)).astimezone(timezone.utc).isoformat()
    for row in db.execute("SELECT * FROM opening_balances WHERE as_of <= ?", (as_of,)):
        instrument = "" if row["asset_class"] == "cash" else row["instrument"]
        key = row["account_id"], instrument, row["currency"]
        quantities[key] += decimal(row["quantity"])
        asset_classes[key] = row["asset_class"]
    for row in db.execute("SELECT * FROM ledger_events WHERE occurred_at < ? ORDER BY occurred_at, external_id", (cutoff,)):
        cash = row["account_id"], "", row["currency"]
        quantities[cash] += decimal(row["cash_delta"]) - decimal(row["fee"])
        asset_classes[cash] = "cash"
        if decimal(row["quantity_delta"]):
            key = row["account_id"], row["instrument"], row["currency"]
            if key in asset_classes and asset_classes[key] != row["asset_class"]:
                raise ValueError("conflicting asset classes for the same instrument")
            asset_classes[key] = row["asset_class"]
            quantities[key] += decimal(row["quantity_delta"])
    return [{"account_id": account, "instrument": instrument, "currency": currency_code,
             "asset_class": asset_classes[account, instrument, currency_code], "quantity": amount(quantity)}
            for (account, instrument, currency_code), quantity in sorted(quantities.items()) if quantity]


def exact_symbols(db):
    prefs = (current_profile(db) or {}).get("preferences", {})
    time_zone = prefs.get("timezone", "UTC")
    today = datetime.now(ZoneInfo(time_zone)).date().isoformat()
    return sorted({row["instrument"] for row in holdings(db, today, time_zone)
                   if row["instrument"] and decimal(row["quantity"]) > 0})


def allocation_status(low, high, target, tolerance):
    lower, upper = target - tolerance, target + tolerance
    if high < lower:
        return "below"
    if low > upper:
        return "above"
    if low < lower or high > upper:
        return "possibly_outside"
    return "within"


def analyze(db, as_of, valuation=None, *, redacted=False):
    iso_date(as_of)
    current = settings(db)
    mode = current["mode"]
    prefs = (current_profile(db) or {}).get("preferences", {})
    policy = prefs.get("policy")
    result = {"mode": mode, "as_of": as_of, "policy_confirmed": policy is not None}
    if mode == "privacy" or not current["planning_enabled"]:
        return {**result, "tracked_count" if redacted else "tracked":
                len(tracked(db)) if redacted else tracked(db)}
    if mode == "approximate":
        snapshot = db.execute("SELECT * FROM approx_snapshots WHERE as_of <= ? ORDER BY as_of DESC LIMIT 1", (as_of,)).fetchone()
        if snapshot is None:
            return {**result, "status": "missing_snapshot"}
        rows = db.execute("SELECT * FROM approx_allocations WHERE as_of=?", (snapshot["as_of"],))
        allocations = []
        for row in rows:
            info = {"asset_class": row["asset_class"]}
            if policy:
                asset = row["asset_class"]
                info["status"] = allocation_status(row["low_bps"], row["high_bps"], policy["weights"].get(asset, 0),
                                                   policy["drift_bps"])
                cap = policy.get("caps", {}).get(asset)
                if cap is not None and row["high_bps"] > cap:
                    info["cap_status"] = "above" if row["low_bps"] > cap else "possibly_above"
            if not redacted:
                info.update(low_bps=row["low_bps"], high_bps=row["high_bps"])
            allocations.append(info)
        return {**result, "snapshot_date": snapshot["as_of"], "allocations": allocations,
                **({} if redacted else {"available_cash_range": [snapshot["available_low"], snapshot["available_high"]],
                                       "currency": snapshot["currency"]})}
    positions = holdings(db, as_of, prefs["timezone"])
    if any(decimal(position["quantity"]) < 0 for position in positions):
        return {**result, "status": "reconcile_negative_balances",
                **({} if redacted else {"positions": positions})}
    if valuation is None:
        return {**result, "status": "missing_valuation", **({} if redacted else {"positions": positions})}
    object_keys(valuation, {"as_of", "prices", "fx_to_base"})
    if valuation["as_of"] != as_of:
        raise ValueError("valuation date must match the requested date")
    base = prefs["base_currency"]
    by_asset = defaultdict(Decimal)
    missing = set()
    for position in positions:
        asset, instrument, code = (position[key] for key in ("asset_class", "instrument", "currency"))
        price = 1 if asset == "cash" else valuation["prices"].get(instrument, {}).get(code)
        rate = 1 if code == base else valuation["fx_to_base"].get(code)
        if price is None or rate is None:
            missing.add(instrument or code)
            continue
        if decimal(price) < 0 or decimal(rate) <= 0:
            raise ValueError("prices must be nonnegative and FX rates positive")
        by_asset[asset] += decimal(position["quantity"]) * decimal(price) * decimal(rate)
    total = sum(by_asset.values())
    if missing or total <= 0:
        return {**result, "status": "incomplete_valuation", "missing_count": len(missing),
                **({} if redacted else {"missing": sorted(missing)})}
    allocations = []
    for asset in sorted(set(by_asset) | set(policy["weights"] if policy else ())):
        value = by_asset[asset]
        weight = value * 10000 / total
        item = {"asset_class": asset}
        if policy:
            target = policy["weights"].get(asset, 0)
            item["status"] = allocation_status(weight, weight, target, policy["drift_bps"])
            cap = policy.get("caps", {}).get(asset)
            if cap is not None and weight > cap:
                item["cap_status"] = "above"
            if not redacted and item["status"] != "within":
                item["target_delta_base"] = amount(total * target / 10000 - value)
        if not redacted:
            item.update(value_base=amount(value), weight_bps=amount(weight.quantize(Decimal("0.01"))))
        allocations.append(item)
    return {**result, "status": "ok", "allocations": allocations,
            **({} if redacted else {"currency": base, "total_value_base": amount(total)})}
