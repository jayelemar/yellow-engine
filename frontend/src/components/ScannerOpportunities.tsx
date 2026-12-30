import { useCallback, useState } from 'react'
import { Button } from '@/components/ui/button'
import { Card, CardDescription, CardHeader } from '@/components/ui/card'
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle, SheetTrigger } from '@/components/ui/sheet'
import type { MarketGateFailures } from '@/hooks/use-market-data'
import { useTradingMode, type TradingMode } from '@/hooks/use-trading-mode'
import { riskExplanation, riskLabel } from '@/lib/risk'
import { SNAPSHOT_TTL, useVisibleSnapshot } from '@/hooks/use-visible-snapshot'
import {
  currentOpportunity, isOpportunityDetail, isOpportunitySnapshot, marketSnapshotTime, matchesMode,
  OPPORTUNITIES_PATH, reasonLabels, regimeLabels, stateLabels, strategyLabels,
  type MarketRegime, type Opportunity, type OpportunityDetail, type OpportunitySnapshot,
} from '@/lib/opportunities'

const selectClass = 'min-h-9 rounded-md border bg-background px-2 text-sm text-foreground'
const HISTORICAL_WINDOW = 30 * 60_000
type MarketScope = Pick<OpportunityDetail, 'market_snapshot_at' | 'environment' | 'mode_revision' | 'risk_policy_revision' | 'risk_publication_id'>

interface RiskReading {
  approved: boolean
  reasons: string[]
  policyRevision: number
  proposalRevision: string
  proposalAt: number
  publicationId: number
  evaluatedAt: number
  expiresAt: number
  cutoff: number
}

function scopeRisk(row: Opportunity): RiskReading | null {
  if (row.risk_approved == null || row.risk_policy_revision == null || !row.risk_proposal_revision
    || !row.risk_evaluated_at || !row.risk_expires_at) return null
  return {
    approved: row.risk_approved, reasons: row.risk_reasons ?? [], policyRevision: row.risk_policy_revision,
    proposalRevision: row.risk_proposal_revision, proposalAt: Date.parse(row.evaluated_at),
    publicationId: row.risk_publication_id ?? 0,
    evaluatedAt: Date.parse(row.risk_evaluated_at),
    expiresAt: Date.parse(row.risk_expires_at), cutoff: Date.parse(row.cutoff),
  }
}

function laterRisk(previous: RiskReading | undefined, next: RiskReading) {
  if (!previous || previous.policyRevision < next.policyRevision) return true
  if (previous.policyRevision > next.policyRevision) return false
  if (next.publicationId !== previous.publicationId) return next.publicationId > previous.publicationId
  if (next.proposalAt !== previous.proposalAt) return next.proposalAt > previous.proposalAt
  if (next.proposalRevision !== previous.proposalRevision) return !next.approved
  return next.evaluatedAt > previous.evaluatedAt ||
    (next.evaluatedAt === previous.evaluatedAt && !next.approved)
}
type Withdrawal = MarketScope & { opportunity: Opportunity }
type RegimeReading = {
  at: number
  publishedAt: number
  serverTime: number
  requestedAt: number
  source: 'list' | 'detail'
  regime: MarketRegime
}
type ScannerProps = { onSessionExpired: () => void; marketGateFailures: MarketGateFailures }
const dateFormat = new Intl.DateTimeFormat(undefined, {
  dateStyle: 'medium', timeStyle: 'medium', timeZone: 'UTC',
})

function Time({ value }: { value: string }) {
  return <time dateTime={value}>{dateFormat.format(new Date(value))} UTC</time>
}

function exact(value: string) {
  if (!value.includes('.') || /e/i.test(value)) return value
  return value.replace(/0+$/, '').replace(/\.$/, '')
}

function DecimalValue({ value }: { value: string }) {
  const text = exact(value)
  const match = /^(-?\d+\.0*\d{8})\d+$/.exec(text)
  return match ? <span title={text}>{match[1]}…</span> : text
}

function displayPercent(value: string | null) {
  return value === null ? 'Unavailable' : new Intl.NumberFormat(undefined, {
    style: 'percent', maximumFractionDigits: 2,
  }).format(Number(value))
}

function RegimeSummary({ regime, stale }: { regime: MarketRegime; stale: boolean }) {
  return (
    <div className="space-y-1 rounded-lg bg-muted/55 px-3 py-2.5 text-sm">
      <p className="font-medium">Market conditions · {stale ? 'Unavailable' : regimeLabels[regime.state]}</p>
      <p className="text-muted-foreground">
        {stale ? 'Last measured: ' : ''}{regime.measured} of {regime.lineup_size} pairs measured
        {' · '}{regime.required} required · {regime.declining} declining
        {' · '}BTC 4h {displayPercent(regime.btc_return)}
      </p>
    </div>
  )
}

function withdrawOpportunity(row: Opportunity, evidence: Opportunity | undefined, serverNow: number) {
  if (row.state === 'invalidated' || evidence?.state === 'ready' ||
    (row.state === 'developing' && evidence?.state === 'developing')) return row
  const withdrawn = currentOpportunity(row, true, serverNow)
  return evidence ? { ...withdrawn, state: evidence.state, reason: evidence.reason } : withdrawn
}

function applyMarketGates(
  row: Opportunity, at: number, publishedAt: number, now: number,
  failures: MarketGateFailures, adverseRegimeAt: number,
) {
  if (row.state === 'invalidated') return row
  if (failures.publishedAt > publishedAt) {
    return { ...withdrawOpportunity(row, undefined, now), reason: 'lineup_changed' }
  }
  const publicFailure = Math.max(failures.feedAt, failures.pairAt.get(row.symbol) ?? Number.NEGATIVE_INFINITY)
  if (Number.isFinite(publicFailure) && publicFailure >= at) {
    return { ...withdrawOpportunity(row, undefined, now), reason: 'market_unavailable' }
  }
  if (Number.isFinite(adverseRegimeAt) && adverseRegimeAt >= at) {
    return { ...withdrawOpportunity(row, undefined, now), reason: 'market_regime' }
  }
  return row
}

export function ScannerOpportunities(props: ScannerProps) {
  const { mode, available, pending } = useTradingMode()
  if (!mode || !available || pending) {
    return <Card className="gap-2 p-4">
      <h2 className="font-semibold">Strategy opportunities</h2>
      <p role="status" className="text-sm text-muted-foreground">Waiting for the server to confirm the trading mode.</p>
    </Card>
  }
  return <ScopedOpportunities key={mode.revision} mode={mode} {...props} />
}

function ScopedOpportunities({ mode, onSessionExpired, marketGateFailures }: ScannerProps & { mode: TradingMode }) {
  const [state, setState] = useState('')
  const [strategy, setStrategy] = useState('')
  const [symbol, setSymbol] = useState('')
  const [sort, setSort] = useState('rank')
  const [selected, setSelected] = useState<Opportunity | null>(null)
  const [withdrawals, setWithdrawals] = useState(new Map<string, Withdrawal>())
  const [riskReadings, setRiskReadings] = useState(new Map<string, RiskReading>())
  const [latestPolicyRevision, setLatestPolicyRevision] = useState(0)
  const [latestPublicationId, setLatestPublicationId] = useState(0)
  const [regimeReading, setRegimeReading] = useState<RegimeReading | null>(null)
  const [adverseRegimeAt, setAdverseRegimeAt] = useState(Number.NEGATIVE_INFINITY)
  const { environment: activeEnvironment, revision } = mode
  const rememberRegime = useCallback((data: OpportunitySnapshot | OpportunityDetail, requestedAt: number, source: 'list' | 'detail') => {
    if (data.environment !== activeEnvironment || data.mode_revision !== revision || !data.regime || !data.published_at) return
    const at = marketSnapshotTime(data)
    const publishedAt = Date.parse(data.published_at)
    const regime = data.regime
    setRegimeReading(previous => {
      if (!previous || publishedAt > previous.publishedAt || (publishedAt === previous.publishedAt && (
        at > previous.at || (at === previous.at && regime.state !== 'normal')
      ))) {
        return { at, publishedAt, regime, requestedAt, source, serverTime: Date.parse(data.server_time) }
      }
      return previous
    })
    if (regime.state !== 'normal') setAdverseRegimeAt(previous => Math.max(previous, at))
  }, [activeEnvironment, revision])
  const rememberWithdrawals = useCallback((source: MarketScope & { server_time: string }, rows: Opportunity[]) => {
    const { market_snapshot_at, environment, mode_revision } = source
    const serverTime = Date.parse(source.server_time)
    const sourceTime = marketSnapshotTime(source)
    setWithdrawals(previous => {
      const next = new Map(previous)
      for (const [id, item] of next) {
        if (Date.parse(item.opportunity.cutoff) + HISTORICAL_WINDOW <= serverTime) next.delete(id)
      }
      for (const opportunity of rows) {
        if (opportunity.state !== 'ready') {
          const recorded = next.get(opportunity.id)
          if (!recorded || marketSnapshotTime(recorded) <= sourceTime) {
            next.set(opportunity.id, { opportunity, market_snapshot_at, environment, mode_revision })
          }
        }
      }
      return next
    })
  }, [])
  const rememberRisk = useCallback((source: MarketScope & { server_time: string }, rows: Opportunity[]) => {
    if (source.environment !== activeEnvironment || source.mode_revision !== revision) return
    const policyRevision = Math.max(source.risk_policy_revision ?? 0, ...rows.map(row => row.risk_policy_revision ?? 0))
    setLatestPolicyRevision(previous => Math.max(previous, policyRevision))
    const publicationId = Math.max(source.risk_publication_id ?? 0, ...rows.map(row => row.risk_publication_id ?? 0))
    setLatestPublicationId(previous => Math.max(previous, publicationId))
    setRiskReadings(previous => {
      const next = new Map(previous)
      const now = Date.parse(source.server_time)
      for (const [id, reading] of next) {
        if (reading.cutoff + HISTORICAL_WINDOW <= now) next.delete(id)
      }
      for (const row of rows) {
        const reading = scopeRisk(row)
        if (reading && laterRisk(next.get(row.id), reading)) next.set(row.id, reading)
      }
      return next
    })
  }, [activeEnvironment, revision])
  const rememberList = useCallback((data: OpportunitySnapshot, requestedAt: number) => {
    rememberWithdrawals(data, data.opportunities)
    rememberRegime(data, requestedAt, 'list')
    rememberRisk(data, data.opportunities)
  }, [rememberWithdrawals, rememberRegime, rememberRisk])
  const rememberDetail = useCallback((data: OpportunityDetail, requestedAt: number) => {
    rememberWithdrawals(data, [data.opportunity])
    rememberRegime(data, requestedAt, 'detail')
    rememberRisk(data, [data.opportunity])
  }, [rememberWithdrawals, rememberRegime, rememberRisk])
  const snapshot = useVisibleSnapshot(OPPORTUNITIES_PATH, isOpportunitySnapshot, onSessionExpired, rememberList)
  const detailSnapshot = useVisibleSnapshot(
    selected ? `${OPPORTUNITIES_PATH}/${selected.id}` : null, isOpportunityDetail, onSessionExpired,
    rememberDetail,
  )
  const scopeChanged = [snapshot.data, detailSnapshot.data].some(value => value && !matchesMode(value, mode))
  const data = scopeChanged ? null : snapshot.data
  const detail = scopeChanged ? null : detailSnapshot.data
  const serverNow = data && snapshot.requestedAt !== undefined
    ? Date.parse(data.server_time) + Math.max(0, snapshot.now - snapshot.requestedAt) : 0
  const detailNow = detail && detailSnapshot.requestedAt !== undefined
    ? Date.parse(detail.server_time) + Math.max(0, detailSnapshot.now - detailSnapshot.requestedAt) : 0
  const stale = snapshot.snapshotExpired || snapshot.readFailed
  const detailStale = detailSnapshot.snapshotExpired || detailSnapshot.readFailed
  const listedAt = marketSnapshotTime(data)
  const detailedAt = marketSnapshotTime(detail)
  const listedPublication = data?.published_at ? Date.parse(data.published_at) : Number.NEGATIVE_INFINITY
  const effectiveList = (data?.opportunities ?? []).map(row => {
    const effective = applyMarketGates(
      currentOpportunity(row, stale, serverNow), listedAt, listedPublication, serverNow,
      marketGateFailures, adverseRegimeAt,
    )
    const withdrawal = withdrawals.get(row.id)
    return withdrawal && matchesMode(withdrawal, mode) && marketSnapshotTime(withdrawal) >= listedAt
      ? withdrawOpportunity(effective, withdrawal.opportunity, serverNow) : effective
  })
  const listed = effectiveList.find(row => row.id === selected?.id)
  const detailRow = detail && detail.opportunity.id === selected?.id
    ? applyMarketGates(
      currentOpportunity(detail.opportunity, detailStale, detailNow), detailedAt, Date.parse(detail.published_at), detailNow,
      marketGateFailures, adverseRegimeAt,
    ) : null
  const recorded = selected && withdrawals.get(selected.id)
  const reconciledDetail = detailRow && (recorded && matchesMode(recorded, mode) && marketSnapshotTime(recorded) >= detailedAt
    ? withdrawOpportunity(detailRow, recorded.opportunity, detailNow) : detailRow)
  const effectiveDetail = reconciledDetail && (listedAt >= detailedAt
    ? withdrawOpportunity(reconciledDetail, listed, serverNow) : reconciledDetail)
  const riskNow = Math.max(serverNow, detailNow)
  const selectedRisk = selected ? riskReadings.get(selected.id) : undefined
  const displayedRegime = scopeChanged ? null : regimeReading
  const regimeAge = displayedRegime
    ? Math.max(0, Math.max(snapshot.now, detailSnapshot.now) - displayedRegime.requestedAt) : 0
  const regimeStale = displayedRegime !== null && (
    marketGateFailures.publishedAt > displayedRegime.publishedAt || regimeAge >= SNAPSHOT_TTL ||
    (displayedRegime.source === 'list' ? snapshot.readFailed : detailSnapshot.readFailed) ||
    (displayedRegime.regime.expires_at !== null &&
      displayedRegime.serverTime + regimeAge >= Date.parse(displayedRegime.regime.expires_at))
  )
  const symbols = [...new Set(effectiveList.map(row => row.symbol))].sort()
  const activeSymbol = symbols.includes(symbol) ? symbol : ''
  const visible = effectiveList
    .filter(row => (!state || row.state === state) && (!strategy || row.strategy === strategy) && (!activeSymbol || row.symbol === activeSymbol))
    .sort((a, b) =>
      Number(a.rank === null) - Number(b.rank === null) ||
      (sort === 'rank'
        ? (a.rank ?? 0) - (b.rank ?? 0)
        : sort === 'strategy' ? strategyLabels[a.strategy].localeCompare(strategyLabels[b.strategy])
        : sort === 'state' ? stateLabels[a.state].localeCompare(stateLabels[b.state])
        : (sort === 'symbol_asc' ? 1 : -1) * a.symbol.localeCompare(b.symbol)) ||
      a.symbol.localeCompare(b.symbol) || a.strategy.localeCompare(b.strategy),
    )

  return (
    <Card className="gap-0 pb-0">
      <CardHeader className="gap-3 pb-4">
        <div>
          <h2 className="text-base font-semibold">Strategy opportunities</h2>
          <CardDescription>Analysis only · Indicative USDT scenarios</CardDescription>
        </div>
        {displayedRegime && <RegimeSummary regime={displayedRegime.regime} stale={regimeStale} />}
        {effectiveList.length > 0 && (
          <div className="grid grid-cols-2 gap-2 md:grid-cols-4">
            <label className="grid gap-1 text-xs font-medium">State
              <select value={state} onChange={event => setState(event.target.value)} className={selectClass}>
                <option value="">All states</option>
                {Object.entries(stateLabels).map(([code, name]) => <option key={code} value={code}>{name}</option>)}
              </select>
            </label>
            <label className="grid gap-1 text-xs font-medium">Strategy
              <select value={strategy} onChange={event => setStrategy(event.target.value)} className={selectClass}>
                <option value="">All strategies</option>
                {Object.entries(strategyLabels).map(([code, name]) => <option key={code} value={code}>{name}</option>)}
              </select>
            </label>
            <label className="grid gap-1 text-xs font-medium">Pair
              <select value={activeSymbol} onChange={event => setSymbol(event.target.value)} className={selectClass}>
                <option value="">All pairs</option>
                {symbols.map(value => <option key={value}>{value}</option>)}
              </select>
            </label>
            <label className="grid gap-1 text-xs font-medium">Sort
              <select value={sort} onChange={event => setSort(event.target.value)} className={selectClass}>
                <option value="rank">Ready rank</option>
                <option value="symbol_asc">Pair A to Z</option>
                <option value="symbol_desc">Pair Z to A</option>
                <option value="strategy">Strategy</option>
                <option value="state">State</option>
              </select>
            </label>
          </div>
        )}
        <div role="status" className="empty:hidden text-sm text-muted-foreground">
          {stale && (data ? 'Analysis is stale. Showing the last received evidence while the scanner retries.' : 'Analysis is unavailable. The scanner will retry.')}
          {!stale && !data && (scopeChanged ? 'Waiting for the server to confirm the trading mode.' : 'Loading strategy analysis…')}
          {!stale && data && !effectiveList.length && 'Waiting for the first evaluation in this trading mode.'}
          {!stale && effectiveList.length > 0 && !visible.length && 'No opportunities match these filters.'}
        </div>
      </CardHeader>
      <Sheet open={selected !== null && !scopeChanged} onOpenChange={open => { if (!open) setSelected(null) }}>
        {visible.length > 0 && (
          <div className="overflow-x-auto border-t">
            <table className="w-full text-left text-sm" aria-label="Strategy opportunities">
              <thead className="bg-muted/60 text-xs text-muted-foreground">
                <tr>
                  {['Ready rank', 'Pair and strategy', 'State', 'Analysis'].map(name =>
                    <th key={name} scope="col" className="px-3 py-2.5 font-medium sm:px-4">{name}</th>)}
                </tr>
              </thead>
              <tbody className="divide-y">
                {visible.map(row => {
                  const risk = riskReadings.get(row.id)
                  const currentRisk = risk?.policyRevision === latestPolicyRevision
                    && risk.publicationId === latestPublicationId ? risk : undefined
                  const showPass = currentRisk?.approved && row.state === 'ready' && riskNow < currentRisk.expiresAt
                  return (
                  <tr key={row.id} className="align-top">
                    <td className="px-3 py-3 tabular-nums sm:px-4">{row.rank ?? '—'}</td>
                    <th scope="row" className="px-3 py-3 text-left font-semibold sm:px-4">
                      {row.symbol}<span className="block text-xs font-normal text-muted-foreground">{strategyLabels[row.strategy]}</span>
                    </th>
                    <td className="px-3 py-3 sm:px-4">
                      <span className={row.state === 'ready' ? 'font-semibold text-emerald-800 dark:text-emerald-300' : 'font-medium'}>
                        {stateLabels[row.state]}
                      </span>
                      <span className="block text-xs text-muted-foreground">{reasonLabels[row.reason] ?? 'Review the evidence'}</span>
                      {showPass || currentRisk?.approved === false ? <span className="block pt-1 text-xs">
                        {showPass ? 'Risk checks passed' : 'Risk blocked'}
                      </span> : null}
                    </td>
                    <td className="px-3 py-3 sm:px-4">
                      <SheetTrigger
                        render={<Button variant="outline" size="sm" />}
                        aria-label={`Open ${row.symbol} ${strategyLabels[row.strategy]} analysis`}
                        onClick={() => setSelected(row)}
                      >
                        {row.has_plan && row.state === 'ready' ? 'View plan' : 'View evidence'}
                      </SheetTrigger>
                    </td>
                  </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
        {selected && !scopeChanged && (
          <SheetContent className="w-full max-w-full gap-0 sm:max-w-xl">
            <SheetHeader className="border-b pr-12">
              <SheetTitle>{selected.symbol} · {strategyLabels[selected.strategy]}</SheetTitle>
              <SheetDescription>Analysis only · Uncalibrated</SheetDescription>
            </SheetHeader>
            {detail && effectiveDetail
              ? <DetailBody data={detail} current={effectiveDetail} stale={detailStale} serverNow={riskNow}
                  latestRisk={selectedRisk?.policyRevision === latestPolicyRevision
                    && selectedRisk.publicationId === latestPublicationId ? selectedRisk : undefined} />
              : <p className="p-4 text-muted-foreground" role="status">
                {detailSnapshot.readFailed ? 'This opportunity is unavailable for the current scanner snapshot.' : 'Loading analysis…'}
              </p>}
          </SheetContent>
        )}
      </Sheet>
    </Card>
  )
}

const planLabels = {
  reference: 'Entry reference', trigger_close: 'Trigger close', max_drift: 'Maximum entry drift',
  stop: 'Proposed stop', target: 'Proposed target', buy_fill: 'Estimated buy fill',
  target_fill: 'Estimated target fill', stop_fill: 'Estimated stop fill', quantity: 'Estimated base quantity',
  gross_target_profit: 'Gross target P/L (USDT)', net_target_profit: 'Net target scenario (USDT)',
  stop_loss: 'Estimated stop-scenario loss (USDT)', reward_risk: 'Net reward-to-risk',
  all_in_notional: 'All-in notional (USDT)', spread_bps: 'Observed spread (bps)',
  buy_fee: 'Estimated buy fee (USDT)', target_fee: 'Estimated target fee (USDT)', stop_fee: 'Estimated stop fee (USDT)',
}

const factorLabels: Record<string, string> = {
  net_target_profit: 'Net target profit', evidence_quality: 'Evidence quality',
  reward_risk: 'Reward-to-risk', liquidity: 'Liquidity', spread: 'Spread',
  fees: 'Fees', volatility: 'Volatility', entry_quality: 'Entry quality',
}

function Values({ values }: { values: [string, React.ReactNode][] }) {
  return <dl className="grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)] gap-x-3 gap-y-1.5 text-sm">
    {values.map(([name, value]) => (
      <Value key={name} name={name} value={value} />
    ))}
  </dl>
}

function Value({ name, value }: { name: string; value: React.ReactNode }) {
  return <><dt className="text-muted-foreground">{name}</dt><dd className="min-w-0 break-all text-right tabular-nums">{value}</dd></>
}

function DetailBody({ data, current, stale, serverNow, latestRisk }: {
  data: OpportunityDetail; current: Opportunity; stale: boolean; serverNow: number; latestRisk?: RiskReading
}) {
  const { decision, scenario, timeframes, quote, regime, plan_evaluated_at: planAt } = data.evidence
  const historical = current.state !== 'ready' || stale
  const risk = data.risk?.proposal_id === current.id && data.risk.environment === data.environment ? data.risk : null
  const matched = risk && latestRisk && risk.policy_revision === latestRisk.policyRevision
    && risk.proposal_revision === latestRisk.proposalRevision && risk.approved === latestRisk.approved
    && risk.reasons.length === latestRisk.reasons.length
    && risk.reasons.every((reason, index) => reason.code === latestRisk.reasons[index]) ? risk : null
  const riskApproved = Boolean(matched?.approved && latestRisk?.approved && !historical &&
    serverNow < Math.min(Date.parse(matched.expires_at), latestRisk.expiresAt))
  const riskBlocked = latestRisk?.approved === false
  return (
    <div className="min-h-0 flex-1 space-y-5 overflow-y-auto p-4 sm:p-5">
      <div role="status" className="space-y-1">
        <p className="font-semibold">{stateLabels[current.state]}{current.rank !== null ? ` · Rank ${current.rank}` : ''}</p>
        <p className="text-muted-foreground">{reasonLabels[current.reason] ?? 'Review the evidence below'}</p>
        {stale && <p className="text-muted-foreground">The latest detail is unavailable. Showing historical evidence.</p>}
      </div>

      {risk || latestRisk ? <section className="space-y-2 rounded-lg border p-3" aria-label="Entry risk review">
        <h3 className="font-semibold">Entry risk review</h3>
        <p className="text-sm">{riskBlocked ? 'Risk blocked this proposal.' : riskApproved
          ? 'Risk checks passed for this proposal.' : 'A fresh risk review is required.'}</p>
        {riskBlocked && latestRisk.reasons.length ? <ul className="list-disc space-y-1 pl-4 text-sm">
          {matched
            ? matched.reasons.map(reason => <li key={reason.code}>{riskExplanation(reason)}</li>)
            : latestRisk.reasons.map(code => <li key={code}>{riskLabel(code)}</li>)}
        </ul> : null}
        {riskApproved && risk?.sizing ? <Values values={[
          ['Base quantity', <DecimalValue value={risk.sizing.quantity} />],
          ['Priced entry (USDT)', risk.sizing.entry_limit ? <DecimalValue value={risk.sizing.entry_limit} /> : 'Market'],
          ['All-in buy cost (USDT)', <DecimalValue value={risk.sizing.buy_cost} />],
          ['Stop (USDT)', <DecimalValue value={risk.sizing.stop} />],
          ['Target (USDT)', <DecimalValue value={risk.sizing.target} />],
          ['Gross target P/L (USDT)', <DecimalValue value={risk.sizing.gross_target} />],
          ['Net target P/L (USDT)', <DecimalValue value={risk.sizing.net_target} />],
          ['Modeled stop loss (USDT)', <DecimalValue value={risk.sizing.stop_loss} />],
          ['Entry fee (USDT)', <DecimalValue value={risk.sizing.entry_fee} />],
          ['Target fee (USDT)', <DecimalValue value={risk.sizing.target_fee} />],
          ['Stop fee (USDT)', <DecimalValue value={risk.sizing.stop_fee} />],
          ['Spread (bps)', <DecimalValue value={risk.sizing.spread_bps} />],
          ['Slippage per side (bps)', <DecimalValue value={risk.sizing.slippage_bps} />],
          ['Net reward-to-risk', <DecimalValue value={risk.sizing.reward_risk} />],
        ]} /> : null}
      </section> : null}

      {decision.plan && (
        <section className="space-y-2" aria-label="Indicative trade plan">
          <h3 className="font-semibold">{historical ? 'Historical trade plan' : 'Indicative trade plan'}</h3>
          {planAt && <p className="text-xs text-muted-foreground">Estimated at <Time value={planAt} /></p>}
          <Values values={Object.entries(planLabels).map(([key, label]) =>
            [label, <DecimalValue value={decision.plan?.[key] ?? '—'} />])} />
          <Values values={[
            ['Notional cap (USDT)', scenario.notional_cap], ['Planned loss cap (USDT)', scenario.loss_cap],
            ['Slippage per side (bps)', scenario.slippage_bps], ['Fee per side (bps)', scenario.fee_bps],
          ]} />
          <p className="text-muted-foreground">The estimated stop loss assumes a fill at the modeled stop price plus costs. Actual losses can be greater.</p>
          <p className="text-muted-foreground">The net target scenario assumes the target fills. Win probability is uncalibrated.</p>
        </section>
      )}

      {Object.keys(decision.factors).length > 0 && (
        <section className="space-y-2" aria-label="Ranking evidence">
          <h3 className="font-semibold">{historical ? 'Historical ranking evidence' : 'Ranking evidence'}</h3>
          {current.score !== null && <p>Weighted score {displayPercent(current.score)}</p>}
          <Values values={Object.entries(decision.factors).map(([key, value]) =>
            [factorLabels[key] ?? key, displayPercent(value)])} />
        </section>
      )}

      <section className="space-y-2" aria-label="Evidence timing">
        <h3 className="font-semibold">Evidence timing</h3>
        <Values values={[
          ['Evaluated', <Time value={current.evaluated_at} />],
          ['Evidence expires', <Time value={current.valid_until} />],
          ['Latest ticker', quote.ticker_at ? <Time value={quote.ticker_at} /> : 'Unavailable'],
          ['Latest book update', quote.book_at ? <Time value={quote.book_at} /> : 'Unavailable'],
          ...['4h', '1h', '15m'].map(interval =>
            [`${interval} candle closed`, timeframes[interval] ? <Time value={timeframes[interval]} /> : 'Waiting for history'] as [string, React.ReactNode]),
        ]} />
        <RegimeSummary regime={regime} stale={stale || Boolean(regime.expires_at && serverNow >= Date.parse(regime.expires_at))} />
        {Object.keys(regime.measured_returns).length > 0 && (
          <details className="space-y-2">
            <summary className="cursor-pointer font-medium">Measured pair returns</summary>
            <Values values={Object.entries(regime.measured_returns).map(([symbol, value]) => [symbol, displayPercent(value)])} />
          </details>
        )}
      </section>

      <section className="space-y-2" aria-label="Decision checks">
        <h3 className="font-semibold">Decision checks</h3>
        {decision.checks.map(check => (
          <details key={check.code} className="space-y-2 rounded-md border px-3 py-2">
            <summary className="cursor-pointer font-medium">
              {check.label} · {check.result === 'passed' ? 'Passed' : check.result === 'pending' ? 'Pending' : 'Failed'}
            </summary>
            <Values values={Object.entries(check.values).map(([label, value]) =>
              [label, value === null ? 'Unavailable' : typeof value === 'string' ? <DecimalValue value={value} /> : String(value)])} />
          </details>
        ))}
      </section>
    </div>
  )
}
