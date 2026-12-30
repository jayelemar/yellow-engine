# Paper execution

In **Paper Manual**, open **Market Scanner** and review **Paper approvals**. Each current Ready signal can show its assessed quantity, limit, all-in spend, stop, and target. **Approve simulated buy** reruns the independent risk check immediately. **Reject** dismisses that signal. If the order has changed materially, review the refreshed approval. In **Paper Automated**, explicitly enable automation in **Settings**. The worker considers current opportunities in scanner rank order and submits at most one independently approved entry.

The **Dashboard** shows Paper cash, net realized and unrealized P/L, protective levels, and recent execution alerts. The **Trading Journal** includes approved and rejected buys, fills, fees, funding adjustments, protection changes, exits, and failures. Expand an execution to see individual fill quantities and fees. Paper orders use USDT and all results are simulated.

## Fills, protection, and funding

- A buy is priced using the fresh ask, configured adverse slippage, and current symbol filters. It can consume visible liquidity at or below the approved limit. A partial buy records the fill, cancels the remainder, and protects the filled quantity in the same database transaction. Replay and retries use the recorded order identity and consume a signal once.
- A sell uses executable bids with adverse slippage. Its submitted amount observes the current market lot and notional filters. After a partial exit the sellable remainder stays under management. A below-minimum residual is held in its original asset, shown separately from usable cash, and reassessed for a valid USDT sale when possible. A gap may produce a fill below the protective stop.
- The currently verified stop and target are automatic in both modes. Severe liquidity is a known-empty bid, bid depth below the scanner floor, or a spread at least twice the scanner ceiling. The worker attempts a valid exit with available liquidity and surfaces an alert when execution is incomplete or unavailable. One closed 15-minute candle below the saved strategy reference can trigger a defensive exit. The references are the Breakout level, Trend Following trigger EMA20, and Mean Reversion trigger lower Bollinger Band.
- At one original price-risk unit of favorable movement, the worker may tighten to a filter-valid modeled break-even stop. One extension is enabled by default in Paper settings. At the original target, extension requires a complete Normal market, the scanner's bullish 4h trend condition, a bullish closed 15-minute candle with taker-buy quote share above 50%, and healthy spread and depth. It raises the target by half the original entry-to-target price distance and verifies a tighter stop that protects at least half the original modeled net target profit. Every extension is journaled and surfaced on the dashboard. If qualification fails, the worker attempts the original target sale.
- After the first eligible order initializes the Paper ledger, use **Confirm Paper funding adjustment** in **Settings**. The difference between the confirmed and prior funded USDT changes free cash. Reductions must fit unreserved cash. The PHP conversion confirmation can also move simulated funding and records its quote. Allocation caps sizing. Funding adjustments are separate from fees and trading profit.

## Recovery and access

| Context | Behavior |
| --- | --- |
| Signed-out, expired, or revoked owner session | Paper data and actions require a current owner session. |
| Signed-in Paper owner | Paper approvals and funding updates require the authorized origin and current revisions. Approvals are available in Manual. Reads are passive. |
| Paper worker | The leased worker writes scoped Paper records. It rechecks mode, price, account state, and filter evidence before accepting an order. Protective exits continue in Manual. |
| Live selected | The API selects the Live scope. Paper balances, journal, and approval actions are unavailable there. |
| PostgreSQL unavailable or worker offline | Simulated execution waits. The worker reassesses protection and executable liquidity on fresh evidence after recovery. |

An API startup or replacement worker starts in Manual. The worker requires a current API session whose database startup reset committed before it can automate a new entry. Activate automation explicitly after restart. Mode changes preserve protection. On market recovery, the worker checks repaired candles in order and reprices an already-triggered exit with fresh executable evidence. Finish and reconcile open positions and orders before switching environments. A recorded dust-only outcome remains visible separately from a fully liquidated position.

Apply Alembic `20261230_08` with the migration role before starting the matching services. Existing Phase 6 and Phase 7 records remain readable. Paper can pool sellable residuals of the same asset into one order and allocates its fills and costs back to the contributing positions. After a failed upgrade, identify the current revision and verify the failure against a disposable database. Recover using a verified backup or a forward repair. For execution problems, inspect Paper journal reasons and the worker heartbeat. A ledger mismatch blocks simulated orders and funding changes. Reconcile cash, fills, recorded quantities and cost basis from the durable records before resuming.

## Replay recorded evidence

From `backend/`, run:

```bash
rtk proxy ../.venv/bin/python -m app.paper_replay /path/to/recording.json
```

The recording carries a source label, opening USDT, risk policy, optional starting Paper exposure and residuals, and chronological events. An event carries its timestamp and symbol, and can carry an executable book snapshot, symbol rules, market assessment, closed-candle context, and an entry proposal with its strategy setup reference. The [replay test fixture](../backend/tests/test_paper_execution.py) shows the format and a bounded example. The command compares identical inputs with extensions off and on and reports net realized P/L, fees, remaining exposure, and the modeled profit given back after a target.

Optionally add `--stored-observations BTCUSDT <start-ISO-with-zone> <end-ISO-with-zone>` to load a bounded read-only range from the configured public market observations. Minute-level rows supply sampled prices. Executable fills require ordered book and filter evidence. A missing extension check falls back to the original target if the sale is supported. Missing execution evidence is counted as unevaluable. Replay uses isolated in-memory scenario state. Coverage depends on the supplied window and determines what the comparison can establish.

## Verification map

| Entry point | Expected evidence |
| --- | --- |
| Scanner, Settings, and dashboard | A signed-in desktop Chrome owner can reject and approve, see a partial fill and automatic exit, adjust Paper funding, observe automatic entry, and verify the Manual reset and persistent Live warning. Use a synthetic owner, disposable database, the local API, and worker fixtures. |
| Paper account and execution | `backend/tests/test_paper_execution.py` covers fills, cost and quantity reconciliation, stop and target behavior, evidence gaps, and replay. `backend/tests/test_paper_integration.py` covers mode, identity, access, funding, and persisted orders with the disposable PostgreSQL roles. |
| Upgrade | On fresh and populated `20261230_06` disposable databases, run `rtk proxy alembic upgrade head`, `rtk proxy alembic current`, and `rtk proxy alembic check`. Verify existing market data and separate role permissions. |
| Replay | Run the command twice on the same recording and compare output. Record market evidence coverage for the historical window and distinguish simulated fixture results. |
