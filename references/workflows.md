# Local tools, reports and scheduled workflow

The examples below assume a confirmed data directory supplied as `FINANCE_HOME` or as `--data-dir /path` before the command. Start with `uv run --locked python scripts/finance.py status`. The examples abbreviate this script invocation to `finance.py`.

## Set up and update private records

- `init --language zh-Hans --market-format csv --confirm` creates a private SQLite database and a separate public report SQLite database. Use `xlsx` or `parquet` with `uv run --locked --extra tables` if selected. Ad hoc provider commands do not require initialization.
- `language ru --confirm` sets the default for subsequent generated content. A report or profile input may explicitly set its own language. Existing records retain their tags.
- `profile --input profile.json` previews validation. Repeat with `--confirm` after approval. Supply `document`, `base_currency`, `goals`, `horizon`, `risk_tolerance`, `loss_capacity`, `emergency_reserve`, `preferences`, `jurisdiction`, `timezone`, `trading_window`, and `response_time`. The optional `policy` object contains `weights`, `caps` and `drift_bps` in basis points. Weights total 10,000. A nonzero crypto weight also requires `crypto_risk_accepted: true` and a verified `crypto_channel`. `presets` shows the three illustration allocations.
- `track add SH:600000 --role watchlist` (or `--role holding`) stores symbol membership locally. Use `track import-legacy --input /path/to/watchlist.json` to preview a legacy JSON import, then `--confirm` to save. `mode exact` previews a switch and lists eligible symbols when leaving exact mode. On downgrade choose `--history retain` or `--history delete`, with optional `--keep-symbols` to record derived holdings without amounts. For approximate mode, `--approximate-input` accepts a user-reviewed interval snapshot. Add `--confirm` to apply the change. Backups, exports, tool logs and chat transcripts need separate review.
- `approximate --input ranges.json` accepts `as_of`, `currency`, `available_low`, `available_high`, `allocations` (asset class to two basis-point bounds) and optional `activity` entries with `month`, `asset_class`, `direction` and two amount bounds. Use `--confirm` to commit.
- `ledger import accounts|opening|events --input records.csv` previews a batch. Account fields are `id,alias`. Opening fields are `account_id,as_of,instrument,currency,asset_class,quantity`. Event fields are `account_id,external_id,occurred_at,event_type,instrument,currency,asset_class,quantity_delta,cash_delta,fee,transfer_id`. Timestamp includes offset. Quantity and gross cash deltas are signed; fees are positive cash deductions in that leg's currency. Use paired legs for transfers, keeping their shared ID. Confirm with `--confirm`. CSV, XLSX, Parquet and JSON arrays are accepted. Export uses `ledger export events --input /absolute/path/events.csv --confirm`.
- `portfolio --as-of YYYY-MM-DD` uses archived same-date raw prices in the recorded product unit, and same-date reference observations whose instrument is `foreign/base` and unit is `quote_per_base`. Conflicting prices require review. Override with `--valuation valuation.json` containing the same `as_of`, `prices` keyed by instrument then quote currency and `fx_to_base` keyed by foreign currency. Incomplete coverage blocks amount suggestions. Exact detail goes to the local user only when requested.

## Import and retrieve public evidence

Send market rows as a JSON array on stdin via `market ingest --input -`, or provide a CSV, XLSX or Parquet file. Required row keys are `instrument,market,date,currency,unit,basis,source,close`; optional keys are `open,high,low,volume,volume_unit,observed_at,source_url`. Prices are decimal strings. Preserve market date, source label, units and raw versus adjusted data. Provide `source_url` when importing data verified through basic search. Example:

```json
[{"instrument":"SH:600000","market":"SH","date":"2026-11-27","currency":"CNY","unit":"share","basis":"raw","source":"AKShare/stock_zh_a_hist_em","close":"10.25"}]
```

`report ingest --input -` accepts one report. Tool integrations may wrap a market array as `{"schema_version":1,"rows":[...]}`. For a report object, `schema_version` defaults to `1`. Use standardized English kinds and canonical topic/entity IDs. Generate the title, short summary and keywords in the chosen language. Source titles and quoted passages retain their language. Save full source text only when permitted. For example:

```json
{
  "kind":"central_bank",
  "title":"央行动态",
  "summary":"示例：公告讨论准备金政策。",
  "source_language":"zh-Hans",
  "content_language":"zh-Hans",
  "published_at":"2026-11-27",
  "tags":["reserve_requirement_cut"],
  "entities":["pboc"],
  "keywords":["降准"],
  "sources":[{"url":"https://www.pbc.gov.cn/","source_language":"zh-Hans"}]
}
```

Pass a stable `key` for a digest, or allow a source URL to identify it. Optional `sections` contain `heading` and `body`. `report search --query 'RRR cut' --kind central_bank --since 2026-11-01` can retrieve the example through its canonical topic. Use `report alias tag reserve_requirement_cut 'снижение нормы резервирования'` to register another spelling. Open only the needed passages with `report get ID --section N`. Use `--private` for an explicitly private report, including reports derived from a portfolio. Never transfer such reports to the public store or external research tools.

Start with the bundled or declared tool listed in [the provider reference](../providers.md). If coverage is inadequate, both workflows may use another enabled, read-only tool or Skill or the harness's basic search/browser. Query only public parameters. Open and verify the original source before importing search findings. Map confirmed values into the market envelope, or record a public method, conclusion and citations as an analysis report. Preserve limitations and avoid extrapolating omitted measurements.

## Scheduled brief

For session-aware polling, strategy evaluations, lunch and close briefs, and event reminders, use [session monitoring](monitoring.md).

Set up a recurring agent task in your harness and direct its output to a private destination accessible only to your household. You can use this prompt for the task.

> Use finance for the end-of-day briefing in my configured data directory. Collect public prices and news for tracked markets, archive evidence, run the scheduled analysis and reply with a redacted brief in my saved language.

1. Check `status`; stop collection with a setup report if uninitialized. Use the configured market calendars and user response window. Run `uv run --locked --extra market python scripts/finance.py scheduled --as-of YYYY-MM-DD --collect` with the confirmed data directory. Mainland symbols use AKShare, which also returns equity headlines. Other tracked equity tickers such as `AAPL` and `0700.HK` start with yfinance. Crypto pairs such as `BTC-USD` and `BTC-USDT` use the [crypto provider sequence](../providers.md#crypto-spot-and-reference-prices). Review coverage, errors and source in `crypto_collection`. For the last completed UTC crypto day, use the previous UTC date as `--as-of`. Supported US and Hong Kong stocks switch to AKShare's Sina daily history if Yahoo rate-limits the request. The `yahoo_collection` field lists the latest archived session and actual source and per-symbol errors. Explicitly tracked or requested fiat pairs are collected as dated reference rates in `fx_collection`. Wait for an exchange session to finish before expecting that day's Yahoo bar. If the archive format is XLSX or Parquet, also add `--extra tables`.
2. Collect remaining public market observations and official announcements as needed. Archive verified evidence using the commands above. Run `scheduled --as-of YYYY-MM-DD` to rebuild the redacted assessment from the refreshed archive when needed. Use `market history` and `report search` to compare previous observations. Keep market dates, publication times and source links, and explain any data gaps.
3. Render a short brief in the saved language with confirmed developments, what warrants review and why, and relevant market hours. Prefer explicit policy deviations or new material announcements over unsupported price predictions. Archive public-only digest content with a stable date key. Store any retained personalized output in the private report library.

Use repeated `--instrument` to limit a scheduled run to an explicit list, `--days` to set the rolling window, and `--no-news` for prices only. The mixed [batch script](../providers.md#provider-scripts-and-mixed-batches) can also run directly in a scheduler or interactive session when only the market output is needed.
