# Aggressive / Liquidity Filter mode

This is an opt-in entry filter inspired by the public Astronomer liquidity and
order-flow framework. It is an independent interpretation, not a clone of his
private system or an established trading edge. There is no additional trading
bot process, exchange account, or order path.

## What is implemented

- The current 30-minute Aggressive oscillator still proposes entries, additions
  and exits. The original oscillator remains the default.
- A completed 4h trend assessment uses the latest 24 contiguous 4h closes
  (aggregated from completed 30-minute bars). It labels up/down when the close
  and the 20-period SMA slope (three intervals, 0.3%) agree, otherwise range.
  Countertrend new exposure is excluded.
- For each eligible candidate, the client gets the liquidation map **as it
  existed one hour before the latest closed 5-minute boundary**, historical
  5-minute flow and OI through that boundary, and a current snapshot. A sweep
  uses a close through an existing, unswept cluster followed by a reclaim held
  over the final two completed 5-minute buckets. The sweep must have actual
  reported liquidation pressure on the expected side (at least 0.2% of
  taker volume for the bucket and greater than opposite-side liquidations).
- OI must fall by at least 0.3% after normalizing the same set of
  direct-exchange USD open interest by price. Spot **and** perp net flow must
  support the reclaim in both completed confirmation buckets.
- A still-standing opposing cluster must exist beyond the current price.
  Its price and cover ratio are logged as research context, not automatic
  take-profit orders. Funding and long-account share are logged, not treated
  as directional signals. A live exchange price more than 0.5% different from
  the provider snapshot blocks a new order. A confirmed fill consumes that
  coin/side sweep so the same observation cannot trigger another addition.
- Missing funds/data, unknown symbols, partial buckets, stale timestamps,
  API errors/rate limits, provider alerts or malformed data block new risk.
  Existing close orders are processed before any Liquidate.fun lookup.
  Existing $25 entry sizing, $100 per-coin bound, leverage limits,
  max-position limit, existing-position ownership, daily halt, and normal exit
  behavior remain unchanged. An unknown mode also blocks new risk, not closes.

The thresholds above are deliberately explicit starting assumptions, not
calibrated Astronomer parameters. The feed uses an aggregated mark; the broker's
own price still controls the original execution logic.

## Repository configuration

The repository secret is `LIQUIDATE_FUN_API_KEY` (API key, **not** the MCP
URL). The existing GitHub Actions workflow passes it as an encrypted secret.
Never paste it into source, a workflow variable, a Gist or logs. The bot calls
only the official `https://mcp.liquidate.fun/v1/` JSON GET endpoints and
does not send the key across redirects, exchange/private-key fields, wallet
positions, or personal data. This is market data access only.

The new repository Actions **variable** `AGGRESSIVE_SIGNAL_MODE` is:

- missing / blank / `oscillator`: original Aggressive behavior, no vendor calls
- `liquidity_filter`: the opt-in filter applies to new and add-on exposure
- anything else: new exposure blocked while exits continue

This PR intentionally does not set a repository variable, dispatch a trading
workflow, merge into the default branch, or enable live trading. The owner must
review the configuration and personally choose whether/when to enable it on
a permitted venue. Reverting the variable to `oscillator` disables the filter.
Do not change other risk settings just to activate the mode.

## Supported assets and cadence

Full endpoint coverage currently overlaps the bot on BTC, ETH, SOL, LINK and
XRP. AVAX and SUI may have lighter provider coverage but lack the required
full snapshot/flow/OI/cluster endpoints; the opt-in mode will skip **new**
exposure in these assets and preserve existing exits. The underlying asset
profiles still decide which coins can short.

The workflow still checks every 30 minutes (:13 / :43 UTC). The data itself
includes finer-grained observations; this is **not** a real-time trade trigger.
With four calls per candidate, seven maximum candidate coins and 48 runs/day
the conservative upper bound is 1,344 vendor calls/day, before other consumers
of the personal key. Full coverage actually limits calls to five symbols, and
missing candidates require no calls. No new always-on service was provisioned.

## Operational review

The latest per-coin decision and evidence are recorded in the existing private
Aggressive state Gist under `last_liquidity_decisions`. Each gate records PASS
or BLOCK with a short reason. The mode and last filled sweep per coin/side
are preserved there. The existing trade notifications remain unchanged.
The filter only considers the candidates already prioritized by the original
strategy; blocked candidates do not move lower-ranked candidates into spare
slots on the same run.

No automatic partial take-profit execution is included. Correct partial
execution needs validated reduce-only quantities, confirmed fills, the actual
initial protective stop and persistent per-position risk; the existing
executor's close logic uses oscillator/ATR signals, not an independent live
stop order. Do not assume the initial profit-taking formula makes trades
risk-free. The opposing cluster in the log is not a promised or placed target.

## Verification

```sh
python -m unittest -v test_liquidate_filter test_aggressive_limits
```

These are deterministic offline code tests using fabricated fixtures and fake
execution clients, not a paper-trading or backtest period. Never run
`test_trade.py` or the Execute Aggressive workflow to check connectivity: those
can place orders. Separate read-only API contract checks confirmed live BTC
snapshot/flow/OI, timestamped historical clusters and real endpoint field
names; the historical bucket check returned 12 completed 5-minute rows.
No live order, trading outcome or performance result has been tested.

Official provider API documentation: https://liquidate.fun/data/access/
and https://mcp.liquidate.fun/openapi.json.
