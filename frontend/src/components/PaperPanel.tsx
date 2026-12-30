import { useCallback, useState } from 'react'
import { ArrowDown, ArrowUp } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { useTradingMode } from '@/hooks/use-trading-mode'
import { useVisibleSnapshot } from '@/hooks/use-visible-snapshot'
import { riskLabel } from '@/lib/risk'

interface Approval {
  signal_id: string
  symbol: string
  strategy: string
  revision: number
  expires_at: string
  terms: {
    quantity: string | null
    max_spend: string | null
    limit: string | null
    stop: string | null
    target: string | null
    fee_bps: string | null
    slippage_bps: string | null
    reasons: string[]
  }
}

interface Position {
  id: string
  mark_value_usdt: string | null
  net_unrealized: string | null
  position: {
    symbol: string
    quantity: string
    average_entry: string
    stop: string
    target: string
    mark: string | null
    mark_at: string | null
    dust: string | null
    health: string | null
    extended: boolean
  }
}

interface JournalItem {
  id: string
  kind: string
  at: string
  operation_mode: string
  net_pnl: string | null
  details: {
    reason?: string
    symbol?: string
    state?: string
    amount?: string
    execution?: {
      requested: string
      reason: string | null
      fills: { quantity: string; price: string; fee: string }[]
    }
  }
}

interface PaperStatus {
  environment: 'paper'
  mode_revision: string
  server_time: string
  wallet: {
    funded: string
    free: string
    reserved: string
    fees: string
    gross_realized: string
    net_realized: string
    reconciled: boolean
    holdings_value_usdt: string | null
    estimated_total_usdt: string | null
    estimated_total_php: string | null
    estimated_net_pnl_usdt: string | null
    estimated_net_pnl_php: string | null
  } | null
  approvals: Approval[]
  positions: Position[]
  journal: JournalItem[]
}

const paperLabels: Record<string, string> = {
  paper_approval_changed: 'The order preview changed. Review the updated approval.',
  paper_approval_expired: 'The opportunity is no longer current.',
  paper_approval_refreshing: 'Market evidence is refreshing. Try again in a moment.',
  paper_risk_denied: 'Current risk checks blocked this buy.',
  paper_manual_required: 'Approvals are available in Paper Manual.',
  paper_mode_changed: 'The trading mode changed. Review the current mode.',
  paper_buy_approved: 'Owner-approved buy',
  paper_buy_automated: 'Automated buy',
  paper_buy_rejected: 'Buy declined',
  paper_funding_opened: 'Opening funding',
  paper_funding_adjusted: 'Funding adjustment',
  paper_target_extended: 'Take-profit extended',
  paper_stop_tightened: 'Protective stop tightened',
  paper_take_profit: 'Take-profit exit',
  paper_stop_loss: 'Stop-loss exit',
  paper_defensive_exit: 'Defensive exit',
  paper_emergency_exit: 'Liquidity exit',
  paper_emergency_exit_unavailable: 'Liquidity exit unavailable. Monitoring continues.',
  paper_exit_quote_unavailable: 'Waiting for a fresh executable quote.',
  paper_protection_unavailable: 'Simulated protection cannot currently execute.',
  paper_exit_reconciliation_required: 'Waiting to reconcile a previous exit.',
  paper_reconciliation_required: 'Paper ledger and recorded fills need reconciliation.',
  paper_residual: 'Below-minimum residual',
  paper_residual_exit: 'Residual sale',
  paper_residual_allocated: 'Residual fill allocated',
  paper_partial_fill_canceled: 'Unfilled quantity canceled',
  paper_no_executable_quantity: 'No executable quantity',
}

function label(code: string) {
  return paperLabels[code] ?? riskLabel(code)
}

function isPaperStatus(value: unknown): value is PaperStatus {
  if (typeof value !== 'object' || value === null) return false
  const data = value as Partial<PaperStatus>
  return data.environment === 'paper' && typeof data.mode_revision === 'string'
    && typeof data.server_time === 'string' && Number.isFinite(Date.parse(data.server_time))
    && Array.isArray(data.approvals) && Array.isArray(data.positions) && Array.isArray(data.journal)
}

function amount(value: string | null | undefined, unit = 'USDT') {
  return value == null ? 'Unavailable' : `${value.replace(/(\.\d*?)0+$/, '$1').replace(/\.$/, '')} ${unit}`.trim()
}

const markValueFormat = new Intl.NumberFormat(undefined, {
  minimumFractionDigits: 2, maximumFractionDigits: 2,
})
const targetDistanceFormat = new Intl.NumberFormat(undefined, {
  style: 'percent', minimumFractionDigits: 2, maximumFractionDigits: 2,
})
const displayCurrencies = ['PHP', 'USD'] as const
type DisplayCurrency = typeof displayCurrencies[number]
function portfolioFormat(currency: DisplayCurrency, signDisplay: Intl.NumberFormatOptions['signDisplay'] = 'auto') {
  return new Intl.NumberFormat(currency === 'PHP' ? 'en-PH' : 'en-US', { style: 'currency', currency, signDisplay })
}
const portfolioFormats = {
  PHP: portfolioFormat('PHP'),
  USD: portfolioFormat('USD'),
}
const pnlFormats = {
  PHP: portfolioFormat('PHP', 'exceptZero'),
  USD: portfolioFormat('USD', 'exceptZero'),
}
type ValueMovement = { value: number | null; direction: 'up' | 'down' | null }
type PortfolioMovements = { revision: string } & Record<DisplayCurrency, ValueMovement>

function nextValueMovement(currency: DisplayCurrency, estimate: string | null | undefined, previous?: ValueMovement): ValueMovement {
  const value = estimate == null ? null : Number(estimate)
  if (value == null || !Number.isFinite(value)) return { value: null, direction: null }
  if (previous?.value == null) return { value, direction: null }
  const format = portfolioFormats[currency]
  if (format.format(value) === format.format(previous.value)) return previous
  return { value, direction: value > previous.value ? 'up' : 'down' }
}

function Money({ name, value, unit, format }: {
  name: string; value: string | null | undefined; unit?: string; format?: Intl.NumberFormat
}) {
  const display = value != null && format ? `${format.format(Number(value))} ${unit ?? 'USDT'}` : amount(value, unit)
  return <div className="min-w-0"><dt className="text-muted-foreground">{name}</dt>
    <dd className="break-words font-medium tabular-nums">{display}</dd></div>
}

function takeProfitDistance({ position, mark_value_usdt }: Position) {
  if (mark_value_usdt == null || position.mark == null) return 'Waiting for a current mark'
  const mark = Number(position.mark)
  const distance = (Number(position.target) - mark) / mark
  if (mark <= 0 || !Number.isFinite(distance)) return 'Waiting for a current mark'
  if (distance <= 0) return 'At or above target'
  if (distance < 0.0001) return 'Less than 0.01% rise needed'
  return `${targetDistanceFormat.format(distance)} rise needed`
}

function PortfolioValue({ wallet, position, currency, movements, onCurrencyChange }: {
  wallet: NonNullable<PaperStatus['wallet']>
  position: Position | undefined
  currency: DisplayCurrency
  movements: PortfolioMovements | null
  onCurrencyChange: (currency: DisplayCurrency) => void
}) {
  const estimate = currency === 'PHP' ? wallet.estimated_total_php : wallet.estimated_total_usdt
  const netPnl = currency === 'PHP' ? wallet.estimated_net_pnl_php : wallet.estimated_net_pnl_usdt
  const pnl = netPnl == null ? null : Number(netPnl)
  const direction = movements?.[currency].direction
  const DirectionIcon = direction === 'up' ? ArrowUp : ArrowDown
  const directionLabel = direction === 'up' ? 'Estimated value rose' : 'Estimated value fell'
  return <section aria-labelledby="paper-portfolio-value" className="grid gap-3 rounded-lg bg-muted/50 p-4 sm:p-5">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <h2 id="paper-portfolio-value" className="text-sm font-medium">Estimated total value</h2>
      <div role="group" aria-label="Display currency" className="flex gap-1">
        {displayCurrencies.map(option => <Button key={option} size="sm"
          variant={currency === option ? 'default' : 'outline'} aria-pressed={currency === option}
          onClick={() => onCurrencyChange(option)}>{option}</Button>)}
      </div>
    </div>
    <p className="flex flex-wrap items-center gap-2 text-3xl leading-tight font-semibold tabular-nums sm:text-4xl">
      <span className="min-w-0 break-words">{estimate != null ? portfolioFormats[currency].format(Number(estimate)) : 'Unavailable'}</span>
      {estimate != null && direction ? <span role="img" aria-label={directionLabel} title={directionLabel}
        className={direction === 'up' ? 'text-green-700 dark:text-green-400' : 'text-red-700 dark:text-red-400'}>
        <DirectionIcon className="size-7" aria-hidden="true" />
      </span> : null}
    </p>
    <dl className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
      <dt className="text-muted-foreground">Estimated net P/L</dt>
      <dd className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <span className="font-medium tabular-nums">
          {pnl == null ? 'Unavailable' : pnlFormats[currency].format(pnl)}
        </span>
        {pnl != null ? <span className="text-muted-foreground">After fees and estimated exit costs</span> : null}
      </dd>
    </dl>
    {wallet.estimated_total_usdt == null
      ? <p className="text-muted-foreground">Waiting for current Paper balance and holdings values.</p>
      : currency === 'PHP' && estimate == null
        ? <p className="text-muted-foreground">A current PHP/USDT quote is needed for the peso estimate.</p>
        : <p className="text-muted-foreground">
          Cash plus holdings at current marks{currency === 'USD' ? ' · 1 USDT ≈ $1' : ''}.
        </p>}
    {position ? <dl className="flex flex-wrap items-baseline gap-x-3 gap-y-1 border-t pt-3">
      <dt className="text-muted-foreground">{position.position.symbol} · To take-profit</dt>
      <dd className="font-medium tabular-nums">{takeProfitDistance(position)}</dd>
    </dl> : null}
  </section>
}

function Journal({ journal }: { journal: JournalItem[] }) {
  if (journal.length === 0) return <p className="text-sm text-muted-foreground">Paper activity will appear here.</p>
  return <ol className="divide-y">
    {journal.map(event => <li key={event.id} className="grid gap-1 py-3 text-sm">
      <div className="flex flex-wrap items-baseline gap-x-3">
        <span className="font-medium">{label(event.kind)}{event.details.symbol ? ` · ${event.details.symbol}` : ''}</span>
        <time className="text-muted-foreground" dateTime={event.at}>{new Date(event.at).toLocaleString()}</time>
        <span className="text-muted-foreground">{event.operation_mode === 'manual' ? 'Manual' : 'Automated'}</span>
      </div>
      {event.details.amount ? <span>{amount(event.details.amount)}</span> : null}
      {event.details.reason ? <span>{label(event.details.reason)}</span> : null}
      {event.net_pnl != null ? <span>Realized net P/L {amount(event.net_pnl)}</span> : null}
      {event.details.execution ? <details>
        <summary className="cursor-pointer text-muted-foreground">
          Requested {amount(event.details.execution.requested, 'units')}
          {event.details.execution.reason ? ` · ${label(event.details.execution.reason)}` : ''}
        </summary>
        <ul className="ml-5 list-disc">
          {event.details.execution.fills.map((fill, index) => <li key={index}>
            {amount(fill.quantity, 'units')} at {amount(fill.price)} · Fee {amount(fill.fee)}
          </li>)}
        </ul>
      </details> : null}
    </li>)}
  </ol>
}

function Approvals({ data, elapsed, onSessionExpired }: {
  data: PaperStatus; elapsed: number; onSessionExpired: () => void
}) {
  const [pending, setPending] = useState<string | null>(null)
  const [processed, setProcessed] = useState<{ signal: string; revision: number } | null>(null)
  const [feedback, setFeedback] = useState<{ message: string; error: boolean } | null>(null)
  const now = Date.parse(data.server_time) + elapsed
  const current = data.approvals.filter(row => now < Date.parse(row.expires_at)
    && (processed?.signal !== row.signal_id || processed.revision !== row.revision))

  async function decide(approval: Approval, approve: boolean) {
    if (pending) return
    setPending(approval.signal_id)
    setFeedback(null)
    try {
      const response = await fetch('/api/paper/approval', {
        method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        signal: AbortSignal.timeout(10_000),
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          signal_id: approval.signal_id, expected_revision: approval.revision,
          expected_mode_revision: data.mode_revision, approve,
        }),
      })
      if (response.status === 401) return onSessionExpired()
      if (response.status === 409) {
        const body = await response.json()
        setFeedback({ message: label(body.detail.code), error: true })
      } else if (response.ok) {
        setProcessed({ signal: approval.signal_id, revision: approval.revision })
        setFeedback({ message: approve ? 'Approval processed. See the Paper journal for the execution result.' : 'Paper buy declined.', error: false })
      } else throw new Error('Paper approval unavailable')
    } catch {
      setFeedback({ message: 'The response could not be confirmed. Check the Paper journal before retrying.', error: true })
    } finally {
      setPending(null)
    }
  }

  return <Card>
    <CardHeader><CardTitle>Paper approvals</CardTitle><CardDescription>Simulated buys in Paper Manual</CardDescription></CardHeader>
    <CardContent className="grid gap-4">
      {feedback ? <p role={feedback.error ? 'alert' : 'status'} className="text-sm">{feedback.message}</p> : null}
      {current.length === 0 ? <p className="text-sm text-muted-foreground">No current approvals.</p> : null}
      {current.map(approval => <article className="grid gap-3 border-t py-3" key={approval.signal_id}>
        <h3 className="font-medium">{approval.symbol} · {label(approval.strategy)}</h3>
        <dl className="grid grid-cols-2 gap-3 text-sm md:grid-cols-5">
          <Money name="Quantity" value={approval.terms.quantity} unit="" />
          <Money name="Maximum spend" value={approval.terms.max_spend} />
          <Money name="Limit price" value={approval.terms.limit} />
          <Money name="Stop" value={approval.terms.stop} />
          <Money name="Target" value={approval.terms.target} />
          <Money name="Simulated fee per side" value={approval.terms.fee_bps} unit="bps" />
          <Money name="Adverse slippage per side" value={approval.terms.slippage_bps} unit="bps" />
        </dl>
        {approval.terms.reasons.length ? <p className="text-sm">{approval.terms.reasons.map(label).join(' · ')}</p> : null}
        <div className="flex flex-wrap items-center gap-2">
          <Button disabled={pending !== null || approval.terms.quantity == null || approval.terms.reasons.length > 0}
            onClick={() => void decide(approval, true)} aria-label={`Approve simulated buy for ${approval.symbol}`}>Approve simulated buy</Button>
          <Button variant="outline" disabled={pending !== null} onClick={() => void decide(approval, false)}
            aria-label={`Reject simulated buy for ${approval.symbol}`}>Reject</Button>
          <span className="text-sm text-muted-foreground">Expires <time dateTime={approval.expires_at}>{new Date(approval.expires_at).toLocaleTimeString()}</time></span>
        </div>
      </article>)}
    </CardContent>
  </Card>
}

export function PaperPanel({ view, onSessionExpired }: {
  view: 'approvals' | 'dashboard' | 'journal'; onSessionExpired: () => void
}) {
  const [currency, setCurrency] = useState<DisplayCurrency | null>(null)
  const [movements, setMovements] = useState<PortfolioMovements | null>(null)
  const recordValue = useCallback((data: PaperStatus) => {
    setMovements(previous => {
      const sameMode = previous?.revision === data.mode_revision ? previous : null
      return {
        revision: data.mode_revision,
        PHP: nextValueMovement('PHP', data.wallet?.estimated_total_php, sameMode?.PHP),
        USD: nextValueMovement('USD', data.wallet?.estimated_total_usdt, sameMode?.USD),
      }
    })
  }, [])
  const { mode, available, pending } = useTradingMode()
  const show = mode?.environment === 'paper' && (view !== 'approvals' || mode.operation_mode === 'manual')
  const snapshot = useVisibleSnapshot(
    show && available && !pending ? '/api/paper' : null, isPaperStatus, onSessionExpired,
    view === 'dashboard' ? recordValue : undefined,
  )
  if (!show) return view === 'journal' ? <p className="text-sm text-muted-foreground">Select Paper to view simulated activity.</p> : null
  const data = snapshot.data?.mode_revision === mode.revision && !snapshot.snapshotExpired && !snapshot.readFailed ? snapshot.data : null
  if (!data) return <p role="status" className="text-sm text-muted-foreground">{snapshot.readFailed ? 'Paper status is unavailable.' : 'Waiting for current Paper status…'}</p>
  if (view === 'approvals') return <Approvals key={data.mode_revision} data={data}
    elapsed={Math.max(0, snapshot.now - (snapshot.requestedAt ?? snapshot.now))} onSessionExpired={onSessionExpired} />
  if (view === 'journal') return <Card>
    <CardHeader><CardTitle>Paper activity</CardTitle><CardDescription>Simulated orders, fills and protection changes</CardDescription></CardHeader>
    <CardContent><Journal journal={data.journal} /></CardContent>
  </Card>
  const alert = data.journal.find(event => [
    'paper_target_extended', 'paper_emergency_exit', 'paper_emergency_exit_unavailable',
    'paper_exit_quote_unavailable', 'paper_protection_unavailable', 'paper_exit_reconciliation_required',
    'paper_reconciliation_required',
  ].includes(event.kind) && Date.parse(data.server_time) - Date.parse(event.at) < 300_000)
  return <Card>
    <CardHeader><CardTitle>Paper account</CardTitle><CardDescription>Simulated balances and automatic exits</CardDescription></CardHeader>
    <CardContent className="grid gap-5">
      {data.wallet ? <PortfolioValue wallet={data.wallet}
        position={data.positions.find(({ position }) => position.dust == null)}
        currency={currency ?? (data.wallet.estimated_total_php != null ? 'PHP' : 'USD')}
        movements={movements?.revision === data.mode_revision ? movements : null}
        onCurrencyChange={setCurrency} /> : null}
      {data.wallet ? <dl className="grid grid-cols-2 gap-3 text-sm lg:grid-cols-5">
        <Money name="Free balance" value={data.wallet.free} />
        <Money name="Holdings value" value={data.wallet.holdings_value_usdt} format={markValueFormat} />
        <Money name="Reserved" value={data.wallet.reserved} />
        <Money name="Realized net P/L" value={data.wallet.net_realized} />
        <Money name="Fees paid" value={data.wallet.fees} />
      </dl> : <p className="text-sm text-muted-foreground">Paper accounting starts with the first approved simulated order.</p>}
      {data.wallet && !data.wallet.reconciled ? <p role="status" className="text-sm">Waiting for current reconciliation evidence.</p> : null}
      {alert ? <p role="status" className="text-sm font-medium">{label(alert.kind)}{alert.details.symbol ? ` · ${alert.details.symbol}` : ''}</p> : null}
      {data.positions.length === 0 ? <p className="text-sm text-muted-foreground">No open Paper exposure.</p> : null}
      {data.positions.map(({ id, position, mark_value_usdt, net_unrealized }) => <section key={id} className="grid gap-2 border-t pt-4">
        <h3 className="font-medium">{position.symbol} · {position.dust ? 'Residual' : 'Open position'}</h3>
        <dl className="grid grid-cols-2 gap-3 text-sm md:grid-cols-3">
          <Money name="Remaining quantity" value={position.quantity} unit="" />
          <Money name="Average entry" value={position.average_entry} />
          {position.dust ? <Money name="Estimated residual value" value={mark_value_usdt} />
            : <Money name="Current position value" value={mark_value_usdt} format={markValueFormat} />}
          <Money name="Unrealized net P/L" value={net_unrealized} />
          {!position.dust ? <><Money name="Active stop" value={position.stop} /><Money name="Active target" value={position.target} /></> : null}
        </dl>
        {position.dust || position.health ? <p className="text-sm">{label(position.dust ?? position.health ?? '')}</p> : null}
        {position.mark_at ? <p className="text-sm text-muted-foreground">Mark {amount(position.mark)} · <time dateTime={position.mark_at}>{new Date(position.mark_at).toLocaleTimeString()}</time></p> : null}
      </section>)}
    </CardContent>
  </Card>
}
