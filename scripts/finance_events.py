"""Versioned public event records and research-source discovery."""

import hashlib
import html
import json
import re
from calendar import month_name
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

from finance_reports import source_url
from finance_sessions import instrument_code
from finance_store import iso_date, language, object_keys, timestamp

SCHEMA = """
CREATE TABLE IF NOT EXISTS market_event_revisions (
    event_id TEXT NOT NULL, revision INTEGER NOT NULL, data TEXT NOT NULL,
    verified_at TEXT, recorded_at TEXT NOT NULL, changed INTEGER NOT NULL,
    PRIMARY KEY (event_id, revision)
);
"""
KINDS = ("earnings", "central_bank", "economic_release", "election", "policy", "company", "trading_halt", "other")
STATES = ("tentative", "confirmed", "rescheduled", "cancelled", "released")
BLS_ICS = "https://www.bls.gov/schedule/news_release/bls.ics"
FED_CALENDAR = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
ECB_CALENDAR = "https://www.ecb.europa.eu/press/calendars/mgcgc/html/index.en.html"
SOURCE_GROUPS = {
    "central_bank": [FED_CALENDAR, ECB_CALENDAR, "https://www.pbc.gov.cn/"],
    "economic_release": ["https://www.bls.gov/schedule/"],
    "election": ["https://electionguide.org/elections/type/upcoming/"],
    "policy": ["https://www.gov.cn/", "https://www.news.cn/politics/"],
    "company": ["https://www.cninfo.com.cn/new/commonUrl?url=data%2Fyuyuepilu",
                "https://www.hkexnews.hk/index.htm?sc_lang=en", "https://www.sec.gov/search-filings"],
    "market_news_cn": ["https://www.cls.cn/", "https://www.news.cn/fortune/"],
    "market_news_global": ["https://www.reuters.com/markets/", "https://www.bloomberg.com/markets"],
    "industry": ["https://www.eia.gov/petroleum/"],
    "analysis": ["https://www.goldmansachs.com/insights", "https://www.jpmorgan.com/insights/global-research"],
}


def labels(values):
    if not isinstance(values, list) or any(not isinstance(item, str) or not item.strip() for item in values):
        raise ValueError("expected an array of nonempty labels")
    return sorted({item.strip().casefold() for item in values})


def event_record(raw):
    object_keys(raw, {"id", "kind", "title", "status", "precision", "timezone", "source_urls"},
                {"starts_at", "ends_at", "instruments", "topics", "importance", "source_language", "verified_at"})
    if not re.fullmatch(r"[a-zA-Z0-9_.:/-]{1,160}", raw["id"]):
        raise ValueError("event id must be a stable identifier")
    if raw["kind"] not in KINDS or raw["status"] not in STATES:
        raise ValueError("unsupported event kind or status")
    if not raw["title"].strip():
        raise ValueError("event title is required")
    zone = ZoneInfo(raw["timezone"])
    precision = raw["precision"]
    start, end = raw.get("starts_at"), raw.get("ends_at")
    if precision == "unknown" and not (start or end):
        first = last = None
    elif precision in ("date", "date_range") and start and (precision == "date_range") == bool(end):
        first, last = iso_date(start), iso_date(end) if end else None
    elif precision == "datetime" and start:
        first = timestamp(start)
        last = timestamp(end) if end else None
        if datetime.fromisoformat(first).astimezone(zone).utcoffset() != datetime.fromisoformat(start).utcoffset():
            raise ValueError("starts_at offset must match the event timezone")
        if end and datetime.fromisoformat(last).astimezone(zone).utcoffset() != datetime.fromisoformat(end).utcoffset():
            raise ValueError("ends_at offset must match the event timezone")
    else:
        raise ValueError("time values must match event precision")
    if last and last < first:
        raise ValueError("ends_at precedes starts_at")
    urls = raw["source_urls"]
    if not isinstance(urls, list) or not urls:
        raise ValueError("source_urls must be a nonempty array")
    importance = raw.get("importance", "normal")
    if importance not in ("normal", "high"):
        raise ValueError("importance must be normal or high")
    instruments = raw.get("instruments", [])
    if not isinstance(instruments, list):
        raise ValueError("instruments must be an array")
    if raw["kind"] == "trading_halt" and (not instruments or precision != "datetime"):
        raise ValueError("a trading halt requires instruments and an exact start time")
    return {**raw, "starts_at": first, "ends_at": last, "importance": importance,
            "source_urls": sorted({source_url(url) for url in urls}),
            "source_language": language(raw["source_language"]) if raw.get("source_language") else None,
            "instruments": sorted({instrument_code(value) for value in instruments}),
            "topics": labels(raw.get("topics", [])),
            "verified_at": timestamp(raw["verified_at"]) if raw.get("verified_at") else None}


def ingest(db, raw, at, *, automatic=False):
    data = event_record(raw)
    verified = data.pop("verified_at")
    if verified and datetime.fromisoformat(verified) > at:
        raise ValueError("verified_at must not be in the future")
    encoded = json.dumps(data, ensure_ascii=False, sort_keys=True)
    row = db.execute("SELECT * FROM market_event_revisions WHERE event_id=? ORDER BY revision DESC LIMIT 1",
                     (data["id"],)).fetchone()
    if automatic and row and row["data"] != encoded:
        previous = json.loads(row["data"])
        if previous["status"] in ("cancelled", "released") and data["status"] not in ("cancelled", "released"):
            return {"id": data["id"], "revision": row["revision"], "reused": True}
    if row and row["data"] == encoded:
        if verified and (not row["verified_at"] or verified > row["verified_at"]):
            db.execute("UPDATE market_event_revisions SET verified_at=? WHERE event_id=? AND revision=?",
                       (verified, data["id"], row["revision"]))
        return {"id": data["id"], "revision": row["revision"], "reused": True}
    material = ("status", "precision", "timezone", "starts_at", "ends_at")
    changed = row is not None and any(json.loads(row["data"])[key] != data[key] for key in material)
    revision = row["revision"] + 1 if row else 1
    db.execute("INSERT INTO market_event_revisions VALUES (?, ?, ?, ?, ?, ?)",
               (data["id"], revision, encoded, verified, at.isoformat(), changed))
    return {"id": data["id"], "revision": revision, "reused": False}


def records(db, identifier=None, revisions=False):
    rows = db.execute(
        """SELECT e.*, (SELECT max(recorded_at) FROM market_event_revisions AS material
                       WHERE material.event_id=e.event_id AND material.revision<=e.revision AND material.changed=1)
                       AS material_changed_at
           FROM market_event_revisions AS e WHERE (? IS NULL OR e.event_id=?)
           AND (? OR e.revision=(SELECT max(revision) FROM market_event_revisions WHERE event_id=e.event_id))
           ORDER BY e.event_id, e.revision""", (identifier, identifier, revisions),
    )
    return [{**json.loads(row["data"]), "verified_at": row["verified_at"], "revision": row["revision"],
             "recorded_at": row["recorded_at"], "changed": bool(row["changed"]),
             "material_changed_at": row["material_changed_at"]} for row in rows]


def bounds(event):
    if event["starts_at"] is None:
        return None, None
    if event["precision"] == "datetime":
        first = datetime.fromisoformat(event["starts_at"])
        return first, datetime.fromisoformat(event["ends_at"]) if event["ends_at"] else first
    zone = ZoneInfo(event["timezone"])
    first = datetime.combine(date.fromisoformat(event["starts_at"]), time.min, zone)
    through = date.fromisoformat(event["ends_at"] or event["starts_at"]) + timedelta(days=1)
    return first.astimezone(timezone.utc), datetime.combine(through, time.min, zone).astimezone(timezone.utc)


def relevant(event, instruments, topics):
    if set(event["instruments"]) & set(instruments) or set(event["topics"]) & set(topics):
        return True
    return not event["instruments"] and event["kind"] in ("central_bank", "economic_release", "election", "policy")


def halts(records, instrument, start, end):
    result = []
    for event in records:
        if (event["kind"] != "trading_halt" or instrument not in event["instruments"]
                or event["status"] not in ("confirmed", "rescheduled", "released") or not event["verified_at"]):
            continue
        first, last = bounds(event)
        if first <= end and (not event["ends_at"] or last > start):
            result.append(event)
    return result


def upcoming(events, first, through):
    result = []
    for event in events:
        start, end = bounds(event)
        if event["status"] not in ("cancelled", "released") and (start is None or end >= first and start <= through):
            result.append(event)
    return sorted(result, key=lambda event: (bounds(event)[0] or datetime.max.replace(tzinfo=timezone.utc), event["id"]))


def bls_events(at, days):
    """Read the publisher's iCalendar feed for CPI and employment releases."""
    content = re.sub(r"\r?\n[ \t]", "", download(BLS_ICS))
    entries = []
    for block in re.findall(r"BEGIN:VEVENT\r?\n(.*?)END:VEVENT", content, flags=re.S):
        properties = dict(line.split(":", 1) for line in block.splitlines() if ":" in line)
        summary = properties.get("SUMMARY", "")
        if not any(label in summary.casefold() for label in ("consumer price index", "employment situation")):
            continue
        start_key = next((key for key in properties if key == "DTSTART" or key.startswith("DTSTART;")), None)
        if start_key is None or not properties.get("UID"):
            continue
        value = properties[start_key]
        match = re.search(r";TZID=([^;]+)", start_key)
        zone = "UTC" if value.endswith("Z") else match[1] if match else "America/New_York"
        starts = datetime.strptime(value.removesuffix("Z"), "%Y%m%dT%H%M%S").replace(tzinfo=ZoneInfo(zone))
        if at - timedelta(days=1) <= starts <= at + timedelta(days=days):
            uid = hashlib.sha256(properties["UID"].encode()).hexdigest()[:24]
            entries.append({"id": f"bls:{uid}", "kind": "economic_release", "title": summary,
                            "status": "confirmed", "precision": "datetime", "timezone": zone,
                            "starts_at": starts.isoformat(), "importance": "high",
                            "source_urls": [BLS_ICS], "source_language": "en", "verified_at": at.isoformat()})
    if "BEGIN:VCALENDAR" not in content:
        raise ValueError("BLS did not return a calendar")
    return entries


def download(url):
    import requests

    response = requests.get(url, timeout=(4, 12))
    response.raise_for_status()
    return response.text


def text(content):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", content)).split())


def meeting(identifier, title, first, last, zone, status, sources, topic, at):
    return {"id": identifier, "kind": "central_bank", "title": title, "status": status,
            "precision": "date_range" if last != first else "date", "timezone": zone, "starts_at": first.isoformat(),
            **({"ends_at": last.isoformat()} if last != first else {}), "importance": "high",
            "source_urls": sources, "topics": [topic], "source_language": "en", "verified_at": at.isoformat()}


def fed_events(at, days):
    document = download(FED_CALENDAR)
    blocks = re.split(r">\s*(20[0-9]{2}) FOMC Meetings\s*<", document)
    months = {name[:3].casefold(): index for index, name in enumerate(month_name) if name}
    found, selected = 0, []
    for year, block in zip(blocks[1::2], blocks[2::2]):
        meetings = re.split(r'<div[^>]*class="[^"]*\bfomc-meeting\b[^"]*"[^>]*>\s*'
                            r'(?=<div[^>]*class="[^"]*\bfomc-meeting__month\b)', block)
        for item in meetings[1:]:
            parts = re.search(r'fomc-meeting__month[^>]*>(.*?)</div>.*?fomc-meeting__date[^>]*>(.*?)</div>', item, re.S)
            if not parts:
                continue
            dates = re.fullmatch(r"(\d{1,2})(?:\s*[-–]\s*(\d{1,2}))?\s*\**", text(parts[2]))
            month = text(parts[1]).split("/")
            if not dates or any(name.strip()[:3].casefold() not in months for name in month):
                continue
            first = date(int(year), months[month[0].strip()[:3].casefold()], int(dates[1]))
            last = date(int(year), months[month[-1].strip()[:3].casefold()], int(dates[2] or dates[1]))
            found += 1
            today = at.astimezone(ZoneInfo("America/New_York")).date()
            if not today - timedelta(days=1) <= last or first > today + timedelta(days=days):
                continue
            release = re.search(r'href="([^"]*/newsevents/pressreleases/monetary\d{8}a\.htm)"', item)
            sources = [FED_CALENDAR, urljoin(FED_CALENDAR, release[1])] if release else [FED_CALENDAR]
            selected.append(meeting(f"fed:fomc:{first:%Y-%m}", "FOMC monetary policy meeting", first, last,
                                    "America/New_York", "released" if release else "tentative",
                                    sources, "federal_reserve", at))
    if not found:
        raise ValueError("FOMC meeting rows were not recognized")
    return selected


def ecb_events(at, days):
    document = download(ECB_CALENDAR)
    found, selected = 0, []
    preceding = None
    occurrences = {}
    today = at.astimezone(ZoneInfo("Europe/Berlin")).date()
    for local_date, content in re.findall(r"<dt[^>]*>\s*(\d\d/\d\d/\d{4})\s*</dt>\s*<dd[^>]*>(.*?)</dd>", document, re.S):
        label = text(content).casefold()
        if not re.search(r"\becb:\s*monetary policy meeting\b", label):
            continue
        found += 1
        day = datetime.strptime(local_date, "%d/%m/%Y").date()
        if "(day 1)" in label:
            preceding = day
            continue
        first = preceding if preceding and day - preceding == timedelta(days=1) else day
        preceding = None
        month = f"{day:%Y-%m}"
        occurrences[month] = occurrences.get(month, 0) + 1
        if today - timedelta(days=1) <= day and first <= today + timedelta(days=days):
            selected.append(meeting(f"ecb:policy:{month}:{occurrences[month]}", "ECB monetary policy meeting",
                                    first, day, "Europe/Berlin", "confirmed", [ECB_CALENDAR], "ecb", at))
    if not found:
        raise ValueError("ECB monetary policy meeting rows were not recognized")
    return selected
