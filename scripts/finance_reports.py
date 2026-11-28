"""Versioned multilingual report storage and bounded retrieval."""

import hashlib
import json
import re
import sqlite3
import unicodedata
from urllib.parse import urlsplit, urlunsplit

from finance_store import MODES, iso_date, language, now, object_keys, timestamp

KINDS = ("industry", "policy", "company", "central_bank", "news", "market_brief", "analysis")
TERM_FIELDS = ("tag", "entity", "industry", "instrument", "keyword")
DEFAULT_ALIASES = (
    ("entity", "pboc", ("PBoC", "People's Bank of China", "人民银行", "中国人民银行", "央行")),
    ("entity", "federal_reserve", ("Fed", "Federal Reserve", "美联储", "聯準會")),
    ("tag", "reserve_requirement_cut", ("reserve requirement cut", "reserve requirement reduction", "RRR cut", "降准", "降準")),
    ("tag", "gold", ("gold", "黄金", "黃金", "золото")),
)


def normalized(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold().strip()


def source_url(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise ValueError("source URLs must use HTTP(S) and may not contain credentials")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", parts.query, ""))


def ensure_index(db) -> bool:
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='report_fts'").fetchone():
        return True
    try:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='report_fts'").fetchone():
            return True
        db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS report_fts USING fts5(title, summary, body, tokenize='trigram')")
    except sqlite3.OperationalError as error:
        if "no such module" in str(error) or "no such tokenizer" in str(error):
            return False
        raise
    db.execute("""INSERT INTO report_fts(rowid, title, summary, body)
                SELECT s.id, r.title, r.summary, s.heading || char(10) || s.body
                FROM report_sections s JOIN reports r ON r.id=s.report_id""")
    return True


def add_alias(db, field, canonical_id, alias):
    canonical_id = normalized(canonical_id)
    pattern = r"[a-z0-9.^:/_=-]+" if field == "instrument" else r"[a-z][a-z0-9_]*"
    if field not in TERM_FIELDS or field == "keyword" or not re.fullmatch(pattern, canonical_id):
        raise ValueError("aliases require an English canonical tag, entity, industry or instrument ID")
    if not normalized(alias):
        raise ValueError("alias is empty")
    db.execute("INSERT OR IGNORE INTO report_aliases VALUES (?, ?, ?)", (field, canonical_id, normalized(alias)))


def ingest(db, raw, preferred_language, minimum_mode="privacy", *, public=True):
    object_keys(
        raw, {"kind", "title", "summary", "sources"},
        {"key", "schema_version", "source_language", "content_language", "region", "issuer", "published_at",
         "effective_at", "sections", "keywords", "tags", "entities", "industries", "instruments"},
    )
    version = raw.get("schema_version", 1)
    if type(version) is not int or version != 1:
        raise ValueError("unsupported report schema version")
    kind = raw["kind"]
    if kind not in KINDS or minimum_mode not in MODES:
        raise ValueError("unknown report kind or privacy level")
    title = raw["title"].strip()
    summary = raw["summary"].strip()
    if not title or not summary or len(summary) > 1200:
        raise ValueError("a title and a short summary (up to 1200 characters) are required")
    sources = {}
    for source in raw["sources"]:
        object_keys(source, {"url"}, {"title", "source_language"})
        url = source_url(source["url"])
        sources[url] = (
            source.get("title"), language(source["source_language"]) if source.get("source_language") else None,
        )
    if not sources and public:
        raise ValueError("public reports require a source URL")
    sections = []
    for section in raw.get("sections", []):
        object_keys(section, {"heading", "body"})
        sections.append((section["heading"], section["body"]))
    terms = {}
    for field in TERM_FIELDS:
        plural = {"industry": "industries", "entity": "entities"}.get(field, field + "s")
        for term in raw.get(plural, []):
            clean = normalized(term)
            if not clean:
                raise ValueError("report terms must not be empty")
            if field not in ("keyword", "instrument") and not re.fullmatch(r"[a-z][a-z0-9_]*", clean):
                raise ValueError("metadata tags, entities and industries require English IDs")
            terms[field, clean] = term
    content_language = language(raw.get("content_language", preferred_language))
    source_language = language(raw["source_language"]) if raw.get("source_language") else None

    def report_date(value):
        return (iso_date(value) if len(value) == 10 else timestamp(value)) if value else None

    published = report_date(raw.get("published_at"))
    effective = report_date(raw.get("effective_at"))
    key = raw.get("key") or min(sources, default=title)
    key = f"{minimum_mode}:{kind}:{content_language}:{key}"
    signature = [title, summary, sorted(sources.items()), sections, sorted(terms.items()), source_language,
                 raw.get("region"), raw.get("issuer"), published, effective]
    digest = hashlib.sha256(json.dumps(signature, ensure_ascii=False).encode()).hexdigest()
    indexed = ensure_index(db)
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    prior = db.execute("SELECT id, revision FROM reports WHERE report_key = ? AND digest = ?", (key, digest)).fetchone()
    if prior:
        return {**dict(prior), "reused": True}
    revision = db.execute("SELECT COALESCE(max(revision), 0) + 1 FROM reports WHERE report_key = ?", (key,)).fetchone()[0]
    result = db.execute(
        """INSERT INTO reports(report_key, revision, kind, region, issuer, source_language, content_language,
           title, summary, published_at, effective_at, collected_at, digest, minimum_mode)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (key, revision, kind, raw.get("region"), raw.get("issuer"), source_language, content_language,
         title, summary, published, effective, now(), digest, minimum_mode),
    )
    report_id = result.lastrowid
    db.executemany("INSERT INTO report_sources VALUES (?, ?, ?, ?)", [
        (report_id, url, *source) for url, source in sources.items()
    ])
    db.executemany("INSERT INTO report_terms VALUES (?, ?, ?, ?)", [
        (report_id, field, term, clean) for (field, clean), term in terms.items()
    ])
    for position, (heading, body) in enumerate(sections or [("", "")]):
        row = db.execute(
            "INSERT INTO report_sections(report_id, position, heading, body) VALUES (?, ?, ?, ?)",
            (report_id, position, heading, body),
        )
        if indexed:
            db.execute("INSERT INTO report_fts(rowid, title, summary, body) VALUES (?, ?, ?, ?)",
                       (row.lastrowid, title, summary, f"{heading}\n{body}"))
    return {"id": report_id, "revision": revision, "reused": False}


def allowed_modes(mode):
    return MODES[:MODES.index(mode) + 1]


def report_sources(db, report_id):
    return [dict(row) for row in db.execute(
        "SELECT url, title, source_language FROM report_sources WHERE report_id = ? ORDER BY url", (report_id,)
    )]


def alias_matches(db, phrase, field=None):
    aliases = {}
    for term_field, canonical, names in DEFAULT_ALIASES:
        for name in (*names, canonical):
            aliases.setdefault(normalized(name), set()).add((term_field, canonical))
    for row in db.execute("SELECT field, canonical_id, alias FROM report_aliases WHERE instr(?, alias) > 0", (phrase,)):
        aliases.setdefault(row["alias"], set()).add((row["field"], row["canonical_id"]))
    if field:
        return [{(term_field, canonical) for term_field, canonical in aliases.get(phrase, ()) if term_field == field}]
    groups = []
    consumed = set()
    for alias in sorted(aliases, key=len, reverse=True):
        pattern = re.escape(alias)
        if alias.isascii():
            pattern = rf"(?<![a-z0-9]){pattern}(?![a-z0-9])"
        for match in re.finditer(pattern, phrase):
            used = set(range(*match.span()))
            if not consumed & used:
                groups.append(aliases[alias])
                consumed.update(used)
    return groups


def get(db, report_id, mode, position=None):
    modes = allowed_modes(mode)
    row = db.execute(
        f"SELECT * FROM reports WHERE id = ? AND minimum_mode IN ({','.join('?' for _ in modes)})",
        (report_id, *modes),
    ).fetchone()
    if row is None:
        raise ValueError("report is unavailable in the current scope or privacy mode")
    sections = [dict(section) for section in db.execute(
        "SELECT position, heading, body FROM report_sections WHERE report_id = ? AND (? IS NULL OR position = ?) ORDER BY position",
        (report_id, position, position),
    )]
    if position is not None and not sections:
        raise ValueError("report section does not exist")
    return {**dict(row), "sections": sections, "sources": report_sources(db, report_id)}


def search(db, query, mode, *, filters, limit):
    modes = allowed_modes(mode)
    conditions = [f"r.minimum_mode IN ({','.join('?' for _ in modes)})",
                  "r.revision = (SELECT max(v.revision) FROM reports v WHERE v.report_key = r.report_key)"]
    params = list(modes)
    for column in ("kind", "region", "issuer", "content_language"):
        if filters.get(column):
            conditions.append(f"r.{column} = ? COLLATE NOCASE")
            params.append(filters[column])
    if filters.get("since"):
        conditions.append("COALESCE(r.published_at, r.collected_at) >= ?")
        params.append(iso_date(filters["since"]))
    if filters.get("until"):
        conditions.append("substr(COALESCE(r.published_at, r.collected_at), 1, 10) <= ?")
        params.append(iso_date(filters["until"]))
    for field in ("entity", "industry", "instrument", "tag"):
        if filters.get(field):
            term = normalized(filters[field])
            canonical = sorted({term} | {key for _, key in alias_matches(db, term, field)[0]})
            conditions.append("EXISTS (SELECT 1 FROM report_terms t WHERE t.report_id=r.id AND t.field=? "
                              f"AND t.normalized IN ({','.join('?' for _ in canonical)}))")
            params.extend((field, *canonical))

    phrase = normalized(query or "")
    indexed = bool(phrase and len(phrase) >= 3 and ensure_index(db))
    if phrase:
        matches = [
            "EXISTS (SELECT 1 FROM report_terms t WHERE t.report_id=r.id AND t.normalized=?)"
        ]
        params.append(phrase)
        groups = alias_matches(db, phrase)
        if groups:
            checks = []
            for group in groups:
                alternatives = []
                for field, term in sorted(group):
                    alternatives.append("(t.field=? AND t.normalized=?)")
                    params.extend((field, term))
                checks.append("EXISTS (SELECT 1 FROM report_terms t WHERE t.report_id=r.id AND ("
                              + " OR ".join(alternatives) + "))")
            matches.append("(" + " AND ".join(checks) + ")")
        if indexed:
            matches.append("r.id IN (SELECT s.report_id FROM report_fts f JOIN report_sections s ON s.id=f.rowid WHERE report_fts MATCH ?)")
            params.append('"' + query.strip().replace('"', '""') + '"')
        else:
            matches.append(
                "(instr(lower(r.title), ?) > 0 OR instr(lower(r.summary), ?) > 0 OR EXISTS "
                "(SELECT 1 FROM report_sections s WHERE s.report_id=r.id AND instr(lower(s.body), ?) > 0))"
            )
            params.extend((phrase,) * 3)
        conditions.append("(" + " OR ".join(matches) + ")")
    records = db.execute(
        f"""SELECT r.id, r.revision, r.kind, r.title, r.summary, r.source_language, r.content_language, r.published_at
            FROM reports r WHERE {' AND '.join(conditions)}
            ORDER BY COALESCE(r.published_at, r.collected_at) DESC, r.id DESC LIMIT ?""",
        (*params, limit),
    )
    found = []
    for record in records:
        item = {**dict(record), "sources": report_sources(db, record["id"])}
        if indexed:
            hit = db.execute(
                """SELECT s.position, snippet(report_fts, 2, '', '', ' … ', 24) AS excerpt
                FROM report_fts JOIN report_sections s ON s.id = report_fts.rowid
                WHERE report_fts MATCH ? AND s.report_id = ? ORDER BY rank LIMIT 1""",
                ('"' + query.strip().replace('"', '""') + '"', record["id"]),
            ).fetchone()
            if hit:
                item["match"] = dict(hit)
        found.append(item)
    return found


def remove_above_mode(db, mode):
    modes = allowed_modes(mode)
    placeholders = ",".join("?" for _ in modes)
    if ensure_index(db):
        db.execute(
            f"DELETE FROM report_fts WHERE rowid IN (SELECT s.id FROM report_sections s JOIN reports r ON r.id=s.report_id WHERE r.minimum_mode NOT IN ({placeholders}))",
            modes,
        )
    db.execute(f"DELETE FROM reports WHERE minimum_mode NOT IN ({placeholders})", modes)
