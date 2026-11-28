# One-off CSV portfolio snapshot

Run this without initializing private storage when the user wants a one-off valuation. The input already contains units, prices and conversion rates. Consolidate same-symbol positions by currency; identify distinct markets with qualified symbols. Use the major currency unit for prices. Cash can use its amount as quantity and a unit price of one.

```csv
symbol,asset_class,quantity,unit_price,currency,fx_to_base
FUND-A,Equity,2,100,USD,
EUR-CASH,Cash,100,1,EUR,1.10
```

```sh
uv run --locked python scripts/portfolio_snapshot.py /absolute/path/holdings.csv --base USD --as-of 2026-11-27
```

`fx_to_base` means one unit of quote currency in reporting currency. Leave it blank or set it to one for same-currency positions. The example totals 310 USD, with equity at 64.52% and cash at 35.48%. Output is JSON with decimal strings. The CLI does not rewrite the input. Use the date and product units supplied by the user. Portfolio performance requires both period valuations and dated external cash flows.
