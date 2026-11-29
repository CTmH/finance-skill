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

Start by running the scheduler prompt once. The Agent chooses the next invocation and uses the Harness cron or scheduler tool to keep one pending one-shot job per data directory. `monitor tick` reports what's due now. Its `schedule_context` contains the UTC clock (`as_of`), each market's active segment and last intraday attempt in that segment, upcoming session windows, configured intervals, the last deep-research attempt, archive state and verified high-importance events.

1. Run `monitor tick` and choose the next future time using the rules below. Before collecting data or processing alerts, create or replace the pending one-shot job with the same prompt and data directory. Use a stable job name per data directory and exclude the running job from replacement. Verify that the scheduler accepted it. Report a scheduling failure and continue the current work. Cancel any stale pending job if there is no monitoring or research to continue. When the user changes monitoring needs, run the prompt again to refresh the pending job. Then process `tasks`, `issues`, `pending_evaluations`, and `pending_alerts`. Call `monitor collect --task ID` for each due task. Handle expiring intraday work before slower briefs and deep research when they fall in the same run.
2. Evaluate packets only when the observation has `strategy_status: evaluate` or the packet is in `pending_evaluations`. Review the current and historical evidence against the user's strategy. Submit `monitor decide --evaluation ID --input -` with `{"status":"met|not_met|insufficient_evidence","reason":"Explain the condition and the evidence","evidence":[]}`, using one status. Reference completed bars by the supplied `end_at` strings and daily data by their `date`. A `met` decision requires both the current bar and historical evidence. Use `insufficient_evidence` for unclear rules, unavailable inputs, questionable timestamps or uncovered history. A continued match is quiet until a later observation establishes that the conditions cleared. Keep strategy text and personalized assessments local. Never include either in external data queries.
3. For a lunch, close or research task, use the returned source list and headlines to collect relevant public evidence. Read `upcoming` and the archive coverage before rendering the brief. A lunch brief covers the morning price and turnover, relevant reports and afternoon events. A close brief covers the session, recorded strategy matches, price, volume, events and missing data. Prefer the source's final daily close when late auctions are outside the minute-bar session. A research brief highlights new material developments and upcoming events. Ingest public evidence through `report ingest` or `event ingest`. Finish with `monitor finish --task ID --input -`, passing `summary`, `coverage` and optionally `language` and `report_ids`. Record each checked source with a source label, a status of `checked`, `unavailable` or `not_checked`, and optional `detail`. For a research task with no change, pass `"changed":false` and an empty summary. An incomplete close task can be retried after 30 minutes. A partial brief may be followed by one complete brief.
4. Use `monitor alerts` to read the delivery queue. Send authorized notifications through the configured private destination using the returned ID as the delivery deduplication key, then call `monitor ack --id ID` after successful delivery. Review the source and timestamp before acting on any trade review. A failed delivery can be retried by its original ID. The Skill does not connect to a trading account.

### Choose the next run

1. **Find the next intraday sample per market.** Use the actual session windows, including holidays, early closes, breaks, overnight sessions and daylight-saving changes. If collecting for a market in this invocation, use the current time plus `interval_minutes` (default 15). Otherwise use the active segment's `last_attempted_at` plus the interval, or the segment's start plus the interval if no sample has been attempted. For a future opening or reopening, use the segment's start plus one interval so a full interval has elapsed at the first sample. A sample must fall strictly before the segment ends. Apply the user's crypto monitoring preferences and the alert window. A live gold night session works like any other trading segment.
2. **Carry each market through its close.** If there is no further sample inside the segment, use the next applicable boundary task. A lunch brief is due at the start of the break. A cross-date segment snapshot is due `segment_close_delay_minutes` after that segment ends. After the final close for the trading date, schedule the daily archive and analysis at the stated final close plus `close_delay_minutes` (10 by default). Earlier work for another market can wake the Agent first. Carry the close obligation into the next decision until the task has finished.
3. **Reserve deep research before the rolling deadline.** Read `schedule_context.research`. Normally use `research_hours` (default 6) and the returned `window` with reason `routine`. When trading leaves no suitable window of that length before `deadline_at`, use the returned `longest_gap`. It combines the calendars of all watched exchanges. Pick a time inside the window that leaves room to finish. Prefer an existing wake inside it if there is enough time. `deadline_at` is 24 hours after the last completed research or the start of monitoring, rounded down to the minute. If no known common gap is available, use the `deadline` window starting one collection interval before the cutoff, even during trading. Once a due research task is returned, finish it with `monitor finish` to advance the deadline. An unfinished attempt is available to resume. Continuous crypto trading still permits research alongside monitoring. Use off-hours research to investigate any uncovered exchange calendar.
4. **Combine independent deadlines.** Compare the market, research, FX, verified event and necessary retry times. Schedule the earliest future time that needs action and process all applicable work at that wake. A market opening can move a routine research run later, within its 24-hour limit. Carry the chosen window or deadline into decisions at intervening wakes. If research is due now, plan a provisional next run from the expected completion and refresh after finishing. Use `task_state` to check close and FX completion. An attempted archive task is eligible for retry after `archive_retry_minutes`. Combine a retry with a later required wake when it can wait. Use verified event timing and `event_hours` for independent reminders, and preserve the source's time precision and timezone.
5. **Recheck after processing.** Pass an absolute timestamp to the scheduler and round up if its precision is limited. If rounding would place a sample at or after segment end, use the boundary task. If a one-shot job is unavailable, use a replaceable cron entry targeting the chosen time when the scheduler can express it. Otherwise report the limitation. Refresh the pending job if actual attempt times, completed archives, or newly verified calendars and events change the earliest required run. If refreshing with `monitor tick`, deduplicate current work by task ID.

Examples on a regular A-share trading day, shown in Beijing time:

| Current run | Next run |
|---|---|
| 10:30, collecting A-share quotes with the default interval | 10:45 for the next sample |
| 11:15, final sample before the morning break | 11:30 for the lunch brief, then 13:15 for the first afternoon sample |
| 14:45, final sample before the close | 15:10 for the daily archive and analysis |
| 19:00, A shares only and running deep research | 01:00 the next day for research, assuming no earlier independent task |
| 08:00, A shares only and running deep research | 09:45 for the first sample, because the 09:30 opening falls inside the six-hour window |

Tracked fiat pairs such as `HKD/CNY` generate a separate `fx_daily` task. It becomes due at 17:00 UTC on weekdays and can recover the latest due day. Run `monitor collect --task ID` to archive same-date reference rates. Missing rates are eligible for retry after 30 minutes while that date is due. The task finishes automatically once all pairs have an archived rate. [Historical FX providers](../providers.md#historical-reference-fx)

Reusable scheduler prompt:

> Run `monitor tick` for my confirmed finance data directory and follow “Choose the next run” in the monitoring reference. Use the returned clock and per-market sessions to plan intraday collection and close analyses. Use the returned research window and rolling 24-hour deadline to reserve deep research, including during trading if no common quiet window is available. Schedule and verify one pending invocation with this same prompt and data directory before processing this run. Refresh it when completion or new information changes the next time. Process expiring intraday work first. Import bars from configured external feeds before collecting their tasks. Use primary sources for future sessions and events, finish research with coverage in my language, and acknowledge alerts after delivering them privately. Leave orders to me.

When upgrading an existing monitor, replace its stored scheduler prompt with this version and run it once to refresh the pending job.

## Verify the next trading day and major events

Use the research task's `calendar_review` and `event_review` on every off-hours research run. Treat the next trading date as the next trading day after `after_date` in the exchange's timezone. A `local_candidate` comes from the local calendar and still needs checking. When the result is `needs_verification`, start with the first uncovered date and consult the official calendar and recent exchange notices. Check both the reopening date and any shortened trading hours. Crypto is marked `continuous`.

Use the Harness search or browser to open the exchange notice or event organizer's page. Search by exchange and the year of the date being checked if an archived notice has expired. Check important central bank meetings, policy meetings, elections and earnings within the indicated review window, including when calendar feeds report success. If the automated feed fails, verify the primary page directly. Record source URLs, verified dates and gaps in `monitor finish` coverage. Include the next trading day and nearest relevant events in any delivered research brief. Where the evidence is unavailable or conflicts, report the date as pending.

For a verified exchange change, import the affected dates with `monitor calendar-import --input -`. Supply the official `source` and optional offset-aware `verified_at`. Include verified closed dates before the next open day whenever the local calendar has a gap. Use `--confirm` only within the user's approved calendar-update scope. For SGE daily-only entries, use an empty `segments` array with `final_close` for a trading day. For an event update, use `event ingest` with the same occurrence ID. Run `monitor tick` again if the verified event change should be evaluated for an immediate notice.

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

Register each verified trading date using `monitor calendar-import`. Supply `segments: []`, the source and an array of absolute, offset-aware `windows`, for example `[["2026-11-29T20:00:00-05:00","2026-11-30T02:30:00-05:00"],["2026-11-30T09:00:00-05:00","2026-11-30T15:30:00-05:00"]]` for trading date `2026-11-30`. These are sample times. Use `windows: []` for a verified closed day. Use `monitor config` to inspect the configured source labels. On each due run, after arming the next cron invocation, have the configured Harness tool fetch that instrument's minute bars and call `monitor ingest-bars` before `monitor collect`. Match `source` to the configured label. At close, import the selected source's final daily row using `market ingest` as well. Imported minute bars support one minute or the existing five-minute multiples. [Daily row format](workflows.md#import-and-retrieve-public-evidence)

## Public event research and interoperability

The research task imports Fed and ECB meeting dates and checks the BLS calendar for CPI and employment releases. It also returns public search starting points. A failed source is marked unavailable and can be checked through the Harness. Use the available search, browser, or authorized data-tool hook for other sources. Check the Fed, ECB and PBoC for central bank announcements, IFES and local election authorities for elections, and official government or Xinhua notices for major Chinese policy meetings. Check issuer investor relations and exchange notices for future earnings dates. Use CNINFO appointments for A shares, HKEXnews board-meeting notices for Hong Kong, and SEC filings to verify US disclosures after their release. Search the watched companies and industries for relevant news, public analysis from outlets such as Bloomberg and public research from investment banks. Use accessible or authorized materials, and archive only permitted data and text. Preserve the original language for quoted material and label uncertainty. The external-tool interchange is `report ingest --input -` and `event ingest --input -`. [Report format](workflows.md#import-and-retrieve-public-evidence) · [BLS calendar](https://www.bls.gov/schedule/news_release/cpi.htm) · [IFES Election Guide](https://electionguide.org/elections/type/upcoming/) · [CNINFO appointments](https://www.cninfo.com.cn/new/commonUrl?url=data%2Fyuyuepilu)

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
