# Entry risk and position sizing

The dashboard shows the current market and account state. The owner can edit
the active environment's risk policy in Settings and review a decision beside
each scanner trade proposal. Scanner Ready describes the strategy result. A
fresh Phase 6 decision provides the independent entry assessment and expires
with its earliest input. This phase ends at proposal review.

## Capital, FX, and loss limits

- Set opening capital in USDT directly or enter a reference amount in PHP
  and a manual PHP-per-USDT rate with its source and observation time. Save the
  settings, review the server's USDT conversion, then confirm the opening
  amount. Quotes expire after 24 hours. Expiry makes new PHP conversions
  unavailable. The confirmed USDT budget keeps its recorded quote evidence
  and can still be assessed.
- Set daily and weekly realized loss caps in USDT and maximum drawdown as a
  fraction for each environment. A missing value produces
  `risk_settings_incomplete` and displays the missing settings. Paper can
  evaluate an opening snapshot with no order, fill, or position records. Live
  requires a reconciled account source from the account-integration phase.
  Unexpected Paper activity requires a reconciled Paper source from the
  execution phase.
- Eligible capital is net deposits plus reinvested realized gains up to the
  configured reinvestment share, minus realized losses. Gains and losses are
  measured after fees. Cap eligible capital by the configured allocation or
  opening budget. Apply the reserve percentage to the capped amount. The
  spendable balance is the lesser of the capped amount and free USDT, minus
  the reserve and floored at zero. The planned loss budget is risk per trade
  times capped eligible capital. Free USDT comes after locks or reservations.
- Daily and weekly loss windows use Asia/Manila midnight and Monday. Reaching
  a limit latches the pause through that window. The worker clears an elapsed
  latch only when reconciled evidence for the new window and all remaining
  proposal gates pass. A policy edit first records any breach measured
  under the prior limits. A latched pause displays the measured loss and
  cap that triggered it. Compare flow-adjusted equity to its
  comparable high-water value for drawdown. Reaching the threshold latches
  capital protection across process restarts. Acknowledgment requires fresh
  reconciled equity below both the breached threshold and the current
  threshold. Reassessment also checks the other active limits.
- If settings change while a draft is open, select **Load current risk settings**
  before reapplying the edits.

## Market evidence

Every worker publication assesses BTC, the latest aligned closed candles in
the current lineup, and timestamped top-of-book and depth observations. The
market state takes the highest triggered severity. Incomplete required
coverage pauses entry, as do Caution and High Risk. Recovery requires a fresh
Normal assessment, valid symbol evidence, and passing account checks.

| Evidence | Caution | High Risk |
| --- | --- | --- |
| BTC closed 4h return | ≤ −1% | ≤ −2% |
| Share of declining 1h pairs | ≥ 60% | ≥ 75% |
| Share of pairs above the 2% 15m ATR limit | ≥ 40% | ≥ 60% |
| Median 1h taker-sell share of quote volume | ≥ 60% | ≥ 70% |
| Median correlation to BTC when breadth reaches 60% | ≥ 0.70 | ≥ 0.85 |
| Share of pairs below the Phase 4 depth floor | ≥ 25% | ≥ 50% |
| Share of pairs above the Phase 4 spread ceiling | ≥ 25% | ≥ 50% |

Taker-sell share is one minus taker-buy quote volume divided by total quote
volume. Correlation uses Pearson correlation between aligned sequences of 24
closed hourly returns. Each factor needs at least three eligible contributors
and 70% of its applicable lineup, rounded up. BTC return uses BTC evidence
alone, and the correlation sample excludes BTC. Missing or stale sources,
zero-volume selling-pressure readings, and zero-variance correlations do not
count. Public filter metadata expires at two minutes. Reference prices and
quotes expire at 30 seconds. The worker heartbeat allows 15 seconds, and
decisions expire by the next 15m candle boundary or midnight in Manila.
Book depth and spread use the book timestamp independently of the ticker.
A known-empty side contributes zero depth.

## Sizing and decisions

The pure evaluator uses Decimal inputs. It models a priced buy from the current
ask plus configured adverse slippage. The modeled stop and target sells use
the spread's adverse half and sell slippage. The stop is rounded up to avoid
loosening it, the target is rounded down, and the priced buy is rounded up.
The final priced buy must fit the proposal's drift bound.
Fees apply once to each modeled fill. Quantity rounds down to the applicable
exchange increments within both the all-in spendable USDT and modeled loss
budgets. The assessment checks price, lot, notional, price band, and available
account-specific constraints. Phase 5's 1.5 minimum net reward-to-risk uses
Phase 6 estimates. Gaps, slippage, and execution failures can cause losses
larger than the modeled stop loss. [Binance Spot filters](https://developers.binance.com/en/docs/products/spot/filters)

Price-band and market notional checks use the public WebSocket reference
price when present. An explicit absence permits using a recent last trade
for a zero window or the public REST average for the exact required window.
A missing rule or a stale or unsupported reference blocks affected proposals.
Market-order feasibility has a separate typed input and uses the applicable
market lot and notional flags. The scanner uses the priced-buy assessment.
[Binance public market endpoints](https://developers.binance.com/en/docs/products/spot/faqs/market_data_only)

The read-only risk contract returns `approved`, stable `reasons[].code`,
environment, proposal and data revisions, evaluated time, expiry, and size
details when applicable. Examples include `proposal_not_current`,
`market_caution`, `daily_loss_limit`, and `exchange_min_notional`. The server
selects the environment and verifies the proposal against the current
publication, signal, and mode. The worker and aggregate risk snapshot use
the same ordered publication ID. The scanner compares that ID and the
active policy revision before showing checked sizing. A pass waits for the
matching worker publication and its approval audit. For future order paths, load fresh server
evidence and rerun the authority against the exact intended order immediately
before any submission.

## Access, rollout, and recovery

| Principal | Access |
| --- | --- |
| Signed-out browser | Risk data and mutations require a valid owner session. |
| Signed-in owner | Can read and update risk settings in the server-selected environment. Mutations require the authorized origin, an active session, and current mode and policy revisions. |
| Runtime role | Can read and update scoped policy and protection fields. Public snapshots use bounded market reads. Risk transitions and their append-only audits commit together. |
| Migration role | Applies additive schema changes. Keep it separate from the application runtime. |

The local operator handles persistent evidence failures. Check the dashboard
reason and source time, then check the worker and database status. For
`market_history_retry`, `risk_history_unavailable`, or
`risk_reference_unavailable`, verify public feed recovery and wait for fresh
evidence. For a settings conflict, read the current mode and policy before
resubmitting. Treat unexpected configuration-change or mutation-denial audit
events as a signal to use the local authentication incident procedure.

Apply Alembic revision `20261230_06` before starting the Phase 6 API and worker.
Existing candle rows have nullable taker-buy quote volume. The worker fills
missing values for the current 25-hour lookback from the public kline feed.
Existing market and trading records remain readable during the additive
upgrade. If an upgrade fails, check its revision and the first reported error
on disposable data. Recover through a verified backup or forward repair.

## Verification

| Workflow | Evidence |
| --- | --- |
| Exact sizing, caps, FX ages, and market factors | `backend/tests/test_entry_risk.py` replays typed fixtures. |
| Policy access and fresh proposal assessment | `backend/tests/test_risk_integration.py` uses PostgreSQL roles, fixture market data, and a synthetic owner. |
| Owner settings, limits, and recovery in the browser | Use desktop Chrome on the authorized local origin with a disposable database. Save Paper limits and a manual FX quote, confirm the converted budget, and review accepted, blocked, and expired proposals. Exercise a Caution pause and recovery, then switch to Live to verify isolation and the Live warning. |
| Upgrade compatibility and persistence | Compare fresh and Phase 5-baseline disposable databases with `alembic upgrade head`, `alembic current`, and `alembic check`. Verify preexisting candle and proposal rows plus scope and audit grants. |
