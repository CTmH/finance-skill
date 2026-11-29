"""Fetch mainland prices and headlines, and US and Hong Kong daily bars from Sina."""

import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from finance_market import market_row
from finance_reports import source_url
from finance_store import iso_date, timestamp

SHANGHAI = "Asia/Shanghai"
PRICE_COLUMNS = {"open": "开盘", "high": "最高", "low": "最低", "close": "收盘"}


def mainland(instrument):
    return instrument.upper().partition(":")[0] in ("SH", "SZ", "BJ", "SGE")


def route(instrument):
    exchange, _, code = instrument.strip().upper().partition(":")
    if exchange == "SGE" and code == "AU99.99":
        return "gold", exchange, "Au99.99"
    if exchange not in ("SH", "SZ", "BJ") or not re.fullmatch(r"[0-9]{6}", code):
        raise ValueError("use SH:, SZ:, BJ: with a six-digit code, or SGE:AU99.99")
    if (exchange == "SH" and code.startswith("000")) or (exchange == "SZ" and code.startswith("399")):
        return "index", exchange, code
    if (exchange == "SH" and code.startswith("5")) or (exchange == "SZ" and code.startswith("15")):
        return "etf", exchange, code
    if (
        exchange == "SH" and code.startswith("6")
        or exchange == "SZ" and code.startswith(("0", "3"))
        or exchange == "BJ" and code.startswith(("4", "8", "92"))
    ):
        return "stock", exchange, code
    raise ValueError(f"unsupported mainland instrument: {instrument}")


def client():
    import akshare as ak

    ak.set_timeout(15)
    return ak


def local_date():
    return datetime.now(ZoneInfo(SHANGHAI)).date()


def window(since=None, until=None):
    end = date.fromisoformat(iso_date(until)) if until else local_date()
    start = date.fromisoformat(iso_date(since)) if since else end - timedelta(days=10)
    if start > end:
        raise ValueError("--since must be on or before --until")
    return start.isoformat(), end.isoformat()


def rows(frame):
    return frame.astype(object).where(frame.notna(), None).to_dict("records")


def sina_symbol(instrument):
    hong_kong = re.fullmatch(r"([0-9]{1,4}|0[0-9]{4})\.HK", instrument)
    if hong_kong:
        return "HK", hong_kong[1].zfill(5)
    if re.fullmatch(r"[A-Z]{1,6}", instrument):
        return "US", instrument
    return None


def sina_daily(ak, instrument, since=None, until=None, *, now=None):
    symbol = sina_symbol(instrument)
    if symbol is None:
        raise ValueError("use a plain US ticker such as AAPL or an HKD ticker such as 0700.HK")
    market, code = symbol
    if market == "HK":
        endpoint, currency, zone, close_time = "stock_hk_hist_sina", "HKD", "Asia/Hong_Kong", time(16, 10)
    else:
        endpoint, currency, zone, close_time = "stock_us_hist_sina", "USD", "America/New_York", time(16)
    zone = ZoneInfo(zone)
    local = datetime.now(zone) if now is None else now.astimezone(zone)
    last_closed = local.date()
    if local.time() < close_time:
        last_closed -= timedelta(days=1)
    end = min(until, last_closed.isoformat()) if until else last_closed.isoformat()
    start = since or (last_closed - timedelta(days=10)).isoformat()
    if start > end:
        return []

    frame = getattr(ak, endpoint)(symbol=code, period="daily", adjust="")
    records = {}
    for row in rows(frame):
        session = iso_date(str(row["date"]).split("T")[0].split(" ")[0])
        if start <= session <= end and row.get("close") is not None:
            records[session] = market_row({
                **{key: row.get(key) for key in PRICE_COLUMNS},
                "instrument": instrument, "market": market, "date": session, "currency": currency,
                "unit": "share", "basis": "raw", "source": f"AKShare/{endpoint}",
                "volume": row.get("volume"),
            })
    return [records[session] for session in sorted(records)]


def daily(ak, instrument, since, until):
    kind, market, code = route(instrument)
    if kind == "gold":
        endpoint = "spot_hist_sge"
        params = {"symbol": code}
    elif kind == "index":
        endpoint = "index_zh_daily_sina"
        params = {"symbol": market.lower() + code}
    else:
        endpoint = "stock_zh_a_hist_em" if kind == "stock" else "fund_etf_hist_em"
        params = {
            "symbol": code, "period": "daily", "adjust": "",
            "start_date": since.replace("-", ""), "end_date": until.replace("-", ""),
        }
    records = {}
    for row in rows(getattr(ak, endpoint)(**params)):
        value = row.get("date", row.get("日期"))
        session = iso_date(str(value).split("T")[0].split(" ")[0])
        if since <= session <= until:
            prices = {key: row.get(key, row.get(label)) for key, label in PRICE_COLUMNS.items()}
            records[session] = market_row({
                **prices, "instrument": instrument, "market": market, "date": session, "currency": "CNY",
                "unit": "gram" if kind == "gold" else "index_point" if kind == "index" else "share",
                "basis": "raw", "source": f"AKShare/{endpoint}",
            })
    return [records[session] for session in sorted(records)]


def news(ak, instrument, since, until, limit=5):
    kind, _, code = route(instrument)
    if kind != "stock":
        raise ValueError("AKShare headline search here is limited to mainland stocks")
    time_zone = ZoneInfo(SHANGHAI)
    items = {}
    for row in rows(ak.stock_news_em(symbol=code)):
        raw_time = row.get("发布时间")
        url = row.get("新闻链接")
        title = row.get("新闻标题")
        if not (raw_time and url and title):
            continue
        published = datetime.fromisoformat(str(raw_time))
        if published.tzinfo is None:
            published = published.replace(tzinfo=time_zone)
        if not since <= published.astimezone(time_zone).date().isoformat() <= until:
            continue
        url = source_url(url)
        items[url] = {
            "instrument": instrument, "title": title, "url": url, "publisher": row.get("文章来源"),
            "published_at": timestamp(published.isoformat()), "source": "AKShare/stock_news_em",
        }
    return sorted(items.values(), key=lambda item: item["published_at"], reverse=True)[:limit]


def collect(instruments, since, until, *, include_news=False):
    results, errors, observations, headlines = [], [], [], []
    instruments = sorted({item.upper() for item in instruments})
    ak = client() if instruments else None
    for instrument in instruments:
        try:
            data = daily(ak, instrument, since, until)
            observations.extend(data)
            results.append({"instrument": instrument, "rows": len(data),
                            "latest_session": data[-1]["date"] if data else None})
        except Exception as error:
            errors.append({"instrument": instrument, "stage": "daily", "error": str(error)})
        if include_news:
            try:
                if route(instrument)[0] == "stock":
                    headlines.extend(news(ak, instrument, since, until))
            except Exception as error:
                errors.append({"instrument": instrument, "stage": "news", "error": str(error)})
    return {"results": results, "errors": errors, "observations": observations, "headlines": headlines}
