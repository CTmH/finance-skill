# Session monitoring and event research

Set the same confirmed finance data directory for every call. Run commands in the Skill directory with `uv run --locked --extra market python scripts/finance.py`. Add `--extra tables` for XLSX or Parquet. The examples abbreviate this command as `finance.py`.

## Configure the monitored instruments

`monitor config` shows the configuration. By default, monitoring follows the stored watchlist and holding tickers. Preview updates with `monitor configure --input -`, then repeat with `--confirm` after the user approves. Only provide settings to change.

```json
{
  "instruments": ["SH:600000", "0700.HK", "AAPL", "BTC-USD"],
  "interval_minutes": 15,
  "close_bar_minutes": 5,
  "research_hours": 6,
  "max_age_minutes": 10,
  "daily_lookback": 20,
  "event_days": 30,
  "event_hours": 24,
  "topics": ["semiconductors", "federal_reserve"],
  "crypto_alert_window": {"timezone": "Europe/Moscow", "start": "08:00", "end": "23:00"}
}
```

The numbers above are the defaults. Set `interval_minutes` for intraday collection and `research_hours` for off-hours deep research. The research schedule has a rolling 24-hour limit, which also applies to existing settings above 24 hours. Set `close_bar_minutes` to a multiple of 5 from 5 through 1440. This controls the OHLCV bars in the close workflow. Previewing, saving, or viewing a close interval over 60 minutes returns a warning because the workflow already archives a separate daily bar. An empty instrument list follows tracked symbols. A null crypto alert window permits alerts at all hours. The window accepts an IANA timezone and can cross midnight.

Set one natural-language strategy per instrument with `strategy set AAPL --input -`. Example input is `{"body":"Request a review if the latest completed closing price has crossed above my specified level and the prior complete bar closed below it. Use compatible regular-session bars. If the level is not defined or evidence is missing, wait.","language":"en"}`. Use the user's actual conditions and language. Preview first, then repeat with `--confirm`. Read the current version with `strategy show AAPL`, add `--history` for revisions, or use `strategy disable AAPL --confirm` after user approval.

## Run the scheduled work

Register the [trading and research jobs](#register-the-cron-jobs) from an ordinary user session or the scheduler management interface. The jobs can run independently. Use the same confirmed finance data directory for both.

1. Run the scoped `monitor tick` command for the current job. Process its `tasks`, `issues`, `pending_evaluations`, and `pending_alerts`. Use `monitor collect --task ID` for due tasks. Handle expiring intraday work first within the trading job. Keep calendar gaps visible when reporting coverage.
2. Evaluate packets only when the observation has `strategy_status: evaluate` or the packet is in `pending_evaluations`. Review the current and historical evidence against the user's strategy. Submit `monitor decide --evaluation ID --input -` with `{"status":"met|not_met|insufficient_evidence","reason":"Explain the condition and the evidence","evidence":[]}`, using one status. Reference completed bars by the supplied `end_at` strings and daily data by their `date`. A `met` decision requires both the current bar and historical evidence. Use `insufficient_evidence` for unclear rules, unavailable inputs, questionable timestamps or uncovered history. A continued match is quiet until a later observation establishes that the conditions cleared. Keep strategy text and personalized assessments local. Never include either in external data queries.
3. For a lunch, close or research task, use the returned source list and headlines to collect relevant public evidence. Read `upcoming` and the archive coverage before rendering the brief. A lunch brief covers the morning price and turnover, relevant reports and afternoon events. A close brief covers the session, recorded strategy matches, price, volume, events and missing data. Prefer the source's final daily close when late auctions are outside the minute-bar session. A research brief highlights new material developments and upcoming events. Ingest public evidence through `report ingest` or `event ingest`. Finish with `monitor finish --task ID --input -`, passing `summary`, `coverage` and optionally `language` and `report_ids`. Record each checked source with a source label, a status of `checked`, `unavailable` or `not_checked`, and optional `detail`. For a research task with no change, pass `"changed":false` and an empty summary. An incomplete close task can be retried after 30 minutes. A partial brief may be followed by one complete brief.
4. Rerun the same scoped `monitor tick` after finishing tasks to read their pending alerts. The unscoped `monitor alerts` is available for interactive inspection. Send authorized notifications through the configured private destination using the returned ID as the delivery deduplication key, then call `monitor ack --id ID` after successful delivery. Review the source and timestamp before acting on any trade review. A failed delivery can be retried by its original ID. The Skill does not connect to a trading account.

### Register the cron jobs

**Trading collection.** Before the first segment, enable one short-interval job per market for the selected exchange trading date. Set its cadence to the configured `interval_minutes` (15 by default) or shorter. Leave it active through lunch and the first regular run at or after the exchange's final close. That run switches to the full-day archive and summary. Use separate jobs for markets whose schedules differ. For continuously monitored crypto use `--market CRYPTO` without a date. Its daily close uses UTC, and it does not generate a stop reminder.

> Run `monitor tick --mode trading --market SH --session-date YYYY-MM-DD` for my confirmed data directory. Use the supplied exchange date. Process due market tasks and strategy evaluations. Import configured external bars before collection. Produce one lunch brief when due. After final close archive the day, save the close summary with `monitor finish`, and rerun the same scoped tick. Deliver its alerts privately and acknowledge them. When a `trading_stop` alert arrives, identify the market and date and remind me to disable that job. If the archive is partial, explain the gaps and the option to keep the job for a 30-minute retry. Send only briefs and alerts. Keep them brief. Otherwise stay silent.

For an A-share trading day, a 15-minute cadence aligned to the quarter-hour collects at 09:45, delivers the lunch brief at 11:30, and starts the close brief at 15:00, all in Beijing time. Pin the exchange trading date even when the first segment starts on the previous civil day. Half-day closes, closing auctions, and night-session snapshots follow the exchange calendar.

**Deep research.** Set `research_timezone` to the user's IANA timezone with `monitor configure --input -`. Set `research_cron_times` and `trading_day_reminder_time` if needed. Their defaults are `["03:00","09:00","15:00","21:00"]` and `"22:00"`. Register one recurring job in that timezone at the configured times, for example `0 3,9,15,21 * * *` for the defaults. Keep both schedules aligned when editing them. At least one configured time must be strictly before the cutoff. The research job independently handles event reminders and the latest due daily FX archive, whose reference cutover is 17:00 UTC on weekdays.

> Run `monitor tick --mode research` for my confirmed data directory. Process only its due research and FX tasks and its scoped alerts. Research should cover market developments, upcoming events and missing exchange calendars. When subagents are available, follow the parallel research workflow below. Gather their findings, then save completed research with `monitor finish`. On a `market_open_reminder`, list the selected instruments that open or resume tomorrow in my timezone and give their local opening times and exchange dates. List continuous crypto separately. Verify unknown calendars through official sources and label gaps that remain. Deliver results privately and acknowledge alerts. Send only briefs and alerts. Keep them brief. Otherwise stay silent.

Research eligibility follows its configured cadence regardless of exchange hours or any trading collection job. Use the last configured slot before the rolling 24-hour deadline if the normal cadence would miss it. Gaps in the actual cron schedule or downtime can delay execution past that deadline. The opening reminder is independent of research eligibility. The last configured slot strictly before 22:00 is 21:00 by default. A later run on the same local date can catch up a missed reminder.

Both workflows can be due at the same time. On a scheduler that runs jobs serially, a research run can delay the trading run.

Disable any prior combined automation from the scheduler interface and replace it with the scoped jobs.

## Verify the next trading day and major events

Use the research task's `calendar_review` and `event_review` on every off-hours research run. Treat the next trading date as the next trading day after `after_date` in the exchange's timezone. A `local_candidate` comes from the local calendar and still needs checking. When the result is `needs_verification`, start with the first uncovered date and consult the official calendar and recent exchange notices. Check both the reopening date and any shortened trading hours. Crypto is marked `continuous`.

Use the Harness search or browser to open the exchange notice or event organizer's page. Search by exchange and the year of the date being checked if an archived notice has expired. Check important central bank meetings, policy meetings, elections and earnings within the indicated review window, including when calendar feeds report success. If the automated feed fails, verify the primary page directly. Record source URLs, verified dates and gaps in `monitor finish` coverage. Include the next trading day and nearest relevant events in any delivered research brief. Where the evidence is unavailable or conflicts, report the date as pending.

For a verified exchange change, import the affected dates with `monitor calendar-import --input -`. Supply the official `source` and optional offset-aware `verified_at`. Include verified closed dates before the next open day whenever the local calendar has a gap. Use `--confirm` only within the user's approved calendar-update scope. For SGE daily-only entries, use an empty `segments` array with `final_close` for a trading day. For an event update, use `event ingest` with the same occurrence ID. Run `monitor tick --mode research` again if the verified event change should be evaluated for an immediate notice.

## Exchange calendars and prices

Built-in regular-session holiday coverage is A shares for 2026, Hong Kong for 2026–2027, and US equities for 2026–2028. Outside coverage, add verified daily overrides with `monitor calendar-import --input - --confirm` after reviewing the preview. Use `{"market":"US","date":"2029-07-03","segments":[["09:30","13:00"]],"source":"https://www.nyse.com/trade/hours-calendars"}` as a format example only. An empty `segments` array declares a closed day. An optional `final_close` handles a closing auction beyond the last regular bar. Check the exchange before filling uncovered dates. New York uses its exchange timezone across daylight-saving changes. Crypto archives are keyed by UTC date. Shanghai Gold Exchange monitoring uses the night segment and the continuous day session for Au99.99. Existing daily-only overrides still use empty segments with a final close. Use absolute windows to override intraday sessions. [SSE holidays](https://www.sse.com.cn/disclosure/dealinstruc/closed/) · [HKEX trading hours](https://www.hkex.com.hk/en/Services/Trading-hours-and-Severe-Weather-Arrangements/Trading-Hours/Securities-Market?sc_lang=en) · [NYSE hours and calendar](https://www.nyse.com/trade/hours-calendars)

Minutes are stored apart from daily valuation data in the configured format. Read them with `monitor bars --instrument AAPL --date YYYY-MM-DD`. The collector starts with five-minute OHLCV from AKShare for supported mainland and Hong Kong securities, yfinance for US equities, or an exchange spot provider for crypto. When five-minute coverage is incomplete at close, it also tries 15- and 30-minute bars. The close workflow aggregates compatible, complete bars to the configured interval within each trading segment. If another interval provides better coverage, the result shows the requested interval and the interval used. Original bars remain in the archive. Source and interval remain part of archive identity. A bar-end price is dated to its completed interval. Missing bars have an unknown cause unless verified evidence provides a cause, such as a confirmed halt. Explicit zero volume is recorded separately. Sina daily and CoinGecko reference observations remain eligible for daily or research context. For verified fallback minute data, call `monitor ingest-bars --input -` with an array of records. Each needs `instrument`, `date`, `start_at`, `end_at`, integer `interval_minutes`, `currency`, `source`, `source_url`, and `open`, `high`, `low`, `close`. Optional fields are `volume`, `volume_unit`, `turnover` and `trade_count`. Read the same task again once its retry interval permits to include imported rows. [Market adapters](../providers.md)

## Precious metals venues

Track `SGE:AU99.99` to use the built-in Shanghai calendar and price feed. The regular continuous day session is 09:00–15:30 Beijing time, including noon. The night session runs 20:00–02:30 and belongs to the next exchange trading day. A regular Friday night therefore belongs to Monday. The holiday table suppresses the night segment before a holiday, and verified absolute overrides can account for exchange notices. A `segment_close` task captures the final overnight observation before the daytime session. It archives data without issuing a trade review. The daily close task runs after the afternoon close. [SGE session hours](https://www.sge.com.cn/jjsnotice/5145453) · [SGE daily report and trading-day convention](https://www.sge.com.cn/sjzx/quotation_daily_new)

The built-in SGE chart feed supplies minute price points in CNY per gram. The collector accepts only completed observable points in the calendar segment containing the feed update. Unverified timestamps and missing points surface as gaps. It archives price points with empty OHLC and volume fields aside from the observed close. Use the usual strategy and delivery workflow. A packet with `price_only: true` can support close-price conditions and requires `"required_fields":["close"]` to submit a match. If the strategy needs volume, trade count or real OHLC, submit `insufficient_evidence`. [SGE price chart](https://www.sge.com.cn/h5_sjzx/hqzs)

To select an authorized external feed for an existing instrument, set its exact archive source label in `data_sources`. To add another venue, configure its identifier, timezone, price unit, and calendar source. For example:

```json
{
  "instruments": ["SGE:AU99.99", "METALS:GOLD"],
  "venues": {
    "METALS": {"timezone": "America/New_York", "calendar_source": "https://example.org/exchange-calendar", "unit": "troy_ounce"}
  },
  "data_sources": {"METALS:GOLD": "Licensed Feed"}
}
```

Register each verified trading date using `monitor calendar-import`. Supply `segments: []`, the source and an array of absolute, offset-aware `windows`, for example `[["2026-11-29T20:00:00-05:00","2026-11-30T02:30:00-05:00"],["2026-11-30T09:00:00-05:00","2026-11-30T15:30:00-05:00"]]` for trading date `2026-11-30`. These are sample times. Use `windows: []` for a verified closed day. Use `monitor config` to inspect the configured source labels. On each due run, have the configured Harness tool fetch that instrument's minute bars and call `monitor ingest-bars` before `monitor collect`. Match `source` to the configured label. At close, import the selected source's final daily row using `market ingest` as well. Imported minute bars support one minute or the existing five-minute multiples. [Daily row format](workflows.md#import-and-retrieve-public-evidence)

## Public event research and interoperability

The research task imports Fed and ECB meeting dates and checks the BLS calendar for CPI and employment releases. It also returns public search starting points. A failed source is marked unavailable and can be checked through the Harness. Use the available search, browser, or authorized data-tool hook for other sources. Check the Fed, ECB and PBoC for central bank announcements, IFES and local election authorities for elections, and official government or Xinhua notices for major Chinese policy meetings. Check issuer investor relations and exchange notices for future earnings dates. Use CNINFO appointments for A shares, HKEXnews board-meeting notices for Hong Kong, and SEC filings to verify US disclosures after their release. Search the watched companies and industries for relevant news, public analysis from outlets such as Bloomberg and public research from investment banks. Use accessible or authorized materials, and archive only permitted data and text. Preserve the original language for quoted material and label uncertainty. The external-tool interchange is `report ingest --input -` and `event ingest --input -`. [Report format](workflows.md#import-and-retrieve-public-evidence) · [BLS calendar](https://www.bls.gov/schedule/news_release/cpi.htm) · [IFES Election Guide](https://electionguide.org/elections/type/upcoming/) · [CNINFO appointments](https://www.cninfo.com.cn/new/commonUrl?url=data%2Fyuyuepilu)

### Parallel research

When the Harness offers subagents, delegate independent checks concurrently. Divide the work among exchange calendars and issuer announcements, central bank and policy events, and market or industry news. Give each subagent the public symbols or topics, date range, and sources to check. Ask for source links, relevant dates and findings, and gaps or conflicting evidence. Keep private holdings, transactions, and strategy text out of delegated requests.

Collect the results in this run before calling `monitor finish`. The main Agent verifies material findings, deduplicates overlapping sources, saves reports and events, and handles notifications. If delegation is unavailable or a subtask fails, use the available research tools directly or record the remaining gap in the coverage.

### News sources

| Need | Start with |
|---|---|
| Recent headlines for selected tickers | `market_batch.py --type news`, using AKShare for supported mainland stocks and Yahoo for its tickers. Use these results to discover stories, then open the publisher or issuer page. [Provider usage](../providers.md#provider-scripts-and-mixed-batches) |
| Cross-market developments | Check Reuters and Bloomberg for global stories, and CLS and Xinhua Finance for China. [Reuters](https://www.reuters.com/markets/) · [Bloomberg](https://www.bloomberg.com/markets) · [CLS](https://www.cls.cn/) · [Xinhua Finance](https://www.news.cn/fortune/) |
| Industry and research context | Select sources for the actual industry, such as EIA for energy. Use public research from banks or content accessible through the user's authorized tools. [EIA](https://www.eia.gov/petroleum/) · [Goldman Sachs Insights](https://www.goldmansachs.com/insights) · [J.P. Morgan Global Research](https://www.jpmorgan.com/insights/global-research) |

Use the Harness search or an authorized news tool when the ticker feeds miss relevant coverage. If several outlets carry the same story, retain the original publication link and add distinct primary evidence when available. For access-restricted material, record only the accessible title, timestamp and link unless the configured tool grants access to the report.

Event ingestion accepts one object or an array. Keep the same ID across a preliminary date, confirmation, rescheduling, cancellation, or release. Use a stable upstream ID or a normalized occurrence identifier, such as issuer plus fiscal period for earnings. Set `verified_at` only after checking the cited primary source. Merge differing sources under the same event when they refer to the same occurrence. The example below illustrates a date-only announcement.

```json
{
  "id": "example-issuer:fy2026-q4",
  "kind": "earnings",
  "title": "Fourth-quarter results",
  "status": "tentative",
  "precision": "date",
  "timezone": "America/New_York",
  "starts_at": "2027-02-16",
  "instruments": ["EXMPL"],
  "topics": ["earnings"],
  "importance": "high",
  "source_language": "en",
  "source_urls": ["https://example.com/issuer/investor-relations"]
}
```

For exact times use `datetime` and an ISO timestamp with an offset matching `timezone`. For a date range supply both `starts_at` and `ends_at` as dates. For an unannounced date use `unknown` and omit the date fields. Use `trading_halt` with the affected instrument, exact start, and official notice. Update that same record with the verified end time when the halt is lifted. Use `event list --days 30` for upcoming records and `event list --id EVENT_ID --history` for revisions. Filter by `--instrument`, `--topic`, `--kind` or `--status`. Major verified events can generate reminders independently of trade reviews. The brief should distinguish verified dates, tentative dates and changes.
