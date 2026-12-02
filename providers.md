# Market data providers

## Provider scripts and mixed batches

Use the same arguments with `yf_query.py` and `ak_query.py`. Symbols may be positional or supplied as repeated `--instrument` options. Both support `--type daily|quote|news`, with daily bars as the default. Dates are inclusive. Use `--since` and optionally `--until`, or a rolling `--days` window with optional `--until`. Quotes always return the latest available observation. Headlines use each provider's recent feed. Date filters and `--limit` narrow the output, while the feeds may omit older articles. AKShare headlines are available for mainland stocks.

```sh
uv run --locked --extra market python scripts/yf_query.py AAPL BTC-USD --days 7
uv run --locked --extra market python scripts/ak_query.py SH:600000 --type news --limit 5
uv run --locked --extra market python scripts/ak_query.py AAPL 0700.HK --days 7
uv run --locked --extra market python scripts/market_batch.py AAPL SH:510300 --days 7 --format csv
uv run --locked --extra market python scripts/market_batch.py --watchlist --days 7 --save
```

`market_batch.py` routes mixed symbols to their providers and may use `--watchlist` in place of explicit symbols. JSON includes per-symbol errors. Daily queries also support CSV, with errors on stderr. Add `--save` to archive daily rows to initialized storage, using `--data-dir` or `FINANCE_HOME`. Add `--extra tables` for XLSX or Parquet storage. Batch daily JSON accepts `--include-news` to return recent headlines alongside bars. Fiat pairs such as `HKD/CNY` support both `quote` and [daily historical FX](#historical-reference-fx). [Yahoo ticker news API](https://ranaroussi.github.io/yfinance/reference/api/yfinance.Ticker.get_news.html)

`yf_query.py`, `market_batch.py`, the scheduled collector, and the bundled quote and history scripts use AKShare's Sina daily history when Yahoo returns a rate-limit error (HTTP 429 or `YFRateLimitError`) for a supported US or Hong Kong stock. Use `ak_query.py` to select Sina directly. Sina accepts plain US tickers such as `AAPL` and standard HKD tickers such as `0700.HK`. The fallback preserves the requested instrument and labels the source as `AKShare/stock_us_hist_sina` or `AKShare/stock_hk_hist_sina`. A Sina quote is the latest completed daily close with its session date. Headlines and other Yahoo stock formats use their existing providers. [AKShare changelog](https://github.com/akfamily/akshare/blob/main/docs/changelog.md)

## Sina minute data

The built-in monitor tries Sina when the primary intraday source lacks complete coverage. For supported mainland stocks and ETFs, `CN_MarketDataService.getKLineData` on `quotes.sina.cn` returns CNY OHLCV and turnover. For plain US tickers such as `AAPL`, `US_MinKService.getMinK` on `stock.finance.sina.com.cn` returns USD OHLCV and turnover. Both use bar-end timestamps in the exchange timezone. The monitor first asks for five-minute bars and can also try 15- and 30-minute bars at close. Strategy checks apply the configured freshness limit. [Sina mainland minute feed](https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData?symbol=sh600519&scale=5&ma=no&datalen=5) · [Sina US minute feed](https://stock.finance.sina.com.cn/usstock/api/json_v2.php/US_MinKService.getMinK?symbol=aapl&type=5&___qn=3)

Hong Kong uses `HK_MinlineService.getMinline` on `quotes.sina.cn`. Sina takes a five-digit code such as `01810` for `1810.HK`. It provides recent sessions of HKD minute prices and a reported volume field. The archive records these as one-minute price points and preserves volume as supplied, with its unit unspecified. Open, high, low, turnover, and trade count stay blank. The monitor uses these points for price-only strategy checks. Use `monitor bars --instrument 1810.HK --date YYYY-MM-DD` to read the archived points. [Sina minute feed for 01810](https://quotes.sina.cn/hk/api/openapi.php/HK_MinlineService.getMinline?symbol=01810)

## Bundled tools

From the Skill directory:

```sh
uv run --locked --extra market python scripts/market_quote.py AAPL
uv run --locked --extra market python scripts/market_quote.py USD/ZAR
uv run --locked --extra market python scripts/market_series.py BTC-USD --days 30
uv run --locked --extra market python scripts/market_quote.py AAPL --save
uv run --locked --extra market python scripts/market_series.py BTC-USD --days 7 --save
```

Daily CSV columns are `date,open,high,low,close,adj_close,volume`. The end date excludes today in Shanghai for mainland instruments and today in UTC for Yahoo. Keep the provider's split-adjusted, distribution-adjusted and regular quote conventions distinct. Use a reported market timestamp or the bar date, and identify delays. The no-key FX endpoint provides current reference rates, generally updated daily. Historical valuations require a same-date historical FX source. Attribute rates when shown. [Yahoo history API](https://ranaroussi.github.io/yfinance/reference/yfinance.price_history.html) · [Rates by Exchange Rate API](https://www.exchangerate-api.com)

Use `--no-cache` for a one-off lookup without persistent provider caches. Otherwise, bundled quote caching uses `.cache/market-tracker/` in the command working directory. Both `finance.py track` and `market_watchlist.py` use the SQLite-backed watchlist. An old JSON watchlist can be previewed and imported through `finance.py track import-legacy`.

For Yahoo symbols, `--save` writes completed daily bars to the initialized storage directory (`FINANCE_HOME` or `--data-dir`). Quote output shows the latest quote, and its `archive` field identifies the completed bar saved. The history command keeps CSV on stdout and reports a Sina fallback on stderr. Sina uses unadjusted bars and leaves `adj_close` blank. The archive stores Yahoo's `Close` with its split convention and does not use the distribution-adjusted `Adj Close` for valuation. Add `--extra tables` if the configured archive is XLSX or Parquet.

## Historical reference FX

```sh
uv run --locked --extra market python scripts/market_batch.py HKD/CNY --type daily --since 2026-11-27 --until 2026-11-27 --save
```

The daily batch returns `fx_collection` and archives dated observations when `--save` is set. `HKD/CNY` first uses the CFETS central parity table published by SAFE, converting its CNY per 100 HKD to CNY per HKD. For gaps and other supported pairs, use the ECB's daily EUR reference rates. Cross rates use both legs from the same observation date. Source dates, rate direction and provenance are recorded in each row. Weekend and holiday gaps may remain. Keep `--type quote` for the latest ExchangeRate-API reference rate with its provider timestamp. [SAFE parity data and units](https://www.safe.gov.cn/safe/rmbhlzjj/) · [ECB daily reference rate API](https://data.ecb.europa.eu/help/api/data)

UnionPay International card reference rates are the last fallback for supported settlement currencies. Daily history checks up to 31 missing weekdays per request, newest first, and archives each returned rate under its published date. Query smaller date ranges for older gaps. For `--type quote`, if ExchangeRate-API fails, look back up to seven calendar days for a dated UnionPay rate and show its actual `price_date`. UnionPay uses the transaction currency as the first currency and the settlement currency as the second. Its card reference rate excludes issuer fees. Weekend rates carry over from Friday. [UnionPay exchange rate query](https://www.unionpayintl.com/en/rate/)

## Mainland China and gold through AKShare

Use the locked `market` extra. The same provider serves interactive requests and scheduled runs.

```sh
uv run --locked --extra market python scripts/finance.py market collect --instrument SH:600000 --since 2026-11-23 --until 2026-11-27
uv run --locked --extra market python scripts/finance.py market collect --instrument SH:000300 --instrument SH:510300 --instrument SGE:AU99.99
uv run --locked --extra market python scripts/finance.py market news --instrument SH:600000
```
`market collect` returns normalized rows, the latest session and any errors per instrument. The two dates are inclusive and default to an 11-day window ending on the current Shanghai date. Add `--save` after initializing storage to archive the rows. The bundled quote, series and watchlist entry points also route qualified mainland codes through AKShare. The latest quote is a daily observation with a session date. Treat an in-progress session accordingly.

The adapter uses `stock_zh_a_hist_em` for A-shares, `index_zh_daily_sina` for supported indices, `fund_etf_hist_em` for ETFs, and `spot_hist_sge` for `SGE:AU99.99`. Prices use the provider's unadjusted daily series. Index points, CNY per gram and share prices stay distinct. Treat stale sessions, holidays and missing symbols explicitly. Equity headline results from `stock_news_em` retain original titles and URLs; use exchange or issuer filings to verify material announcements. [AKShare](https://github.com/akfamily/akshare) · [CNINFO announcements](https://www.cninfo.com.cn/) · [SGE daily prices](https://www.sge.com.cn/sjzx/quotation_daily_new)

Track BTC and ETH as market indicators by default. Their prices and volumes describe market behavior; stronger liquidity claims need additional evidence. Include crypto in an investment policy only after verifying applicable jurisdiction and channel and obtaining user risk acceptance, an explicit target and a cap.

## Crypto spot and reference prices

Use `market_batch.py` for the automatic source order. The bundled quote and history scripts and `scheduled --collect` also use this order for recognized crypto pairs. Use `yf_query.py` for an explicit Yahoo lookup.

```sh
uv run --locked --extra market python scripts/market_batch.py BTC-USDT ETH-USD --type quote
uv run --locked --extra market python scripts/market_batch.py BTC-USDT ETH-USD --days 14 --format csv
```

The query tries `api.binance.com`, then `data-api.binance.vision`, Kraken, and CoinGecko. It preserves the requested quote currency. Use pairs such as `BTC-USD` and `BTC-USDT`, or qualify other pairs as `CRYPTO:BASE-QUOTE`. Results include their actual source. The endpoints read public data and use no exchange account credentials. [Binance public market data](https://developers.binance.com/en/docs/products/spot/rest-api) · [Kraken market data](https://docs.kraken.com/api-reference/market-data/get-ohlc-data)

Exchange daily bars cover completed UTC days. JSON shows the number of rows and first and latest available sessions so callers can spot incomplete coverage. A provider may return only part of the requested window. Kraken limits retrieval to its latest 720 entries, including the forming bar. CoinGecko supports mapped coin IDs, can use a Demo key from `COINGECKO_DEMO_API_KEY`, and serves aggregate reference prices. Its historical data are recorded as midnight UTC observations for the preceding UTC day, with no exchange OHLC or trading volume. Compare the recorded source and basis before using these prices in analysis. [CoinGecko Demo historical API](https://docs.coingecko.com/demo/reference/coins-id-market-chart-range)

## Basic harness search fallback

Use the bundled provider or declared MCP tool first. If it fails, returns stale data, or omits requested information, use the harness's basic search/browser when available. For instance, use the exchange's dated price page for a daily close, the issuer's filing for an announcement, or the central bank release for a policy change. Open the original page and verify the instrument, session or publication time, currency, unit, and price basis where relevant. Save the source URL and name the fallback source. Treat a search snippet or unsupported quote as a lead. If no verifiable replacement is available, preserve the coverage gap and continue with the remaining evidence.
