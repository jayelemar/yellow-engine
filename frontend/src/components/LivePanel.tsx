import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { useTradingMode } from '@/hooks/use-trading-mode'
import { useVisibleSnapshot } from '@/hooks/use-visible-snapshot'
import { riskLabel } from '@/lib/risk'

interface Opportunity {
  signal_id: string
  symbol: string
  strategy: string
}

interface Trade {
  id: string
  symbol: string
  status: string
  protection: string
  alert: string | null
  quantity: string
  average_entry: string | null
  stop: string | null
  target: string | null
  residual_value: string | null
  proceeds: string
  realized: string | null
  extended: boolean
  fills: { side: string; price: string; quantity: string; fee: string; fee_asset: string }[]
}

interface LiveStatus {
  target: 'disabled' | 'testnet' | 'production'
  reason: string | null
  available_usdt: string | null
  funding_increase_usdt?: string | null
  candidates: Opportunity[]
  trades: Trade[]
  residuals?: Trade[]
  next_residual_before?: string | null
}

const fields = [
  ['entry_limit', 'Buy limit', ' USDT'], ['quantity', 'Quantity', ''],
  ['buy_cost', 'Maximum estimated cost', ' USDT'], ['entry_fee', 'Estimated buy fee', ' USDT'],
  ['stop', 'Protective stop', ' USDT'], ['target', 'Take-profit target', ' USDT'],
  ['target_fee', 'Estimated fee at target', ' USDT'], ['stop_fee', 'Estimated fee at stop', ' USDT'],
  ['gross_target', 'Estimated gross profit at target', ' USDT'],
  ['net_target', 'Estimated net profit at target', ' USDT'],
  ['stop_loss', 'Estimated loss at stop', ' USDT'], ['reward_risk', 'Reward to risk', ''],
  ['spread_bps', 'Spread', ' bps'], ['slippage_bps', 'Modeled slippage', ' bps'],
] as const

interface Offer extends Opportunity {
  target: 'testnet' | 'production'
  revision: string
  mode_revision: string
  expires_at: string
  sizing: Record<(typeof fields)[number][0], string>
}

const labels: Record<string, string> = {
  live_connection_unconfigured: 'Configure Binance Spot credentials in the local backend.',
  live_account_unreconciled: 'The exchange account is awaiting reconciliation.',
  live_account_stale: 'The latest exchange account check has expired.',
  live_position_refreshing: 'Reconciling the position against the latest exchange fills.',
  live_position_valuation_unavailable: 'Waiting for a fresh Binance price to value the open position.',
  live_account_orders_present: 'Clear existing Binance orders before entering Live Manual.',
  live_account_trading_unavailable: 'The Binance account cannot currently trade.',
  live_balances_unreconciled: 'Binance balances differ from the recorded order activity.',
  live_exposure_unreconciled: 'Review the actual position and order state in Binance.',
  live_external_orders: 'An external Binance order requires reconciliation.',
  live_order_unresolved: 'An exchange order is awaiting confirmation. New buys are blocked.',
  live_protection_unavailable: 'Protection could not be verified. Review the position and open orders in Binance before restoring protection or closing the exposure.',
  live_stop_mismatch: 'The exchange stop differs from the expected protection. Review the order in Binance.',
  live_stop_undercovered: 'The Binance stop covers only part of the held quantity. New buys are blocked.',
  live_fee_valuation_unavailable: 'The exchange fee is recorded. Its USDT value is awaiting a quote.',
  live_residual_executable: 'Current filters allow a direct USDT sale of this residual. Review it in Binance.',
  live_proposal_changed: 'The proposal changed. Review a fresh quote before approving.',
  live_proposal_consumed: 'A decision has already been recorded for this signal.',
  live_proposal_repriced: 'The quote exceeds the reviewed terms. Review a fresh proposal.',
  live_proposal_expired: 'The signal has expired.',
  live_symbol_unqualified: 'Current liquidity, spread, or exchange filters block this trade.',
  live_slot_unavailable: 'An open position or order already occupies the Live trade slot.',
  live_manual_required: 'Select Live Manual to review this trade.',
  live_funding_busy: 'Complete the open or pending Binance orders before confirming funding.',
  live_funding_confirmation_required: 'Confirm the displayed USDT increase to record the funding.',
  live_funding_mismatch: 'The signed Binance balances no longer match this funding amount. Check the deposit and the tracked balances in Binance.',
  live_recovery_changed: 'The trading mode or exchange records changed while verifying. Refresh the Dashboard and try again.',
  live_recovery_order_unverified: 'Enter the order ID of one filled Binance sell for this USDT pair.',
  live_recovery_working_orders: 'Wait until all Binance orders are closed and the app has reconciled its pending requests.',
  live_recovery_inventory_mismatch: 'The sale and Binance balances do not account for the full managed position. Check the order and balances in Binance.',
  live_recovery_unavailable: 'The Binance evidence could not be verified. Check the current status before retrying.',
}

function liveLabel(code: string) {
  return labels[code] ?? riskLabel(code)
}

function isLiveStatus(value: unknown): value is LiveStatus {
  if (!value || typeof value !== 'object') return false
  const status = value as Record<string, unknown>
  return ['disabled', 'testnet', 'production'].includes(String(status.target)) &&
    Array.isArray(status.candidates) && Array.isArray(status.trades) &&
    (status.residuals === undefined || Array.isArray(status.residuals)) &&
    (status.next_residual_before == null || typeof status.next_residual_before === 'string')
}

function isOffer(value: unknown): value is Offer {
  if (!value || typeof value !== 'object') return false
  const offer = value as Record<string, unknown>
  if ((offer.target !== 'testnet' && offer.target !== 'production') ||
    typeof offer.revision !== 'string' || typeof offer.mode_revision !== 'string' ||
    typeof offer.expires_at !== 'string' || !offer.sizing || typeof offer.sizing !== 'object') return false
  const sizing = offer.sizing as Record<string, unknown>
  return fields.every(([key]) => typeof sizing[key] === 'string')
}

function price(value: string) {
  return value.replace(/(\.\d*?)0+$/, '$1').replace(/\.$/, '')
}

function TradeDetails({ trade, lastKnown }: { trade: Trade; lastKnown: boolean }) {
  const protection = lastKnown && trade.protection === 'verified' ? 'last verified' : trade.protection.replaceAll('_', ' ')
  return (
    <article className="space-y-2 rounded-md border p-4">
      <h3 className="font-semibold">{trade.symbol} · {trade.status}</h3>
      {trade.average_entry !== null ? (
        <p>Held {price(trade.quantity)} · Average entry {price(trade.average_entry)} USDT</p>
      ) : null}
      {trade.stop !== null && trade.target !== null ? (
        <p>Stop {price(trade.stop)} USDT · Target {price(trade.target)} USDT · Protection {protection}</p>
      ) : null}
      {trade.alert ? <p role="alert">{liveLabel(trade.alert)}</p> : null}
      {trade.extended ? <p role="status">Take-profit extended after Binance verified the tighter stop.</p> : null}
      {trade.residual_value !== null ? <p>Residual estimated at {price(trade.residual_value)} USDT.</p> : null}
      {Number(trade.proceeds) !== 0 ? <p>Proceeds {price(trade.proceeds)} USDT{trade.realized === null ? ' · Net P/L awaiting fee valuation' : ' · Realized net P/L ' + price(trade.realized) + ' USDT'}</p> : null}
      {trade.fills.length ? (
        <details>
          <summary className="cursor-pointer">Exchange fills and fees</summary>
          <ul className="list-disc space-y-1 py-2 pl-5">
            {trade.fills.map((fill, index) => (
              <li key={index}>
                {fill.side} {price(fill.quantity)} at {price(fill.price)} USDT · Fee {price(fill.fee)} {fill.fee_asset}
              </li>
            ))}
          </ul>
        </details>
      ) : null}
    </article>
  )
}

function CloseRecovery({ trade, disabled, reconcile }: {
  trade: Trade
  disabled: boolean
  reconcile: (orderId: string) => Promise<boolean>
}) {
  const [orderId, setOrderId] = useState('')
  const id = `binance-order-${trade.id}`
  const valid = /^(0|[1-9][0-9]{0,18})$/.test(orderId)
  const residual = trade.status === 'residual'

  return (
    <form className="space-y-2 rounded-md border p-4" onSubmit={async event => {
      event.preventDefault()
      if (!disabled && valid && await reconcile(orderId)) setOrderId('')
    }}>
      <h3 className="font-semibold">Reconcile a completed {trade.symbol} {residual ? 'residual ' : ''}sale</h3>
      <p>Use the order ID of the single filled sell that {residual ? 'cleared this retained balance' : 'closed this managed position'} in Binance.</p>
      <div className="flex flex-wrap items-end gap-2">
        <div className="space-y-1">
          <label className="block text-sm font-medium" htmlFor={id}>Binance order ID</label>
          <Input
            id={id} value={orderId} onChange={event => setOrderId(event.target.value)}
            inputMode="numeric" autoComplete="off" pattern="0|[1-9][0-9]{0,18}" maxLength={19} required
          />
        </div>
        <Button type="submit" variant="outline" disabled={disabled || !valid}>
          Reconcile Binance sale
        </Button>
      </div>
    </form>
  )
}

export function LivePanel({ onSessionExpired, view = 'dashboard' }: {
  onSessionExpired: () => void
  view?: 'dashboard' | 'journal'
}) {
  const { mode, available } = useTradingMode()
  const live = mode?.environment === 'live'
  const target = mode?.exchange_target
  const enabled = (live || view === 'dashboard') && (target === 'testnet' || target === 'production')
  const [residualPages, setResidualPages] = useState<string[]>([])
  const residualBefore = residualPages.at(-1)
  const statusPath = residualBefore ? `/api/live?residual_before=${encodeURIComponent(residualBefore)}` : '/api/live'
  const { data: snapshot, readFailed, snapshotExpired, now } = useVisibleSnapshot(enabled ? statusPath : null, isLiveStatus, onSessionExpired)
  const data = snapshot?.target === target ? snapshot : null
  const [offer, setOffer] = useState<Offer | null>(null)
  const [pending, setPending] = useState(false)
  const [message, setMessage] = useState<{ error: boolean; text: string } | null>(null)

  const increase = data?.funding_increase_usdt
  const hasResidualPage = Boolean(data?.residuals?.length || residualBefore)
  if (!enabled || (!live && !increase && !message && !hasResidualPage)) return null
  const current = offer?.mode_revision === mode?.revision && offer?.target === mode?.exchange_target ? offer : null
  const lastKnown = readFailed || snapshotExpired
  const canAct = available && !lastKnown && data != null
  const canEnter = live && canAct && mode?.operation_mode === 'manual' && !data.reason
  const canReconcile = canAct && !pending
  const canShowRecovery = view === 'dashboard' && live && mode?.operation_mode === 'manual'
  const canShowResidualRecovery = view === 'dashboard' && (!live || canShowRecovery)
  const hasActiveTrade = data?.trades.some(trade => ['entering', 'open', 'settling'].includes(trade.status))
  const authority = { target, mode_revision: mode?.revision }

  async function request(path: 'review' | 'decision' | 'funding' | 'recovery', body: object) {
    setPending(true)
    setMessage(null)
    try {
      const response = await fetch('/api/live/' + path, {
        method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
        signal: AbortSignal.timeout(30_000),
      })
      if (response.status === 401) {
        onSessionExpired()
        return false
      }
      if (!response.ok) {
        const value = await response.json()
        const reason = value.detail?.code
        if (path === 'decision') setOffer(null)
        setMessage({
          error: true,
          text: typeof reason === 'string'
            ? liveLabel(reason)
            : 'The request could not be confirmed. Review the current trade status.',
        })
        return false
      }
      if (path === 'review') {
        const value: unknown = await response.json()
        if (!isOffer(value)) throw new Error('Invalid offer')
        setOffer(value)
      } else if (path === 'decision') {
        setOffer(null)
        setMessage({ error: false, text: 'Decision recorded. Check the trade status for exchange confirmation.' })
      } else if (path === 'funding') {
        setMessage({ error: false, text: 'Binance USDT funding recorded.' })
      } else {
        setMessage({ error: false, text: 'The Binance sale was reconciled and the position is closed.' })
      }
      return true
    } catch {
      setOffer(null)
      setMessage({ error: true, text: 'The request could not be confirmed. Review the current trade status.' })
      return false
    } finally {
      setPending(false)
    }
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>{view === 'journal' ? 'Live order history' : live ? 'Live Manual' : 'Binance account'}</CardTitle>
        <CardDescription>{mode?.exchange_target === 'testnet' ? 'Binance Spot Testnet · Virtual funds' : 'Binance Spot · Production'}</CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {!data && !readFailed ? <p role="status">Waiting for Binance account status.</p> : null}
        {(live || hasResidualPage) && data?.reason && data.reason !== 'live_manual_required' ? (
          <p role="alert">{liveLabel(data.reason)}</p>
        ) : null}
        {readFailed ? <p role="alert">Live exchange status is unavailable.</p> : null}
        {snapshotExpired && !readFailed ? <p role="alert">The displayed exchange status has expired.</p> : null}
        {live && data?.available_usdt != null && view === 'dashboard' ? (
          <p>Available Spot balance <strong>{price(data.available_usdt)} USDT</strong></p>
        ) : null}
        {increase && view === 'dashboard' ? (
          <div className="space-y-2">
            <p>Binance observed an increase of <strong>{price(increase)} USDT</strong> in Spot. Confirm it if it matches a deposit or transfer you made.</p>
            <Button
              variant="outline" disabled={!canReconcile}
              onClick={() => void request('funding', { ...authority, amount_usdt: increase, confirmed: true })}
            >Confirm {price(increase)} USDT funding</Button>
          </div>
        ) : null}
        {view === 'dashboard' && canEnter && !current ? (
          <div className="space-y-2">
            <h3 className="font-semibold">Ready signals</h3>
            {data?.candidates.length ? data.candidates.map(candidate => (
              <div key={candidate.signal_id} className="flex flex-wrap items-center justify-between gap-2">
                <span>{candidate.symbol} · {candidate.strategy.replaceAll('_', ' ')}</span>
                <Button
                  variant="outline" disabled={pending}
                  onClick={() => void request('review', { signal_id: candidate.signal_id })}
                >Review {candidate.symbol}</Button>
              </div>
            )) : <p>No ready Live signals.</p>}
          </div>
        ) : null}
        {current ? (
          <section className="space-y-3 rounded-md border p-4">
            <h3 className="font-semibold">Approve {current.symbol} buy</h3>
            <dl className="grid gap-x-4 gap-y-2 sm:grid-cols-2">
              {fields.map(([key, label, unit]) => (
                <div key={key}><dt className="text-muted-foreground">{label}</dt><dd>{price(current.sizing[key])}{unit}</dd></div>
              ))}
            </dl>
            <p>Stop execution depends on exchange liquidity and may exceed the estimated loss.</p>
            <div className="flex flex-wrap gap-2">
              <Button
                disabled={pending || !canEnter || now >= Date.parse(current.expires_at)}
                onClick={() => void request('decision', { signal_id: current.signal_id, revision: current.revision, approve: true })}
              >{mode?.exchange_target === 'testnet' ? 'Approve Testnet buy' : 'Approve real buy'}</Button>
              <Button
                variant="outline" disabled={pending || !canAct}
                onClick={() => void request('decision', { signal_id: current.signal_id, revision: current.revision, approve: false })}
              >Reject buy</Button>
              <Button variant="ghost" disabled={pending} onClick={() => setOffer(null)}>Close preview</Button>
            </div>
          </section>
        ) : null}
        {message ? <p role={message.error ? 'alert' : 'status'}>{message.text}</p> : null}
        {live && data?.trades.map(trade => (
          <div key={trade.id} className="space-y-2">
            <TradeDetails trade={trade} lastKnown={lastKnown} />
            {canShowRecovery && ['open', 'entering'].includes(trade.status) ? (
              <CloseRecovery trade={trade} disabled={!canReconcile} reconcile={orderId => request('recovery', {
                ...authority, trade_id: trade.id, order_id: orderId,
              })} />
            ) : null}
          </div>
        ))}
        {hasResidualPage ? (
          <section className="space-y-2">
            <h3 className="font-semibold">Outstanding residual balances</h3>
            {data?.residuals?.map(trade => (
              <div key={trade.id} className="space-y-2">
                <TradeDetails trade={trade} lastKnown={lastKnown} />
                {canShowResidualRecovery && !hasActiveTrade ? (
                  <CloseRecovery trade={trade} disabled={!canReconcile} reconcile={orderId => request('recovery', {
                    ...authority, trade_id: trade.id, order_id: orderId,
                  })} />
                ) : null}
              </div>
            ))}
            <div className="flex flex-wrap gap-2">
              {residualBefore ? (
                <Button variant="outline" disabled={pending} onClick={() => setResidualPages(pages => pages.slice(0, -1))}>
                  Newer residuals
                </Button>
              ) : null}
              {data?.next_residual_before ? (
                <Button variant="outline" disabled={pending || lastKnown} onClick={() => {
                  const cursor = data.next_residual_before
                  if (cursor) setResidualPages(pages => [...pages, cursor])
                }}>
                  Older residuals
                </Button>
              ) : null}
            </div>
          </section>
        ) : null}
      </CardContent>
    </Card>
  )
}
