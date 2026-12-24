# Aggressive / Liquidity Filter and Astronomer modes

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
- `liquidity_filter`: the initial filter applies to new and add-on exposure
- `astronomer`: stricter crowding check plus structural invalidation and partial
  profit-taking for **newly filled positions**, described below
- anything else: new exposure blocked while exits continue

The implementation deliberately does not set a mode variable, dispatch a
trading workflow or enable live trading. The default remains unchanged even
if the code is merged. The owner must personally choose whether/when to enable
the mode on a permitted venue. Reverting the variable to `oscillator` disables the filter.
Do not change other risk settings just to activate the mode.

## Supported assets and cadence

Full endpoint coverage currently overlaps the bot on BTC, ETH, SOL, LINK and
XRP. AVAX and SUI may have lighter provider coverage but lack the required
full snapshot/flow/OI/cluster endpoints; the opt-in mode will skip **new**
exposure in these assets and preserve existing exits. The underlying asset
profiles still decide which coins can short.

The workflow still checks every 30 minutes (:13 / :43 UTC). The data itself
includes finer-grained observations; this is **not** a real-time trade trigger.
With four base calls per candidate (five with the additional trade anatomy
request for qualifying Astronomer entries), seven candidate coins and 48
runs/day the conservative upper bound is 1,680 vendor calls/day, before other consumers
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

## Astronomer mode: crowding and position-specific trade management

The default oscillator and the initial `liquidity_filter` stay separate.
The additional owner-selected `astronomer` mode:

1. Requires before-sweep evidence of growing price-adjusted OI (at least
   0.1% during the available pre-sweep period) **or** funding paid by the side
   that was subsequently liquidated. Neither is a signal by itself. The
   forced-flow/reclaim and after-sweep OI-flush rules remain required.
2. Records Hyperliquid-only decomposition of new longs, new shorts and traders
   closing positions during the latest completed 15-minute flow window.
   Single-venue anatomy is corroborating context, not an assertion about
   all crypto venues. No personal wallet address is requested.
3. Validates a structural invalidation reference and a favorable opposing
   liquidity target before a new order is allowed. On a confirmed entry fill,
   recalculates the plan from the **actual fill average price and quantity**.
   Stop reference is slightly beyond the observed sweep's close or frozen
   cluster edge (0.1% buffer); first target is the opposing intact cluster
   recorded at entry. These are independently defined measurable rules, not
   the author's undisclosed H12 stop model.
4. Uses the public TP1 formula: at rR, gross partial fraction = 1 / (1+r).
   At 1.5R it is 40%. For estimated cost adjustment, G = modeled net target
   gain per unit and L = modeled stop loss per unit, p = L / (L+G), rounded
   upward to contract precision. Initial modeling assumes 10 bps per fill,
   1% target IOC slippage and 5% ordinary close slippage; actual fees,
   funding, spreads, settlement and gaps can differ. If the estimated net
   target is nonpositive or the partial and runner cannot each meet the
   conservative $10 minimum-notional assumption, no partial is submitted.
   Sizing remains the existing $25 entry; **the mode does not increase it**.
5. At the scheduled check, a still-matching owned position at the first
   target can be reduced by the calculated amount using an explicit
   opposite-side reduce-only IOC. Before submitting, it rechecks the live
   position, pending orders, precision, current exchange price and min
   notional. It persists the intent before submission; missing/unconfirmed
   responses are marked for review rather than retried. Only a confirmed fill
   credits estimated realized gain; partial fills do not count as full TP.
   The runner remains owned and ordinary oscillator exits remain in place.
6. A matching managed position reaching the structural reference may be
   closed by the original close path. Baseline oscillator closes take
   precedence. Management decisions are processed before new entries and
   don't require the vendor to be available. No pyramiding in Astronomer
   mode; old/adopted/manual positions without a matching actual-entry plan
   retain legacy exits. If a position changes outside the strategy, its
   specialized plan stops managing it rather than guessing.
7. Per-position plan, initial risk assumptions, target, partial status,
   confirmed fill, estimated realized net and expected remainder are stored
   in the existing private Aggressive state. For a planned close, ownership
   remains until the exchange confirms that no position remains.

**Important execution distinction:** the structural invalidation is a
scheduled 30-minute price check, not a resting exchange-native stop order.
A market gap or delayed run can produce substantially larger loss. The partial
calculation estimates how much gross/net profit offsets modeled remaining
risk; it cannot make the position risk-free. A partial is skipped when a
small position cannot leave an executable runner; price targets may never be
reached. The previously implemented liquidity_filter mode still logs targets
without automatically reducing at them. Active trades are never run as part
of code verification.

## Verification

```sh
python -m unittest -v test_astronomer_management test_liquidate_filter test_aggressive_limits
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
SDK reduce-only order semantics: https://github.com/hyperliquid-dex/hyperliquid-python-sdk/blob/master/hyperliquid/exchange.py
Official order-type reference: https://hyperliquid.gitbook.io/hyperliquid-docs/trading/order-types.
