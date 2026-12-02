# Session monitoring and event research

Set the same confirmed finance data directory for every call. Run commands in the Skill directory with `uv run --locked --extra market python scripts/finance.py`. Add `--extra tables` for XLSX or Parquet. The examples abbreviate this command as `finance.py`.

## Configure the monitored instruments

`monitor config` shows the configuration. By default, monitoring follows the stored watchlist and holding tickers. Preview updates with `monitor configure --input -`, then repeat with `--confirm` after the user approves. Only provide settings to change.

```json
{
  "instruments": ["SH:600000", "0700.HK", "AAPL", "BTC-USD"],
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

The numbers above are the defaults. Set `research_hours` for deep research. Set each market’s intraday collection cadence in the scheduler. The research schedule has a rolling 24-hour limit, which also applies to existing settings above 24 hours. Set `close_bar_minutes` to a multiple of 5 from 5 through 1440. This controls the OHLCV bars in the close workflow. Previewing, saving, or viewing a close interval over 60 minutes returns a warning because the workflow already archives a separate daily bar. An empty instrument list follows tracked symbols. A null crypto alert window permits alerts at all hours. The window accepts an IANA timezone and can cross midnight.

Set one natural-language strategy per instrument with `strategy set AAPL --input -`. Example input is `{"body":"Request a review if the latest completed closing price has crossed above my specified level and the prior complete bar closed below it. Use compatible regular-session bars. If the level is not defined or evidence is missing, wait.","language":"en"}`. Use the user's actual conditions and language. Preview first, then repeat with `--confirm`. Read the current version with `strategy show AAPL`, add `--history` for revisions, or use `strategy disable AAPL --confirm` after user approval.

## Run the scheduled work

Register the [trading and research jobs](#register-the-cron-jobs) from an ordinary user session or the scheduler management interface. The jobs can run independently. Use the same confirmed finance data directory for both.

1. Run `monitor trading` or `monitor research` for the current job. Process its `tasks`, `issues`, `pending_evaluations`, and `pending_alerts`. Use `monitor collect --task ID` for due tasks. Handle expiring intraday work first within the trading job. Keep calendar gaps visible when reporting coverage.
2. Evaluate packets only when the observation has `strategy_status: evaluate` or the packet is in `pending_evaluations`. Review the current and historical evidence against the user's strategy. Submit `monitor decide --evaluation ID --input -` with `{"status":"met|not_met|insufficient_evidence","reason":"Explain the condition and the evidence","evidence":[]}`, using one status. Reference completed bars by the supplied `end_at` strings and daily data by their `date`. A `met` decision requires both the current bar and historical evidence. Use `insufficient_evidence` for unclear rules, unavailable inputs, questionable timestamps or uncovered history. A continued match is quiet until a later observation establishes that the conditions cleared. Keep strategy text and personalized assessments local. Never include either in external data queries.
3. For a lunch, close or research task, use the returned source list and headlines to collect relevant public evidence. Read `upcoming` and the archive coverage before rendering the brief. A lunch brief covers the morning price and turnover, relevant reports and afternoon events. A close brief covers the session, recorded strategy matches, price, volume, events and missing data. Prefer the source's final daily close when late auctions are outside the minute-bar session. A research brief highlights new material developments and upcoming events. Ingest public evidence through `report ingest` or `event ingest`. Finish with `monitor finish --task ID --input -`, passing `summary`, `coverage` and optionally `language` and `report_ids`. Record each checked source with a source label, a status of `checked`, `unavailable` or `not_checked`, and optional `detail`. For a research task with no change, pass `"changed":false` and an empty summary. An incomplete close task can be retried after 30 minutes. A partial brief may be followed by one complete brief.
4. Read pending alerts after processing tasks with `monitor alerts trading SH` or `monitor alerts research`. Add `--session-date` when inspecting a single trading date. These queries leave the task queue untouched. Use `monitor alerts` to inspect all pending alerts interactively. Send authorized notifications through the configured private destination using the returned ID as the delivery deduplication key, then call `monitor ack --id ID` after successful delivery. Review the source and timestamp before acting on any trade review. A failed delivery can be retried by its original ID. The Skill does not connect to a trading account.

### Register the cron jobs

**Trading collection.** Register a recurring job per market. Use its actual five-field cron expression with `--cron-expr` and provide `--cron-timezone` if the scheduler uses a different timezone from the exchange. Update the expression in the command when changing the scheduler. The job resolves the exchange trading date at each run, skips holidays and begins the daily summary on the first run at or after final close. Use `--session-date` for a one-off or backfill. Continuous crypto collection follows the UTC day.

> Run `monitor trading SH --cron-expr '*/15 9-15 * * 1-5' --cron-timezone Asia/Shanghai` for my confirmed data directory. Use the expression and timezone actually configured for this job. Process due collection tasks, lunch and close briefs, and strategy evaluations. In the close brief, read `cron_review` for the next trading day and coverage of the coming week. If the current schedule wakes on a confirmed closure or misses a trading session or the close run, tell me which dates are affected and give the suggested expression if available. Mark unverified dates as pending and check official sources before suggesting changes. Leave schedule changes to me. Read alerts with `monitor alerts trading SH`. Send brief reports or alerts only. Otherwise stay silent.

The suggested expression changes only the weekday field of a standard weekly expression in the exchange timezone, and only when the coming week is covered by the calendar and the proposal covers all its known trading dates. A skipped holiday weekday may need to be restored the following week. For an unavailable cron expression, the close brief can still list the next verified calendar date.

**Deep research.** Set `research_timezone` to the user's IANA timezone with `monitor configure --input -`. The default `research_cron_times` is `["03:00","09:00","15:00","21:00"]`. Register a separate job at those times and keep the configuration aligned with the scheduler. This job handles research, event alerts and the latest due reference FX archive.

> Run `monitor research` for my confirmed data directory. Follow the scheduled workflow above, using parallel research when available. Read alerts with `monitor alerts research`. Send brief reports or alerts only. Otherwise stay silent.

Research follows its configured cadence regardless of exchange hours. Use the last configured slot before the rolling 24-hour deadline if the normal cadence would miss it. Gaps in the actual schedule or downtime can delay execution past that deadline. A scheduler that runs jobs serially can delay a trading run when research takes longer.

## Verify the next trading day and major events

Use the research task's `calendar_review` and `event_review` on each research run. Treat the next trading date as the next trading day after `after_date` in the exchange's timezone. A `local_candidate` comes from the local calendar and still needs checking. When the result is `needs_verification`, start with the first uncovered date and consult the official calendar and recent exchange notices. Check both the reopening date and any shortened trading hours. Crypto is marked `continuous`.

Use the Harness search or browser to open the exchange notice or event organizer's page. Search by exchange and the year of the date being checked if an archived notice has expired. Check important central bank meetings, policy meetings, elections and earnings within the indicated review window, including when calendar feeds report success. If the automated feed fails, verify the primary page directly. Record source URLs, verified dates and gaps in `monitor finish` coverage. Include the nearest relevant events in any delivered research brief. Where the evidence is unavailable or conflicts, report the date as pending.

For a verified exchange change, import the affected dates with `monitor calendar-import --input -`. Supply the official `source` and optional offset-aware `verified_at`. Include verified closed dates before the next open day whenever the local calendar has a gap. Use `--confirm` only within the user's approved calendar-update scope. For SGE daily-only entries, use an empty `segments` array with `final_close` for a trading day. For an event update, use `event ingest` with the same occurrence ID. Run `monitor research` again if the verified event change should be evaluated for an immediate notice.

## Exchange calendars and prices

Built-in regular-session holiday coverage is A shares for 2026, Hong Kong for 2026–2027, and US equities for 2026–2028. Outside coverage, add verified daily overrides with `monitor calendar-import --input - --confirm` after reviewing the preview. Use `{"market":"US","date":"2029-07-03","segments":[["09:30","13:00"]],"source":"https://www.nyse.com/trade/hours-calendars"}` as a format example only. An empty `segments` array declares a closed day. An optional `final_close` handles a closing auction beyond the last regular bar. Check the exchange before filling uncovered dates. New York uses its exchange timezone across daylight-saving changes. Crypto archives are keyed by UTC date. Shanghai Gold Exchange monitoring uses the night segment and the continuous day session for Au99.99. Existing daily-only overrides still use empty segments with a final close. Use absolute windows to override intraday sessions. [SSE holidays](https://www.sse.com.cn/disclosure/dealinstruc/closed/) · [HKEX trading hours](https://www.hkex.com.hk/en/Services/Trading-hours-and-Severe-Weather-Arrangements/Trading-Hours/Securities-Market?sc_lang=en) · [NYSE hours and calendar](https://www.nyse.com/trade/hours-calendars)

Minutes are stored apart from daily valuation data in the configured format. Read them with `monitor bars --instrument AAPL --date YYYY-MM-DD`. The collector starts with five-minute OHLCV from AKShare for supported mainland and Hong Kong securities, yfinance for US equities, or an exchange spot provider for crypto. When five-minute coverage is incomplete at close, it also tries 15- and 30-minute bars. The close workflow aggregates compatible, complete bars to the configured interval within each trading segment. If another interval provides better coverage, the result shows the requested interval and the interval used. Original bars remain in the archive. Source and interval remain part of archive identity. A bar-end price is dated to its completed interval. Missing bars have an unknown cause unless verified evidence provides a cause, such as a confirmed halt. Explicit zero volume is recorded separately. Sina daily and CoinGecko reference observations remain eligible for daily or research context. For verified fallback minute data, call `monitor ingest-bars --input -` with an array of records. Each needs `instrument`, `date`, `start_at`, `end_at`, integer `interval_minutes`, `currency`, `source`, `source_url`, and `open`, `high`, `low`, `close`. Optional fields are `volume`, `volume_unit`, `turnover` and `trade_count`. Read the same task again once its retry interval permits to include imported rows. [Market adapters](../providers.md)

[Sina minute data](../providers.md#sina-minute-data) provides fallback OHLCV for supported mainland and US securities. For Hong Kong, it provides completed one-minute price points within the exchange's regular sessions, excluding lunch and closing placeholders. Close summaries identify the price-point source and interval. A strategy that requires OHLC, volume, turnover, or trade count has insufficient evidence when the monitor supplies a price-only packet.

## Precious metals venues

Track `SGE:AU99.99` to use the built-in Shanghai calendar and price feed. The regular continuous day session is 09:00–15:30 Beijing time, including noon. The night session runs 20:00–02:30 and belongs to the next exchange trading day. A regular Friday night therefore belongs to Monday. The holiday table suppresses the night segment before a holiday, and verified absolute overrides can account for exchange notices. A `segment_close` task captures the final overnight observation before the daytime session. It archives data without issuing a trade review. The daily close task runs after the afternoon close. [SGE session hours](https://www.sge.com.cn/jjsnotice/5145453) · [SGE daily report and trading-day convention](https://www.sge.com.cn/sjzx/quotation_daily_new)

The built-in SGE chart feed supplies minute price points in CNY per gram. The collector reads completed points from each session in the cumulative snapshot. Archive tasks can use a later snapshot for the same trading date. They cap minute points at both the requested cutoff and each session boundary. Live strategy checks use observations available by the run time. When the chart uses a trading-date label for a night-session clock, resolve it against the exchange calendar before applying the cutoff. Archive points under the trading date with their actual timestamps. Unverified timestamps and missing points surface as gaps. It archives price points with empty OHLC and volume fields aside from the observed close. Use the usual strategy and delivery workflow. A packet with `price_only: true` can support close-price conditions and requires `"required_fields":["close"]` to submit a match. If the strategy needs volume, trade count or real OHLC, submit `insufficient_evidence`. [SGE price chart](https://www.sge.com.cn/h5_sjzx/hqzs)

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
