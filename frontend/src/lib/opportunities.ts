import type { TradingEnvironment, TradingMode } from '@/hooks/use-trading-mode'
import { isRiskDecision, type RiskDecision } from '@/lib/risk'

export const OPPORTUNITIES_PATH = '/api/market-data/opportunities'
export const strategyLabels = {
  trend_following: 'Trend Following',
  breakout: 'Breakout',
  mean_reversion: 'Mean Reversion',
}
export const stateLabels = {
  ready: 'Ready',
  developing: 'Developing',
  invalidated: 'Invalidated / Expired',
}
export const reasonLabels: Record<string, string> = {
  ready: 'Trigger and market checks passed',
  history_unavailable: 'Waiting for contiguous closed candles',
  context: '4h context does not qualify',
  setup: 'No qualifying 1h setup',
  trigger_pending: 'Waiting for a 15m trigger',
  market_unavailable: 'Current market data is unavailable',
  book_limits: 'Spread or depth is outside the market limits',
  volatility_limits: '15m volatility is outside the allowed range',
  market_regime: 'Broad market conditions do not qualify',
  price_drift: 'Current price moved outside the trigger range',
  price_bounds: 'Current price is outside the stop and target',
  invalid_fill_geometry: 'Estimated fills do not support the plan',
  size_invalid: 'The scenario caps leave no valid estimated quantity',
  net_reward_risk: 'Net reward-to-risk is below 1.5:1',
  snapshot_stale: 'Waiting for fresh market evidence',
  window_expired: 'The next 15m candle closed',
  lineup_removed: 'The pair left the published lineup',
  lineup_changed: 'Waiting for analysis of the latest lineup',
}
export const regimeLabels = {
  normal: 'Normal', caution: 'Caution', high_risk: 'High Risk', unavailable: 'Unavailable',
}

export type Strategy = keyof typeof strategyLabels
export type OpportunityState = keyof typeof stateLabels
export interface Opportunity {
  id: string
  symbol: string
  strategy: Strategy
  state: OpportunityState
  reason: string
  evaluated_at: string
  cutoff: string
  valid_until: string
  has_plan: boolean
  rank: number | null
  score: string | null
  risk_approved?: boolean | null
  risk_reasons?: string[]
  risk_expires_at?: string | null
  risk_evaluated_at?: string | null
  risk_policy_revision?: number | null
  risk_proposal_revision?: string | null
  risk_publication_id?: number | null
}
interface ScopedSnapshot {
  environment: TradingEnvironment
  mode_revision: string
  server_time: string
  market_snapshot_at: string | null
  risk_policy_revision?: number | null
  risk_publication_id?: number | null
}
export interface MarketRegime {
  state: keyof typeof regimeLabels
  measured: number
  required: number
  lineup_size: number
  declining: number
  btc_return: string | null
  declining_fraction: string | null
  expires_at: string | null
  measured_returns: Record<string, string>
}
export interface OpportunitySnapshot extends ScopedSnapshot {
  published_at: string | null
  regime: MarketRegime | null
  opportunities: Opportunity[]
}
export interface Check {
  code: string
  label: string
  result: 'passed' | 'pending' | 'failed'
  values: Record<string, string | number | boolean | null>
}
export interface OpportunityDetail extends ScopedSnapshot {
  published_at: string
  regime: MarketRegime | null
  opportunity: Opportunity
  risk?: RiskDecision | null
  evidence: {
    version: number
    cutoff: string
    plan_evaluated_at: string | null
    timeframes: Record<string, string>
    quote: { price: string | null; ticker_at: string | null; book_at: string | null; reason: string | null }
    regime: MarketRegime
    scenario: { notional_cap: string; loss_cap: string; fee_bps: string; slippage_bps: string }
    decision: { checks: Check[]; factors: Record<string, string>; plan: Record<string, string> | null }
  }
}

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function timestamp(value: unknown): value is string {
  return typeof value === 'string' && Number.isFinite(Date.parse(value))
}

function isScoped(value: unknown): value is ScopedSnapshot & Record<string, unknown> {
  return record(value) && (value.environment === 'paper' || value.environment === 'live') &&
    timestamp(value.mode_revision) && timestamp(value.server_time) &&
    (value.risk_policy_revision == null || Number.isSafeInteger(value.risk_policy_revision)) &&
    (value.risk_publication_id == null || Number.isSafeInteger(value.risk_publication_id)) &&
    (value.market_snapshot_at === null || timestamp(value.market_snapshot_at))
}

function isOpportunity(value: unknown): value is Opportunity {
  return record(value) && typeof value.id === 'string' && /^[1-9][0-9]{0,18}$/.test(value.id) &&
    typeof value.symbol === 'string' && typeof value.strategy === 'string' && Object.hasOwn(strategyLabels, value.strategy) &&
    typeof value.state === 'string' && Object.hasOwn(stateLabels, value.state) &&
    typeof value.reason === 'string' && timestamp(value.evaluated_at) && timestamp(value.cutoff) &&
    timestamp(value.valid_until) && typeof value.has_plan === 'boolean' &&
    (value.rank === null || (Number.isInteger(value.rank) && Number(value.rank) > 0)) &&
    (value.score === null || typeof value.score === 'string') &&
    (value.risk_approved == null || (typeof value.risk_approved === 'boolean' &&
      timestamp(value.risk_expires_at) && timestamp(value.risk_evaluated_at) &&
      Number.isSafeInteger(value.risk_policy_revision) && typeof value.risk_proposal_revision === 'string' &&
      (Number.isSafeInteger(value.risk_publication_id) || (!value.risk_approved && value.risk_publication_id == null)) &&
      Array.isArray(value.risk_reasons) && value.risk_reasons.every(reason => typeof reason === 'string')))
}

function isRegime(value: unknown): value is MarketRegime {
  return record(value) && typeof value.state === 'string' && Object.hasOwn(regimeLabels, value.state) &&
    [value.measured, value.required, value.lineup_size, value.declining].every(Number.isInteger) &&
    (value.expires_at === null || timestamp(value.expires_at)) && record(value.measured_returns)
}

export function isOpportunitySnapshot(value: unknown): value is OpportunitySnapshot {
  return isScoped(value) && Array.isArray(value.opportunities) && value.opportunities.every(isOpportunity) &&
    (value.published_at === null || timestamp(value.published_at)) && (value.regime === null || isRegime(value.regime))
}

export function isOpportunityDetail(value: unknown): value is OpportunityDetail {
  if (!isScoped(value) || !timestamp(value.published_at) || !isOpportunity(value.opportunity) || !record(value.evidence)) return false
  if (value.regime !== null && !isRegime(value.regime)) return false
  if (value.risk != null && !isRiskDecision(value.risk)) return false
  const evidence = value.evidence
  return evidence.version === 1 && timestamp(evidence.cutoff) && record(evidence.timeframes) &&
    record(evidence.quote) && isRegime(evidence.regime) && record(evidence.scenario) && record(evidence.decision) &&
    Array.isArray(evidence.decision.checks) && evidence.decision.checks.every(check =>
      record(check) && typeof check.code === 'string' && typeof check.label === 'string' &&
      ['passed', 'pending', 'failed'].includes(String(check.result)) && record(check.values)) &&
    record(evidence.decision.factors) && (evidence.decision.plan === null || record(evidence.decision.plan))
}

export function matchesMode(data: Pick<ScopedSnapshot, 'environment' | 'mode_revision'>, mode: TradingMode) {
  return data.environment === mode.environment && data.mode_revision === mode.revision
}

export function marketSnapshotTime(data: Pick<ScopedSnapshot, 'market_snapshot_at'> | null) {
  return data?.market_snapshot_at ? Date.parse(data.market_snapshot_at) : Number.NEGATIVE_INFINITY
}

export function currentOpportunity(row: Opportunity, stale: boolean, serverNow: number): Opportunity {
  const expired = row.state !== 'invalidated' && serverNow >= Date.parse(row.cutoff) + 15 * 60_000
  if (row.state !== 'invalidated' && (expired || stale || Date.parse(row.valid_until) <= serverNow)) {
    return { ...row, state: 'invalidated', reason: expired ? 'window_expired' : 'snapshot_stale', rank: null, score: null, risk_approved: null }
  }
  return row
}
