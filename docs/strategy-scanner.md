# Strategy scanner

Open **Market Scanner** while signed in. The published Binance Spot lineup
keeps its Phase 4 membership and rank. The strategy table evaluates each lineup
member independently for Trend Following, Breakout, and Mean Reversion. Ready
rank is recalculated among current opportunities. Use the State, Strategy, and
Pair filters and open an opportunity to inspect the evidence, assumptions, and
any trade plan.

## Version 1 inputs and timing

The worker captures the lineup, trading mode revision, market observations, and
bounded candle reads in one publication cycle. All candle boundaries are UTC.
A bar opened at boundary `t` is closed at `t + interval`. Each evaluation
uses the latest fully closed 15-minute boundary as its cutoff and the exact 100
contiguous bars ending at or before it for each of 4h, 1h, and 15m. Each new
window reseeds the indicators. Missing, gapped, misaligned, malformed, and
nonfinite bars prevent evaluation of the affected strategy inputs. Phase 4
bootstraps and fills gaps under its existing request budget. Its ingestion may
take several seconds to publish the new bar. The previous trigger expires at
the boundary and evaluation resumes when the new window arrives.

The worker considers current inputs on each Phase 4 status tick, including
when a window first completes, a new 15m bar closes, a gate changes, or the
trading mode revision changes. Quote refresh can update the scenario until the
next 15m close. It cannot renew the trigger after that close. The earlier actual
book or ticker observation has a 30-second validity budget. The worker status
budget is 15 seconds, and the existing metadata and daily eligibility budgets
also apply. A disconnected feed, incomplete history, invalid book, or loss of
coverage blocks Ready. The five-minute interval is disabled in version 1.

## Indicator definitions

| Indicator | Calculation |
| --- | --- |
| EMA20 and EMA50 | Seed at the SMA of the first period closes. Then update with `EMA + (close − EMA) × 2 / (period + 1)`. |
| Wilder ATR14 | True range is the greater of the current high and previous close minus the lesser of the current low and previous close. The first range is high minus low. Seed with the mean of the first 14 ranges, then smooth with weight `1/14`. Zero ATR fails the volatility gate. |
| Wilder RSI14 | Separate positive and negative changes between closes. Seed each with its first 14-change mean and smooth with weight `1/14`. RSI is `100 − 100 / (1 + average gain / average loss)`. Flat RSI is 50. Gains with zero losses give 100. |
| Bollinger Bands | SMA of the 20 closes through the evaluated bar, plus and minus twice their population standard deviation. |
| Prior range | Highest high and lowest low of the preceding 20 bars, excluding the evaluated bar. |
| Relative quote volume | Evaluated quote volume divided by the preceding 20-bar mean. A zero baseline is unavailable and fails volume checks. |

## Independent strategy rules

A bullish 4h context requires `close > EMA20 > EMA50` and EMA20 strictly above
its value three bars earlier. A bearish context reverses both inequalities.
All other valid contexts are neutral.

| Strategy | 4h context and 1h setup | Closed 15m entry | Stop and target |
| --- | --- | --- | --- |
| Trend Following | Bullish. The 1h close is at or above EMA20, and EMA20 is above EMA50. A low in the latest three 1h bars is within 0.5 of its own ATR from its own EMA20. | Bullish candle with a close strictly above the prior high and the current EMA20. | Lowest low of the last five 15m bars minus 0.25 ATR. Target distance is 2.5 times the trigger close's distance from the stop. |
| Breakout | Bullish or neutral. The 1h close is within 0.5 ATR of the prior 20-bar high. | Prior 15m close at or below that level and current close strictly above it. Relative quote volume is at least 1.5. | The lower of the breakout level and trigger low minus 0.25 ATR. Target distance is 2.5 times the trigger close's distance from the stop. |
| Mean Reversion | Neutral. The 1h close is inside or on the prior 20-bar range and the absolute five-bar EMA20 change is at most 0.5 ATR. | Prior 15m close is at or below its lower Bollinger Band with RSI at or below 35. Current close is above its lower band and RSI is above 35. | The lower of the current and prior low minus 0.25 ATR. Target is the midpoint of the preceding 20-bar 1h range. |

Distances described as within a threshold include equality. Zero-range bars
cannot pass the bullish body quality check.

## Market and plan gates

An opportunity needs the Phase 4 pair to be available, its spread and depth to
pass the Phase 4 settings, and its 15m ATR to be 0.15% through 2.0% of the 15m
close, inclusive. A Normal broad market is required for Ready. Breadth uses the
fraction of measured lineup members whose latest closed 1h return is negative.
Coverage requires at least three members and at least 70% of the published
lineup, rounded up. The BTC/USDT 4h return needs fresh BTC/USDT evidence from
the Phase 4 feed. Absent BTC/USDT or insufficient coverage yields Unavailable.
High Risk takes priority at BTC return at or below −2% or breadth at or above
75% declining. Caution starts at BTC return at or below −1% or breadth at or
above 60% declining. Normal requires both metrics to clear Caution. The scanner
exposes coverage and the contributing returns.

The Phase 4 ticker price is the entry reference. It may drift by up to 0.25
15m ATR from the trigger close and must lie strictly between the stop and
target. The version 1 model uses a 10 USDT all-in notional cap, a 0.10 USDT
planned loss cap, 10 basis points in fees per side, and 5 basis points in
slippage per side. These fixed scenario inputs are recorded with each
evaluation. They are independent of any balance or fee schedule. No environment
setting is required.

Let `s = (spread bps / 2 + slippage bps) / 10000` and `f = fee bps / 10000`.
Set the buy fill to entry × (1 + s). The target and stop fills are each their
reference price × (1 − s). Apply one fee of `f` times each effective fill
notional. The unit outlay is buy fill × (1 + f). Net target unit profit is
target fill × (1 − f) minus unit outlay. Net stop unit loss is unit outlay minus
stop fill × (1 − f). Use the lesser of notional cap divided by unit outlay and
loss cap divided by unit loss. Round the quantity down to 18 decimals and
recheck both caps. Require positive size, positive reward and risk, strict
stop < buy < target fill prices, and net reward-to-risk of at least 1.5:1.
Gross target P/L is quantity × (target − entry). Net target P/L and stop
loss use quantity times their respective net unit scenarios. Financial values
use Decimal and are serialized as decimal strings in the API.

The net estimate is a target scenario with uncalibrated win probability. The
stop scenario assumes an adverse fill as modeled. Actual loss can be greater.
All scanner decisions are analysis only. Phase 6 owns order authorization,
sizing, and exchange and account checks.

## States and rank

**Developing** requires valid context, setup, and market checks with a trigger
pending. **Ready** requires a confirmed trigger, passing market checks, and a
valid costed plan. **Invalidated / Expired** includes missing evidence, no
qualifying setup, failed gates, or an expired trigger. The row and detail show
the reason and the detail carries passed, pending, or failed checks. On
invalidation, the last proposal for that evaluation becomes historical and its
Ready rank disappears. The previous cutoff can be opened as expired within
the same lineup and mode revision. A new lineup or mode revision starts a new
evaluation identity. The API and browser each apply freshness checks. The
browser compares the market timestamps from the API's database snapshots when
list and detail requests overlap. An invalidation remains effective after the
detail closes until the list confirms a newer market snapshot.

The score is the sum of each normalized value multiplied by its weight. Clamp
each value to [0, 1]. Sort descending by score, then ascending by symbol and
stable strategy identifier.

| Factor | Weight | Normalized value |
| --- | --- | --- |
| Net target profit | 20% | Net target P/L divided by twice the scenario loss cap. |
| Evidence quality | 20% | Passed share of three checks. Relative quote volume ≥ 1.5, positive candle body ≥ half its range, and average daily quote volume ≥ twice the Phase 4 floor. |
| Reward-to-risk | 15% | Net reward-to-risk divided by 3. |
| Liquidity | 10% | Shallower book depth divided by four times the Phase 4 floor. |
| Spread | 10% | One minus spread divided by the Phase 4 ceiling. |
| Fees | 10% | One minus buy and target fees divided by gross target P/L. |
| Volatility | 5% | One minus the 15m ATR share divided by the 2% ceiling. |
| Entry quality | 10% | One minus the absolute price drift divided by 0.25 ATR. |

## Access, rollout, and recovery

| Actor | Scanner access |
| --- | --- |
| Signed-out, expired, or revoked session | Both opportunity reads require the server's owner check. |
| Signed-in owner | Same-origin GET on `/api/market-data/opportunities` and `/api/market-data/opportunities/{id}` in the server-confirmed environment and current scanner scope. Reads are passive. The detail accepts a positive decimal ID in the bigint range. |
| Worker runtime role | The Phase 4 lease serializes the writer with lineup updates. The transaction uses the environment RLS setting, rechecks the mode revision, and writes the signal, a single proposal for that evaluation, and append-only decision audit together. |
| Migration role | Adds optional evaluation identity and its scoped uniqueness, and seeds three read-only version 1 rows in a scanner catalog. A dedicated scanner code is unique per version. Legacy signals and strategy versions keep null scanner identities, including versions whose names and metadata resemble scanner entries. |

Public candles and market status are shared. Signals, plans, and decision
events stay in the active Paper or Live environment. Caller-supplied scope,
out-of-scope IDs, and late worker results cannot select another environment's
records. Public lineup availability does not confer order authorization.

Back up the local database, apply `20261230_05` with the existing migration
role, then start the matching API and worker. Check `alembic current` and
`alembic check`. Review the ready route, worker heartbeat, and scanner
availability before using new analysis. A failed migration transaction rolls
back. Diagnose the database error before retrying. If a deployed revision needs
repair, keep the writer stopped, preserve the database and logs, and apply a
forward revision. The previous application can read the additive schema. Use a
verified backup for database recovery if a forward fix cannot recover the data.

A stale feed should remove Ready ranks. After the worker restarts, verify
`/ready`, the scanner's last heartbeat, current candle cutoffs, and a new
evaluation after the inputs recover. Inspect `market_worker_retry` in protected
worker logs for persistent retries and use decision audits for Ready transitions.
The local operator owns this recovery. Production latency and alerting have not
been measured.

## Verification map

| Invariant | Evidence |
| --- | --- |
| Identical inputs yield identical decisions, checks, and ranks | `backend/tests/test_strategy_analysis.py` replays synthetic fixtures and exact Decimal and boundary cases. |
| Proposals, decisions, and scope are consistent | `backend/tests/test_opportunities.py` exercises the leased worker, fixture-fed ingestion, real PostgreSQL runtime role, and owner-authenticated API. It includes races, recovery, invalidation, and unchanged execution state. |
| Legacy data survives migration | Run `alembic upgrade head`, `alembic current`, `alembic check`, and repeat the upgrade on disposable PostgreSQL from an empty schema and a populated Phase 4 schema. Include legacy version 1 strategies named `breakout` and `phase-five/breakout` with linked signals and proposals. Verify those rows and the three separate scanner versions. |
| Filters, rank, evidence, and expiry | Run frontend tests, lint, and build. Use desktop Chrome via the same-origin Vite proxy with the disposable database and fixture-fed worker. Open a plan, verify costs and rank, exercise stale-to-current recovery, sign out, expire a session, and switch to Live. |
