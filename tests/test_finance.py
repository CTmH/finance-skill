import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
from decimal import Decimal
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "finance.py"
DAY = "2026-11-27"


class FinanceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / "finance"

    def run_finance(self, *args, data=None, fails=False):
        response = subprocess.run(
            [sys.executable, str(SCRIPT), "--data-dir", str(self.home), *args],
            input=json.dumps(data, ensure_ascii=False) if data is not None else None,
            text=True, capture_output=True, timeout=20,
        )
        if fails:
            self.assertNotEqual(response.returncode, 0, response.stdout)
            return response.stderr
        self.assertEqual(response.returncode, 0, response.stderr)
        return json.loads(response.stdout)

    def test_setup_and_reports(self):
        self.assertEqual(self.run_finance("scheduled", "--as-of", DAY)["status"], "needs_setup")
        self.assertFalse(self.home.exists())
        self.run_finance("init", "--language", "ru", "--confirm")
        report = {
            "kind": "central_bank", "title": "Решение центрального банка", "summary": "Снижение резервных требований.",
            "sources": [{"url": "https://example.org/release", "title": "央行公告"}],
            "source_language": "zh-Hans", "tags": ["reserve_requirement_cut"], "entities": ["pboc"],
            "sections": [{"heading": "原文", "body": "央行降准，关注黄金。"}],
            "published_at": DAY,
        }
        result = self.run_finance("report", "ingest", "--input", "-", data=report)
        self.assertEqual(result["revision"], 1)
        for term in ("RRR cut", "降准", "黄金", "PBoC RRR cut", "reserve requirement reduction"):
            result = self.run_finance("report", "search", "--query", term)
            self.assertEqual(result[0]["content_language"], "ru")
        self.assertTrue(self.run_finance("report", "search", "--tag", "RRR cut", "--entity", "人民银行"))
        self.run_finance("language", "en", "--confirm")
        self.assertTrue(self.run_finance("report", "ingest", "--input", "-", data={**report, "content_language": "ru"})["reused"])
        revised = self.run_finance("report", "ingest", "--input", "-",
                                   data={**report, "content_language": "ru", "summary": "Обновлено."})
        self.assertEqual(revised["revision"], 2)
        self.assertEqual(self.run_finance("report", "get", str(revised["id"]), "--section", "0")["sections"][0]["body"],
                         "央行降准，关注黄金。")

    def add_profile(self):
        data = dict.fromkeys(("goals", "horizon", "risk_tolerance", "loss_capacity", "emergency_reserve",
                              "preferences", "jurisdiction", "trading_window", "response_time"), "Example")
        data.update(document="Example", base_currency="USD", timezone="Europe/Moscow",
                    policy={"weights": {"cash": 5000, "stock": 5000}, "drift_bps": 200})
        self.assertTrue(self.run_finance("profile", "--input", "-", data=data)["preview"])
        self.assertIsNone(self.run_finance("profile"))
        self.run_finance("profile", "--input", "-", "--confirm", data=data)

    def test_global_mode_and_ledger(self):
        self.run_finance("init", "--language", "en", "--confirm")
        self.add_profile()
        self.run_finance("mode", "approximate", "--confirm")
        self.run_finance("approximate", "--input", "-", "--confirm", data={
            "as_of": DAY, "currency": "USD", "available_low": "400", "available_high": "550",
            "allocations": {"stock": [6000, 7000], "cash": [3000, 4000]},
        })
        draft = self.run_finance("scheduled", "--as-of", DAY)
        statuses = {row["asset_class"]: row["status"] for row in draft["portfolio"]["allocations"]}
        self.assertEqual(statuses, {"cash": "below", "stock": "above"})
        self.assertNotIn("available_cash_range", draft["portfolio"])
        self.run_finance("mode", "exact", "--confirm")
        args = ("ledger", "import", "accounts", "--input", "-", "--confirm")
        account = {"id": "example", "alias": "private household account"}
        self.run_finance(*args, data=[account])
        self.assertEqual(self.run_finance(*args, data=[account])["duplicates"], 1)
        self.run_finance(*args, data=[{"id": "transient", "alias": "Transient"}, {**account, "alias": "Conflict"}], fails=True)
        self.assertEqual(self.run_finance(*args, data=[{"id": "transient", "alias": "Transient"}])["inserted"], 1)
        self.run_finance("ledger", "import", "opening", "--input", "-", "--confirm", data=[
            {"account_id": "example", "as_of": DAY, "instrument": "USD", "currency": "USD", "asset_class": "cash", "quantity": "1000"},
            {"account_id": "example", "as_of": DAY, "instrument": "US:TEST", "currency": "USD", "asset_class": "stock", "quantity": "2"},
        ])
        self.run_finance("market", "ingest", "--input", "-", data=[{
            "instrument": "US:TEST", "market": "US", "date": DAY, "currency": "USD", "unit": "share",
            "basis": "raw", "source": "Fixture", "close": "200",
        }])
        report = self.run_finance("portfolio", "--as-of", DAY)
        self.assertEqual(report["total_value_base"], "1400")
        events = ("ledger", "import", "events", "--input", "-", "--confirm")
        event = {"account_id": "example", "external_id": "trade", "occurred_at": DAY + "T23:00:00+03:00",
                 "event_type": "buy", "currency": "USD", "instrument": "US:TEST", "asset_class": "stock",
                 "quantity_delta": "1.0", "cash_delta": "-195", "fee": "5"}
        self.run_finance(*events, data=[event])
        self.assertEqual(self.run_finance(*events, data=[{**event, "quantity_delta": "1"}])["duplicates"], 1)
        late = {**event, "external_id": "late", "occurred_at": "2026-11-28T00:10:00+03:00"}
        self.run_finance(*events, data=[late])
        for extension in ("csv", "xlsx", "parquet"):
            dest = str(self.home / f"exports.{extension}")
            self.run_finance("ledger", "export", "events", "--input", dest, "--confirm")
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(Path(dest).stat().st_mode), 0o600)
            replay = self.run_finance("ledger", "import", "events", "--input", dest)
            self.assertEqual(replay, {"preview": True, "inserted": 0, "duplicates": 2})
        revised = self.run_finance("portfolio", "--as-of", DAY)
        allocations = {item["asset_class"]: Decimal(item["value_base"]) for item in revised["allocations"]}
        self.assertEqual(allocations, {"stock": 600, "cash": 800})
        self.assertNotIn("total_value_base", self.run_finance("scheduled", "--as-of", DAY)["portfolio"])
        private = self.run_finance("report", "ingest", "--input", "-", "--private", data={
            "kind": "analysis", "title": "Exact", "summary": "Private example", "sources": [],
        })
        self.run_finance("report", "get", str(private["id"]), fails=True)
        self.run_finance("mode", "approximate", "--history", "retain", "--confirm")
        self.run_finance("report", "get", str(private["id"]), "--private", fails=True)
        self.run_finance("mode", "exact", "--confirm")
        self.run_finance("report", "get", str(private["id"]), "--private")
        self.assertTrue(self.run_finance("report", "search", "--query", "Private example", "--private"))
        self.run_finance("mode", "privacy", "--history", "delete", "--confirm")
        self.run_finance("mode", "exact", "--confirm")
        self.run_finance("report", "get", str(private["id"]), "--private", fails=True)
        self.assertFalse(self.run_finance("report", "search", "--query", "Private example", "--private"))
        self.assertEqual(self.run_finance("portfolio", "--as-of", DAY)["status"], "incomplete_valuation")

    def test_market_round_trips(self):
        row = {"instrument": "SH:600000", "market": "SH", "date": DAY, "currency": "CNY",
               "unit": "share", "basis": "raw", "source": "Fixture", "close": "10.25"}
        for style in ("csv", "xlsx", "parquet"):
            with self.subTest(style=style):
                self.home = self.home.parent / style
                self.run_finance("init", "--language", "en", "--market-format", style, "--confirm")
                for _ in range(2):
                    self.run_finance("market", "ingest", "--input", "-", data=[row, {**row, "source": "Other"}])
                records = self.run_finance("market", "history", "--instrument", "SH:600000")
                self.assertEqual(len(records), 2)
                self.assertTrue(all(record["close"] == "10.25" for record in records))

    def test_akshare_and_external_evidence(self):
        import pandas as pd

        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        import finance
        import finance_crypto
        import finance_fx_history as fx
        import finance_yahoo
        from yfinance.exceptions import YFRateLimitError

        ak = Mock()
        ak.stock_zh_a_hist_em.return_value = pd.DataFrame([
            {"日期": "2026-11-26", "收盘": "10.0"}, {"日期": DAY, "收盘": "11.00"},
        ])
        ak.stock_news_em.return_value = pd.DataFrame([{
            "新闻标题": "示例标题", "新闻链接": "https://example.org/announcement",
            "发布时间": DAY + " 16:00:00", "文章来源": "Example",
        }])
        ak.fund_etf_hist_em.side_effect = TimeoutError("upstream timeout")
        ak.stock_hk_hist_sina.return_value = pd.DataFrame([{"date": DAY, "close": 420}])

        def yahoo_history(symbol, *args, **kwargs):
            if symbol == "AAPL":
                raise TimeoutError("Yahoo upstream timeout")
            if symbol == "0700.HK":
                raise YFRateLimitError()
            self.fail(f"Unexpected Yahoo history request for {symbol}")

        def crypto_data(url, params):
            if "binance" in url:
                raise ValueError("pair unavailable")
            self.assertTrue(url.endswith("/OHLC"))
            self.assertEqual(params["pair"], "XBTUSD")
            days = [datetime(2026, 11, day, tzinfo=timezone.utc) for day in (27, 28)]
            return {"error": [], "result": {"XXBTZUSD": [
                [int(day.timestamp()), "95", "102", "93", "100", "95", "8", 3] for day in days
            ]}}

        def direct(*args):
            rate = fx.observation("USD", "ZAR", DAY, "18", fx.ECB_CROSS_SOURCE, fx.ECB_URL)
            with patch.object(finance.cn_market, "client", return_value=ak):
                with (patch.object(finance_yahoo, "daily_history", side_effect=yahoo_history),
                      patch.object(finance_crypto, "get_json", side_effect=crypto_data),
                      patch.object(fx, "historical", return_value=[rate])):
                    return finance.run(finance.parser().parse_args(["--data-dir", str(self.home), *args]))

        look_up = direct("market", "collect", "--instrument", "SH:600000", "--until", DAY)
        self.assertFalse(self.home.exists())
        self.assertEqual(look_up["observations"][-1]["source"], "AKShare/stock_zh_a_hist_em")
        headline = direct("market", "news", "--instrument", "SH:600000", "--until", DAY)[0]
        self.assertEqual(headline["published_at"], DAY + "T08:00:00+00:00")
        self.run_finance("init", "--language", "en", "--confirm")
        saved = direct("market", "collect", "--instrument", "SH:600000", "--until", DAY, "--save")
        self.assertEqual(saved["archive"]["received_unique"], 2)
        self.run_finance("market", "ingest", "--input", "-", data=[{
            "instrument": "SGE:AU99.99", "market": "SGE", "date": DAY, "currency": "CNY", "unit": "gram",
            "basis": "raw", "source": "Shanghai Gold Exchange", "source_url": "https://www.sge.com.cn/sjzx/quotation_daily_new",
            "close": "760",
        }])
        analysis = {"kind": "analysis", "title": "Industry evidence", "summary": "Third-party observation.",
                    "published_at": DAY, "sources": [{"url": "https://example.org/source"}]}
        self.run_finance("report", "ingest", "--input", "-", data=analysis)
        brief = self.run_finance("scheduled", "--as-of", DAY)
        self.assertEqual(brief["market_changes"][0]["change_pct"], "10")
        self.assertEqual(brief["public_reports"][0]["title"], analysis["title"])
        gold = next(row for row in brief["public_observations"] if row["market"] == "SGE")
        self.assertEqual(gold["source_url"], "https://www.sge.com.cn/sjzx/quotation_daily_new")
        self.run_finance("track", "add", "SH:600000")
        self.run_finance("track", "add", "SH:510300")
        self.run_finance("track", "add", "BTC-USD")
        self.run_finance("track", "add", "AAPL")
        self.run_finance("track", "add", "0700.HK")
        self.run_finance("track", "add", "USD/ZAR")
        brief = direct("scheduled", "--as-of", DAY, "--collect")
        self.assertEqual(brief["mainland_collection"]["errors"][0]["instrument"], "SH:510300")
        self.assertEqual(brief["mainland_collection"]["headlines"], [headline])
        self.assertEqual(brief["yahoo_collection"]["errors"][0]["instrument"], "AAPL")
        self.assertEqual(brief["fx_collection"]["archive"]["received_unique"], 1)
        repeat = direct("scheduled", "--as-of", DAY, "--collect")
        self.assertEqual(repeat["public_observations"], brief["public_observations"])
        self.assertEqual([item["instrument"] for item in repeat["public_observations"]],
                         ["0700.HK", "BTC-USD", "SH:600000", "USD/ZAR"])
        self.assertEqual(repeat["public_observations"][0]["source"], "AKShare/stock_hk_hist_sina")
        self.assertEqual(repeat["public_observations"][1]["unit"], "coin")
        self.assertEqual(repeat["crypto_collection"]["results"][0]["source"], "Kraken Spot")
        ak.stock_hk_hist_sina.assert_called_with(symbol="00700", period="daily", adjust="")
        overrides = direct("scheduled", "--as-of", DAY, "--collect", "--instrument", "SH:600000", "--days", "1", "--no-news")
        self.assertEqual(overrides["mainland_collection"]["headlines"], [])
        self.assertEqual(overrides["yahoo_collection"]["results"], [])
        self.assertEqual([row["instrument"] for row in overrides["public_observations"]], ["SH:600000"])

    def test_historical_fx_uses_dated_parity_and_same_day_ecb_legs(self):
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        import finance_fx_history as fx
        import finance_market as market
        import finance_unionpay as unionpay
        from market_batch import collect

        parity = Mock(content='''<table><tr><th>日期</th><th>港元</th></tr>
        <tr><td>2026-11-27</td><td>85.580</td></tr></table>'''.encode())
        ecb = Mock(status_code=200, content=b"""CURRENCY,CURRENCY_DENOM,TIME_PERIOD,OBS_VALUE
CNY,EUR,2026-11-25,7.2
CNY,EUR,2026-11-26,7.2
HKD,EUR,2026-11-26,8
CNY,EUR,2026-11-27,7
HKD,EUR,2026-11-27,8
""")
        missing = Mock(status_code=404)
        with patch("requests.get", side_effect=[parity, ecb, missing]) as requester:
            batch = collect(["HKD-CNY", "HKD/CNY"], "daily", "2026-11-25", DAY)
        rates = batch["fx_collection"]["observations"]
        self.assertEqual([(row["date"], row["close"], row["source"]) for row in rates], [
            ("2026-11-26", "0.9", fx.ECB_CROSS_SOURCE), (DAY, "0.8558", fx.CFETS_SOURCE),
        ])
        self.assertEqual(requester.call_args_list[0].kwargs["params"]["endDate"], DAY)
        self.assertEqual(requester.call_args_list[1].args[0], fx.ECB_URL + "D.CNY+HKD.EUR.SP00.A")
        self.assertEqual(requester.call_args_list[2].args[0], unionpay.DATA_URL + "20261125.json")
        self.assertEqual(len(batch["fx_collection"]["results"]), 1)
        self.run_finance("init", "--language", "en", "--confirm")
        market.ingest(self.home, rates, "csv")
        self.assertEqual(market.valuation(market.same_day(self.home, "csv", DAY), DAY, "CNY")["fx_to_base"],
                         {"HKD": "0.8558"})
        self.assertEqual(market.same_day(self.home, "csv", "2026-11-25"), [])

    def test_unionpay_card_rate_is_a_dated_fx_fallback(self):
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        import finance_fx_history as fx
        import finance_quote
        import finance_unionpay as unionpay
        from zoneinfo import ZoneInfo

        response = Mock(status_code=200)
        response.json.return_value = {"exchangeRateJson": [
            {"transCur": "CNY", "baseCur": "HKD", "rateData": "1.17"},
            {"transCur": "HKD", "baseCur": "CNY", "rateData": "0.854321"},
        ]}
        with (patch.object(fx, "cfets_hkd_cny", side_effect=TimeoutError),
              patch.object(fx, "ecb_rates", return_value={}),
              patch("requests.get", return_value=response) as transport):
            row, = fx.historical("HKD", "CNY", DAY, DAY)
        self.assertEqual(row["source"], unionpay.SOURCE)
        self.assertEqual((row["date"], row["close"], row["currency"]), (DAY, "0.854321", "CNY"))
        transport.assert_called_once()
        with (patch.object(finance_quote, "exchange_rate_api_quote", side_effect=TimeoutError),
              patch.object(unionpay, "datetime") as clock,
              patch("requests.get", return_value=response) as transport):
            clock.now.return_value = datetime(2026, 11, 29, tzinfo=ZoneInfo("Asia/Shanghai"))
            quote = finance_quote.fetch_fx("HKD", "CNY", use_cache=False)
        self.assertEqual((quote.price, quote.extra["price_date"], quote.asof_unix), (0.854321, DAY, None))
        self.assertEqual(transport.call_args.args[0], unionpay.DATA_URL + "20261127.json")

    def test_sina_daily_and_quote_fallback(self):
        import pandas as pd
        from requests import HTTPError, Response
        from yfinance.exceptions import YFRateLimitError

        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        import finance_akshare as ak
        from market_query import query

        sina = Mock()
        sina.stock_us_hist_sina.return_value = pd.DataFrame([
            {"date": "2020-01-03", "close": 120},
            {"date": "2020-01-02", "open": 110, "close": 115, "volume": 100},
        ])
        before_close = datetime(2020, 1, 3, 19, tzinfo=timezone.utc)
        bars = ak.sina_daily(sina, "AAPL", "2020-01-02", "2020-01-03", now=before_close)
        self.assertEqual([bar["date"] for bar in bars], ["2020-01-02"])
        self.assertEqual(bars[0]["currency"], "USD")
        self.assertEqual(bars[0]["basis"], "raw")
        yahoo = Mock()
        yahoo.Ticker.return_value.history.side_effect = YFRateLimitError()
        with patch.object(ak, "client", return_value=sina) as fallback:
            daily = query("yfinance", ["AAPL", "BTC-USD"], "daily", "2020-01-02", "2020-01-03", client=yahoo)
            self.assertEqual(daily["results"][0]["source"], "AKShare/stock_us_hist_sina")
            self.assertEqual(daily["errors"][0]["instrument"], "BTC-USD")
            fallback.assert_called_once_with()
            with patch.object(ak, "sina_daily", return_value=bars):
                quote = query("yfinance", ["AAPL"], "quote", None, None, client=yahoo, use_cache=False)
            self.assertEqual(quote["quotes"][0]["price"], 115)
            self.assertEqual(quote["quotes"][0]["extra"]["price_type"], "daily_bar_close")
            self.assertIsNone(quote["quotes"][0]["asof_unix"])
            response = Response()
            response.status_code = 429
            yahoo.Ticker.return_value.history.side_effect = HTTPError(response=response)
            sina.stock_us_hist_sina.side_effect = TimeoutError("upstream timeout")
            failed = query("yfinance", ["AAPL"], "daily", "2020-01-02", "2020-01-03", client=yahoo)
            self.assertIn("Sina fallback failed: upstream timeout", failed["errors"][0]["error"])

    def test_crypto_fallback_uses_exact_pair_and_distinguishes_reference_data(self):
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        import finance_crypto as crypto
        from market_batch import collect

        with patch.object(crypto, "get_json", side_effect=[
            TimeoutError("Binance main unavailable"), [{"price": "100", "time": 15000}],
        ]) as request:
            quoted = collect(["BTC-USDT"], "quote", None, None)["crypto_collection"]["quotes"][0]
        self.assertEqual(quoted["currency"], "USDT")
        self.assertEqual(quoted["asof_unix"], 15)
        self.assertEqual([call.args[0] for call in request.call_args_list],
                         [f"{host}/api/v3/trades" for host in crypto.BINANCE])
        self.assertEqual([call.args[1]["symbol"] for call in request.call_args_list], ["BTCUSDT", "BTCUSDT"])

        end = datetime.now(timezone.utc).date() - timedelta(days=1)
        day = (end - timedelta(days=1)).isoformat()
        with patch.object(crypto, "get_json", side_effect=[
            TimeoutError(), TimeoutError(), {"error": ["EQuery:Unknown asset pair"]},
            {"prices": [[crypto.midnight(end) * 1000, 99]]},
        ]) as request:
            record, = crypto.market_data("BTC-USD", day, day)
        self.assertEqual((record["date"], record["currency"], record["basis"]), (day, "USD", "reference"))
        self.assertEqual((record["source"], record["open"], record["volume"]), ("CoinGecko", "", ""))
        self.assertEqual([call.args[1]["symbol"] for call in request.call_args_list[:2]], ["BTCUSD", "BTCUSD"])
        self.assertEqual(request.call_args_list[2].args[1]["pair"], "XBTUSD")
        self.assertEqual(request.call_args_list[3].args[1]["vs_currency"], "usd")

    def test_yahoo_archive_requires_completed_session(self):
        import pandas as pd

        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        from finance_yahoo import archive_rows

        frame = pd.DataFrame([{"date": pd.Timestamp(DAY).date(), "open": 110, "high": 120,
                               "low": 100, "close": 115, "volume": 20}])
        metadata = {"currency": "GBp", "instrumentType": "EQUITY", "exchangeTimezoneName": "Europe/London",
                    "currentTradingPeriod": {"regular": {"start": datetime.fromisoformat(DAY + "T08:00:00+00:00"),
                                                         "end": datetime.fromisoformat(DAY + "T16:30:00+00:00")}}}
        before_close = datetime.fromisoformat(DAY + "T16:00:00+00:00")
        after_close = datetime.fromisoformat(DAY + "T17:00:00+00:00")
        self.assertEqual(archive_rows("VOD.L", frame, metadata, now=before_close), [])
        archived = archive_rows("VOD.L", frame, metadata, now=after_close)
        self.assertEqual((archived[0]["currency"], archived[0]["close"], archived[0]["unit"]), ("GBP", "1.15", "share"))


if __name__ == "__main__":
    unittest.main()
