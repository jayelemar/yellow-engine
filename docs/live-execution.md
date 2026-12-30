# Binance Spot Live Manual

Live Manual requires the owner to approve every buy. The app reviews current account balances, market evidence, risk settings, and exchange order limits before sending an approved order. A Binance-side stop protects the filled quantity when verified. The local worker handles take-profit and defensive exit decisions while it is running. A stop can execute at a worse price than its trigger.

## Local setup

1. Use a separate disposable PostgreSQL database for Spot Testnet. Apply Alembic through `20261230_10` with the migration role before starting the API and worker.
2. Put your Testnet key and secret in the ignored project-root `.env` as `BINANCE_TESTNET_API_KEY` and `BINANCE_TESTNET_API_SECRET`. Restrict the file to its owner. Testnet permissions are `TRADE` and `USER_DATA`. The account may additionally have `USER_STREAM` reserved for future use.
3. Set `BINANCE_SPOT_TARGET=testnet` for the isolated API and worker. The dashboard identifies virtual funds in Live Manual. `disabled` is the default.
4. Sign in and wait for account reconciliation. Select Live Manual in Settings and confirm the environment change. Set the Live capital allocation and daily loss, weekly loss, and drawdown limits in risk settings. Available Spot USDT is read from Binance and the configured reserve applies independently.
5. In the Dashboard, review a ready Live signal and confirm the displayed order terms. You can reject it in the same preview. The journal shows observed order outcomes, fills, fees and any residual quantity.

Production requires `BINANCE_SPOT_TARGET=production` and the separate `BINANCE_SPOT_API_KEY` and `BINANCE_SPOT_API_SECRET`. Restrict the Binance key to the required Spot operations, with withdrawals, Futures, margin and transfers disabled. Apply an IP restriction where practical. Binance Testnet and production each use a database bound to the corresponding account and target. Key rotation for the same account preserves that binding.

## Authorization and state

| Operation | Authority and checks |
| --- | --- |
| Read Live status | Active owner session and the selected Live target |
| Review a proposal | Active owner session, trusted browser origin and current Live Manual mode |
| Approve or reject | Current owner session, trusted browser origin, exact preview revision and mode |
| Confirm additional Spot funding | Current owner session, trusted browser origin, current target and mode revision, exact signed USDT increase and clear orders |
| Reconcile a completed Binance sale | Current owner session, trusted browser origin, and signed order history and balances for the current target and mode revision. Active positions require Live Manual. Retained residuals can also be reconciled from Paper. |
| Submit a buy | Fresh account, market, risk, order filters and verified protection eligibility after explicit owner approval |
| Protect or exit | Background worker, reconciled app-owned position and current exchange evidence |
| Write scoped execution records | Runtime role with the Live environment, target and account set on the transaction |

The backend owns the credentials, fixed exchange URLs, order intent and reconciliation. A client order ID is written before a request can leave the app. Duplicate approval or a lost response is resolved against the durable intent and orders on Binance. Exchange acknowledgments are followed by queries for actual order status and fills.

The app tracks the side, exact fill amount and price, and the asset and amount of each commission. Third-asset commissions use a USDT valuation for estimated net P/L. Residual coins below the exchange minimum remain in their original asset and are shown separately from realized USDT proceeds. The Dashboard and Journal show 12 residuals at a time. Use **Older residuals** or **Newer residuals** to find a retained balance. The app sells only the portion attributable to its own position.

## Operator response

- For an unresolved request, compare the expected order with Binance order history and allow the worker to reconcile the existing client order ID before submitting anything else. Keep its local state intact across restarts.
- For unverified protection, inspect the visible exposure and open orders in Binance. Restore eligible protection or close the actual remaining position in Binance after confirming the previous order state. Keep other activity on the account paused during reconciliation.
- After closing in Binance, open the Dashboard and use **Reconcile a completed sale** for the managed position. Copy the Binance order ID of a single filled Spot market or limit sell that covered the exact remaining managed quantity. This requires terminal managed orders and clear Binance open orders. The app compares the order, fills, same-pair trade history and balances with its records before closing the position locally. Multiple manual sales, partial external closes, unrelated trades on the same pair during the position, and incomplete history remain blocked for investigation. The action reads Binance and records verified evidence locally.
- If Binance accepts a direct USDT sale of a retained residual, use **Reconcile a completed residual sale** for that trade under **Outstanding residual balances**. Enter the order ID of the single filled sell that cleared the retained quantity. Wait until the active Live slot and Binance order list are clear. If a balance discrepancy blocks switching to Live, use the same control from the Paper Dashboard. When the signed history and balances match, the journal keeps the earlier fills and realized P/L, records the additional proceeds and fees, and marks the residual closed.
- After sending additional USDT to Spot, wait for the Dashboard to show the observed increase. Verify that it matches your deposit or transfer and select **Confirm USDT funding** with the displayed amount. You can do this while Paper is selected, including when the unreconciled balance blocks entering Live. The signed Spot total must have increased by the exact amount, all other tracked balances must match, and the account must have no active managed Live position or pending Binance order. The first confirmed deposit into an empty account establishes the drawdown baseline. Later deposits increase available capital while preserving the journal, P/L, and measured drawdown. An unexplained increase or a balance decrease remains blocked.
- For a worker or database interruption, any verified stop already accepted by Binance can remain active. Restart the local services, verify the account snapshot and active orders, and review the current Manual status before approving another buy.
- To rotate a key, configure the replacement for the same account and target, restart and verify reconciliation, then revoke the previous key in Binance. For a potentially exposed key, revoke it immediately, inspect the exchange directly, and restore connectivity with a replacement key after reviewing open exposure.
- To roll back application code, preserve the additive database revision and verify all exchange exposure first. Disable new submission through the backend target configuration. Keep the exchange-side stop and durable evidence available for recovery.

## Verification map

| Workflow | Required evidence |
| --- | --- |
| Account and data isolation | Fresh and populated PostgreSQL migration checks, scoped runtime-role tests, and paired Testnet credentials and database |
| Live review and buy | Signed-in browser preview, rejected proposal with zero submissions, explicit approval and one reconciled buy |
| Protection and exit | Spot Testnet order readbacks showing the native stop, reconciled fills and automatic exit with virtual funds |
| Duplicate or uncertain execution | Deterministic timeout, approval-concurrency and partial-fill tests on disposable PostgreSQL |
| Funding and operator sale recovery | Owner and browser-origin API regressions in `backend/tests/test_live_recovery.py` with signed Spot responses simulated on disposable PostgreSQL. Cover exact funding, working orders, unrelated fills, balance mismatches, retained residuals, and changes to the active trade during recovery. |
| Live status and residual history | Live dashboard and journal tests in `frontend/src/test/App.test.tsx` cover unavailable reads disabling actions and residual page navigation. PostgreSQL status tests cover page boundaries and retained fill evidence. |
| Production guardrails | Credentials disabled by default, target/account binding, separate fixed hosts and no production requests in verification |

[Binance Spot Testnet](https://developers.binance.com/en/docs/products/spot/testnet/general-info) · [Binance Spot order filters](https://developers.binance.com/en/docs/products/spot/filters) · [Binance Spot account trade history](https://developers.binance.com/en/docs/catalog/core-trading-spot-trading/api/rest-api/account#my-trades)
