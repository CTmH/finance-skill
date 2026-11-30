# Personal finance Skill

Install the complete `finance/` folder in your agent harness's skill directory. The harness loads `finance/SKILL.md` as the entry point. To use the skill, ask your agent to use `finance` for the task. The harness needs shell and file access, plus network access for online providers. Mainland market data are fetched directly with AKShare from the locked `market` extra. [Skill entry point](SKILL.md) · [Agent Skills specification](https://agentskills.io/specification) · [AKShare](https://github.com/akfamily/akshare)

The Skill requires Python 3.14 or later. From the Skill directory:

```sh
uv sync --locked
uv run --locked python scripts/finance.py status
uv run --locked --extra market python scripts/ak_query.py SH:600000 --days 7
uv run --locked --extra market python scripts/yf_query.py AAPL --type quote --no-cache
uv run --locked --extra market python scripts/market_batch.py SH:510300 BTC-USD --days 7
```

Choose the storage directory, language, and market file format before initializing. Market tables support CSV, XLSX and Parquet. Private financial records and personalized reports live in a private SQLite database. Public reports use a separate SQLite database with tagged multilingual search. [Local CLI and scheduled workflow](references/workflows.md)

Use `monitor tick --mode trading` for market monitoring and `monitor tick --mode research` for research and event reminders. [Monitoring setup and scheduler prompt](references/monitoring.md)

Use `--project` and an absolute script path from a different working directory. For a read-only checkout, set `UV_PROJECT_ENVIRONMENT` to a writable virtual environment path. Commit lockfile updates after testing. [uv projects guide](https://docs.astral.sh/uv/guides/projects/)

This project uses [BSD-2-Clause](LICENSE). Its upstream, anton-roos's finance v1.1.2, was originally published under MIT-0. The first public release is tagged `v0.1.0`. Third-party data and dependencies retain their own terms. [ClawHub upstream listing](https://clawhub.ai/anton-roos/skills/finance) · [MIT-0 license](https://opensource.org/license/mit-0)
