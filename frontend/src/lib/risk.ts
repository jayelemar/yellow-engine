import type { TradingEnvironment } from '@/hooks/use-trading-mode'

export interface RiskReason {
  code: string
  value: string | null
  limit: string | null
  fields: string[]
}

export interface FxQuote {
  php_per_usdt: string
  source: string
  observed_at: string
}

export interface RiskPolicy {
  starting_php: string
  opening_usdt: string | null
  allocation_usdt: string | null
  reinvestment: string
  risk_per_trade: string
  reserve: string
  fee_bps: string
  slippage_bps: string
  paper_extensions?: boolean
  daily_cap: string | null
  weekly_cap: string | null
  max_drawdown: string | null
  fx: FxQuote | null
}

export interface RiskStatus {
  environment: TradingEnvironment
  mode_revision: string
  policy_revision: number
  server_time: string
  policy: RiskPolicy
  funding_fx: FxQuote | null
  fx_current: boolean
  conversion_preview: string | null
  spendable_php: string | null
  realized_net_usdt: string | null
  market: {
    state: 'normal' | 'caution' | 'high_risk' | 'unavailable'
    expires_at: string
    triggered: string[]
    missing: string[]
    metrics: Record<string, { value: string | null; measured: number; required: number }>
  }
  account: {
    source: string
    free_usdt: string
    net_deposits: string
    realized_gains: string
    realized_losses: string
    reinvested_profit: string
    withdrawable_profit: string
    equity: string
  } | null
  capital: { eligible: string; reserve: string; spendable: string; risk_budget: string } | null
  protection: { drawdown: boolean }
  can_acknowledge: boolean
  exposure_assessment_required: boolean
  reasons: RiskReason[]
}

export interface RiskDecision {
  approved: boolean
  expires_at: string
  proposal_id: string
  proposal_revision: string
  policy_revision: number
  environment: TradingEnvironment
  reasons: RiskReason[]
  sizing: {
    quantity: string
    entry_limit: string | null
    stop: string
    target: string
    buy_cost: string
    entry_fee: string
    target_fee: string
    stop_fee: string
    spread_bps: string
    slippage_bps: string
    gross_target: string
    net_target: string
    stop_loss: string
    reward_risk: string
  } | null
}

export const marketStateLabels = {
  normal: 'Normal', caution: 'Caution', high_risk: 'High Risk', unavailable: 'Unavailable',
}

export const riskLabels: Record<string, string> = {
  risk_settings_incomplete: 'Risk settings incomplete',
  daily_cap: 'Daily loss cap',
  weekly_cap: 'Weekly loss cap',
  max_drawdown: 'Maximum drawdown',
  capital_unconfigured: 'Trading capital is unconfigured',
  market_evidence_unavailable: 'Market evidence is incomplete or stale',
  market_caution: 'Caution pauses new entries',
  market_high_risk: 'High Risk pauses new entries',
  account_evidence_unavailable: 'Reconciled account evidence is unavailable',
  entry_slot_unavailable: 'An open position or unresolved entry occupies the entry slot',
  daily_loss_limit: 'Daily loss cap reached',
  weekly_loss_limit: 'Weekly loss cap reached',
  capital_protection: 'Capital protection pauses new entries',
  insufficient_capital: 'The balance and reserve leave insufficient USDT',
  proposal_not_current: 'The proposal is no longer current',
  quote_unavailable: 'A current bid and ask are required',
  exchange_rules_unavailable: 'Current Binance symbol filters are unavailable',
  risk_publication_pending: 'Waiting for the worker to publish the risk decision',
  invalid_trade_geometry: 'Current quotes and stop and target prices do not support sizing',
  entry_price_drift: 'The ask moved outside the proposal’s entry range',
  exchange_intent_unavailable: 'Binance does not currently support this entry type for the symbol',
  exchange_price_filter: 'The price is outside Binance’s permitted increments or bounds',
  exchange_percent_price: 'The price is outside Binance’s reference price band',
  exchange_reference_unavailable: 'A current Binance filter reference price is unavailable',
  exchange_order_limit: 'Binance order limits cannot be satisfied',
  exchange_position_evidence_unavailable: 'Binance position-limit evidence is unavailable',
  exchange_market_lot_unavailable: 'Market-order quantity filters are unavailable',
  exchange_lot_size: 'The affordable quantity is below the permitted lot size',
  exchange_min_notional: 'The affordable quantity is below Binance’s minimum notional',
  net_reward_too_low: 'Net reward-to-risk is too low after estimated costs',
  size_exceeds_budget: 'The exchange-adjusted size exceeds the risk or balance budget',
  btc_decline: 'BTC four-hour return',
  market_decline: 'Declining pairs',
  volatility: 'Volatile pairs',
  selling_pressure: 'Selling pressure',
  correlation: 'Correlation to BTC',
  liquidity: 'Pairs below minimum depth',
  spreads: 'Pairs with wide spreads',
}

export function riskLabel(code: string) {
  return riskLabels[code] ?? code.replaceAll('_', ' ')
}

export function riskExplanation(reason: RiskReason) {
  const fields = reason.fields.map(riskLabel)
  const measurements = [
    reason.value != null ? `Measured ${reason.value}` : null,
    reason.limit != null ? `Limit ${reason.limit}` : null,
  ].filter(value => value !== null)
  return [riskLabel(reason.code), ...fields, ...measurements].join(' · ')
}

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function timestamp(value: unknown): value is string {
  return typeof value === 'string' && Number.isFinite(Date.parse(value))
}

function reasons(value: unknown): value is RiskReason[] {
  return Array.isArray(value) && value.every(item =>
    record(item) && typeof item.code === 'string' && Array.isArray(item.fields)
    && item.fields.every(field => typeof field === 'string'))
}

export function isRiskStatus(value: unknown): value is RiskStatus {
  return record(value) && ['paper', 'live'].includes(String(value.environment))
    && timestamp(value.mode_revision) && timestamp(value.server_time)
    && Number.isSafeInteger(value.policy_revision) && record(value.policy)
    && record(value.market) && typeof value.market.state === 'string'
    && Object.hasOwn(marketStateLabels, value.market.state)
    && timestamp(value.market.expires_at) && record(value.market.metrics)
    && record(value.protection) && reasons(value.reasons)
}

export function isRiskDecision(value: unknown): value is RiskDecision {
  return record(value) && typeof value.approved === 'boolean' && timestamp(value.expires_at)
    && typeof value.proposal_id === 'string' && ['paper', 'live'].includes(String(value.environment))
    && typeof value.proposal_revision === 'string' && Number.isSafeInteger(value.policy_revision)
    && (value.sizing === null || record(value.sizing)) && reasons(value.reasons)
}
