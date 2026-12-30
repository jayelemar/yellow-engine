import { act, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { afterEach, expect, it, vi } from 'vitest'
import App from '@/App'

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

it('withdraws a stale risk pass or size when either scanner response has newer evidence', async () => {
  const user = userEvent.setup()
  const now = Date.now()
  const revision = new Date(now).toISOString()
  const expiry = new Date(now + 60_000).toISOString()
  const market = {
    state: 'normal', measured: 4, required: 3, lineup_size: 4, declining: 0,
    btc_return: '0.01', declining_fraction: '0', measured_returns: {}, expires_at: expiry,
  }
  let listVersion = 1
  let detailVersion = 1
  const listPolicy = 1
  let detailPolicy = 1
  let listApproved = true
  let detailApproved = true
  let visibility: DocumentVisibilityState = 'visible'
  vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => visibility)
  vi.stubGlobal('fetch', vi.fn(async input => {
    const url = String(input)
    if (url === '/api/auth/session') return Response.json({ expires_in_ms: 60_000 })
    if (url === '/api/trading-mode') return Response.json({ environment: 'paper', operation_mode: 'manual', revision })
    if (url === '/api/market-data/opportunities' || url === '/api/market-data/opportunities/1') {
      const isList = !url.endsWith('/1')
      const version = isList ? listVersion : detailVersion
      const policy = isList ? listPolicy : detailPolicy
      const approved = isList ? listApproved : detailApproved
      const instant = new Date(now + version * 10).toISOString()
      const row = {
        id: '1', state: 'ready', reason: 'ready', symbol: 'BTCUSDT', strategy: 'trend_following',
        rank: 1, score: '0.8', evaluated_at: revision, cutoff: revision, valid_until: expiry, has_plan: true,
        risk_approved: approved, risk_policy_revision: policy, risk_proposal_revision: String(version),
        risk_evaluated_at: isList ? new Date(now + 100 + version).toISOString() : instant,
        risk_publication_id: version,
        risk_expires_at: expiry,
        risk_reasons: approved ? [] : [isList ? 'exchange_reference_unavailable' : 'daily_loss_limit'],
      }
      const shared = {
        environment: 'paper', mode_revision: revision, server_time: instant, market_snapshot_at: instant,
        published_at: revision, regime: market, risk_policy_revision: policy, risk_publication_id: version,
      }
      if (isList) return Response.json({ ...shared, opportunities: [row, { ...row, id: '2', symbol: 'ETHUSDT' }] })
      return Response.json({
        ...shared, opportunity: row,
        risk: {
          environment: 'paper', proposal_id: '1', proposal_revision: String(version), policy_revision: policy,
          approved, expires_at: expiry, reasons: approved ? [] :
            [{ code: 'daily_loss_limit', fields: [], value: '21', limit: '20' }],
          sizing: approved ? Object.fromEntries([
            'quantity', 'entry_limit', 'buy_cost', 'stop', 'target', 'gross_target', 'net_target', 'stop_loss',
            'entry_fee', 'target_fee', 'stop_fee', 'spread_bps', 'slippage_bps', 'reward_risk',
          ].map(key => [key, '1.23'])) : null,
        },
        evidence: {
          version: 1, cutoff: revision, plan_evaluated_at: revision, timeframes: {}, quote: {},
          regime: market, scenario: {},
          decision: { checks: [], plan: { reference: '100' }, factors: {} },
        },
      })
    }
    return Response.json({ connection: 'connected', published_at: revision, refresh_due: false, updated_at: revision, pairs: [] })
  }))
  render(<MemoryRouter initialEntries={['/scanner']}><App /></MemoryRouter>)
  const table = await screen.findByRole('table', { name: 'Strategy opportunities' })
  await user.click(await screen.findByRole('button', { name: 'Open BTCUSDT Trend Following analysis' }))
  const detail = screen.getByRole('dialog')
  expect(await within(detail).findByText('Modeled stop loss (USDT)')).toBeVisible()

  async function repoll() {
    await act(async () => {
      visibility = 'hidden'
      document.dispatchEvent(new Event('visibilitychange'))
      visibility = 'visible'
      document.dispatchEvent(new Event('visibilitychange'))
    })
  }

  listApproved = false
  await repoll()
  expect(await within(detail).findByText('A current Binance filter reference price is unavailable')).toBeVisible()
  expect(within(detail).queryByText('Modeled stop loss (USDT)')).toBeNull()

  listApproved = true
  listVersion = 2
  await repoll()
  expect(await within(detail).findByText('A fresh risk review is required.')).toBeVisible()
  expect(within(detail).queryByText('Modeled stop loss (USDT)')).toBeNull()
  expect(within(table).getAllByText('Risk checks passed')).toHaveLength(2)

  detailVersion = 3
  detailApproved = false
  await repoll()
  expect(await within(detail).findByText('Risk blocked this proposal.')).toBeVisible()
  expect(within(detail).getByText('Daily loss cap reached · Measured 21 · Limit 20')).toBeVisible()
  expect(within(table).getByText('Risk blocked')).toBeVisible()
  expect(within(table).queryByText('Risk checks passed')).toBeNull()

  listVersion = 3
  detailPolicy = 2
  await repoll()
  expect(within(table).queryByText('Risk checks passed')).toBeNull()

  detailVersion = 2
  detailPolicy = 1
  detailApproved = true
  await repoll()
  expect(within(table).getByText('Risk blocked')).toBeVisible()
  expect(within(detail).queryByText('Modeled stop loss (USDT)')).toBeNull()
})

it('ranks and filters independently, opens a plan, and labels expired plans historical', async () => {
  const user = userEvent.setup()
  const now = new Date()
  const revision = now.toISOString()
  const sampled = { environment: 'paper', mode_revision: revision, server_time: revision, market_snapshot_at: revision }
  const clear = {
    state: 'normal', measured: 3, required: 3, lineup_size: 3, declining: 0,
    btc_return: '0.005', declining_fraction: '0', measured_returns: {},
    expires_at: new Date(now.getTime() + 30_000).toISOString(),
  }
  const shared = {
    evaluated_at: revision, cutoff: revision,
    valid_until: new Date(now.getTime() + 30_000).toISOString(), has_plan: true,
  }
  const ready = {
    ...shared, id: '1', state: 'ready', reason: 'ready', symbol: 'BTCUSDT',
    strategy: 'trend_following', rank: 1, score: '0.83',
  }
  const historical = {
    ...shared, id: '3', state: 'invalidated', reason: 'window_expired', symbol: 'ZECUSDT',
    strategy: 'breakout', rank: null, score: null,
  }
  const rows = [ready, { ...ready, id: '2', symbol: 'ETHUSDT', strategy: 'breakout', rank: 2 }, historical]
  const fetchMock = vi.fn(async input => {
    const url = String(input)
    if (url === '/api/auth/session') return Response.json({ expires_in_ms: 60_000 })
    if (url === '/api/trading-mode') return Response.json({ environment: 'paper', operation_mode: 'manual', revision })
    if (url === '/api/market-data/opportunities') return Response.json({
      ...sampled, published_at: revision, regime: clear, opportunities: rows,
    })
    if (url.startsWith('/api/market-data/opportunities/')) return Response.json({
      ...sampled, published_at: revision, regime: clear, opportunity: url.endsWith('/1') ? ready : historical,
      evidence: {
        version: 1, cutoff: revision, plan_evaluated_at: revision,
        timeframes: { '15m': revision }, quote: { ticker_at: revision, book_at: revision },
        regime: clear, scenario: { notional_cap: '10', loss_cap: '0.10', fee_bps: '10', slippage_bps: '5' },
        decision: {
          checks: [{ code: 'context', label: '4h context', result: 'passed', values: {} }],
          plan: { gross_target_profit: '0.30', net_target_profit: '0.23' },
          factors: { evidence_quality: '0.66' },
        },
      },
    })
    return Response.json({ connection: 'connected', published_at: revision, refresh_due: false, updated_at: revision, pairs: [] })
  })
  vi.stubGlobal('fetch', fetchMock)
  render(<MemoryRouter initialEntries={['/scanner']}><App /></MemoryRouter>)
  const table = await screen.findByRole('table', { name: 'Strategy opportunities' })
  expect(within(table).getAllByRole('row')[1]).toHaveTextContent('BTCUSDT')
  await user.selectOptions(screen.getByLabelText('Sort'), 'symbol_desc')
  expect(within(table).getAllByRole('row')[1]).toHaveTextContent('ETHUSDT')
  await user.selectOptions(screen.getByLabelText('Strategy'), 'trend_following')
  expect(within(table).queryByText('ETHUSDT')).toBeNull()
  const trigger = within(table).getByRole('button', { name: 'Open BTCUSDT Trend Following analysis' })
  await user.click(trigger)
  const detail = await screen.findByRole('dialog')
  expect(await within(detail).findByRole('heading', { name: 'Indicative trade plan' })).toBeVisible()
  expect(within(detail).getByText('Net target scenario (USDT)')).toBeVisible()
  expect(within(detail).getByText('Gross target P/L (USDT)')).toBeVisible()
  expect(within(detail).getByText('Analysis only · Uncalibrated')).toBeVisible()
  expect(within(detail).getByRole('heading', { name: 'Ranking evidence' })).toBeVisible()
  expect(within(detail).queryByRole('button', { name: /submit|approve|place order/i })).toBeNull()
  await user.keyboard('{Escape}')
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(trigger).toHaveFocus()

  await user.selectOptions(screen.getByLabelText('Strategy'), '')
  await user.selectOptions(screen.getByLabelText('State'), 'invalidated')
  await user.selectOptions(screen.getByLabelText('Pair'), 'ZECUSDT')
  await user.click(within(table).getByRole('button', { name: 'Open ZECUSDT Breakout analysis' }))
  expect(await screen.findByRole('heading', { name: 'Historical trade plan' })).toBeVisible()
  expect(screen.queryByText(/Weighted score/)).toBeNull()
})

it.each(['list', 'detail'] as const)('withdraws Ready when the %s response invalidates first', async first => {
  const user = userEvent.setup()
  const now = Date.now()
  const revision = new Date(now).toISOString()
  const future = new Date(now + 60_000).toISOString()
  const ready = {
    id: '1', state: 'ready', reason: 'ready', symbol: 'BTCUSDT', strategy: 'trend_following',
    rank: 1, score: '0.8', evaluated_at: revision, cutoff: revision, valid_until: future, has_plan: true,
  }
  const invalidated = { ...ready, state: 'invalidated', reason: 'price_drift', rank: null, score: null }
  const regime = {
    state: 'normal', measured: 3, required: 3, lineup_size: 3, declining: 0,
    btc_return: '0.01', declining_fraction: '0', measured_returns: {}, expires_at: future,
  }
  function response(kind: 'list' | 'detail', state: 'ready' | 'invalidated' | 'recovered', late = false) {
    const opportunity = state === 'invalidated' ? invalidated : state === 'recovered' ? { ...ready, rank: 2 } : ready
    const sample = state === 'invalidated' ? 10 : state === 'recovered' ? 30 : 0
    const common = {
      environment: 'paper', mode_revision: revision,
      server_time: new Date(now + (late ? 20 : sample)).toISOString(),
      market_snapshot_at: new Date(now + sample).toISOString(),
    }
    if (kind === 'list') return Response.json({ ...common, published_at: revision, regime, opportunities: [opportunity] })
    return Response.json({
      ...common, published_at: revision, opportunity, regime,
      evidence: {
        version: 1, cutoff: revision, plan_evaluated_at: revision, timeframes: { '15m': revision },
        quote: { ticker_at: revision, book_at: revision }, regime,
        scenario: { notional_cap: '10', loss_cap: '0.10', fee_bps: '10', slippage_bps: '5' },
        decision: {
          checks: [], plan: { reference: state === 'recovered' ? '101' : '100' },
          factors: { evidence_quality: '1' },
        },
      },
    })
  }
  let phase: 'initial' | 'invalid' | 'recover-list' | 'recover-detail' = 'initial'
  let visibility: DocumentVisibilityState = 'visible'
  let releaseLate: (() => void) | undefined
  vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => visibility)
  vi.stubGlobal('fetch', vi.fn(async input => {
    const url = String(input)
    if (url === '/api/auth/session') return Response.json({ expires_in_ms: 60_000 })
    if (url === '/api/trading-mode') return Response.json({ environment: 'paper', operation_mode: 'manual', revision })
    const kind = url === '/api/market-data/opportunities' ? 'list'
      : url === '/api/market-data/opportunities/1' ? 'detail' : null
    if (kind) {
      if (phase === 'initial') return response(kind, 'ready')
      if (phase === 'recover-detail' || (phase === 'recover-list' && kind === 'list')) return response(kind, 'recovered')
      if (phase === 'recover-list') return response(kind, 'ready', true)
      if (kind === first) return response(kind, 'invalidated')
      return new Promise<Response>(resolve => { releaseLate = () => resolve(response(kind, 'ready', true)) })
    }
    return Response.json({ connection: 'connected', published_at: revision, refresh_due: false, updated_at: revision, pairs: [] })
  }))
  render(<MemoryRouter initialEntries={['/scanner']}><App /></MemoryRouter>)
  const table = await screen.findByRole('table', { name: 'Strategy opportunities' })
  await user.click(await screen.findByRole('button', { name: 'Open BTCUSDT Trend Following analysis' }))
  const detail = screen.getByRole('dialog')
  expect(await within(detail).findByRole('heading', { name: 'Indicative trade plan' })).toBeVisible()

  async function repoll(next: typeof phase) {
    await act(async () => {
      phase = next
      visibility = 'hidden'
      document.dispatchEvent(new Event('visibilitychange'))
      visibility = 'visible'
      document.dispatchEvent(new Event('visibilitychange'))
    })
  }
  await repoll('invalid')
  expect(await within(detail).findByRole('heading', { name: 'Historical trade plan' })).toBeVisible()
  expect(within(table).getByText('Invalidated / Expired')).toBeVisible()
  expect(within(detail).queryByText(/Rank 1|Weighted score/)).toBeNull()

  expect(releaseLate).toBeDefined()
  await act(async () => { releaseLate?.() })
  expect(within(detail).getByRole('heading', { name: 'Historical trade plan' })).toBeVisible()
  expect(within(table).getByText('Invalidated / Expired')).toBeVisible()
  if (first === 'list') {
    await repoll('recover-list')
    expect(within(table).getByText('Ready')).toBeVisible()
    expect(within(detail).getByRole('heading', { name: 'Historical trade plan' })).toBeVisible()
    expect(within(detail).queryByText(/Rank 1|Weighted score/)).toBeNull()
    await repoll('recover-detail')
    expect(within(detail).getByRole('heading', { name: 'Indicative trade plan' })).toBeVisible()
    expect(within(detail).getByText(/Rank 2/)).toBeVisible()
    expect(within(detail).getByText('101')).toBeVisible()
    return
  }
  await user.keyboard('{Escape}')
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(within(table).getByText('Invalidated / Expired')).toBeVisible()
  expect(within(table).queryByText('Ready')).toBeNull()
})

it.each(['public book gap', 'detail regime', 'replacement lineup', 'detail after failed list'] as const)(
  'withdraws the appropriate cached ranks after a newer %s',
  async source => {
    const user = userEvent.setup()
    const now = Date.now()
    const time = (offset: number) => new Date(now + offset).toISOString()
    const revision = time(0)
    const normal = {
      state: 'normal', measured: 3, required: 3, lineup_size: 3, declining: 0,
      btc_return: '0.01', declining_fraction: '0', measured_returns: {}, expires_at: time(60_000),
    }
    const unavailable = { ...normal, state: 'unavailable', measured: 2, btc_return: null }
    const highRisk = { ...normal, state: 'high_risk', btc_return: '-0.02' }
    const rows = ['BTCUSDT', 'ETHUSDT'].map((symbol, index) => ({
      symbol, id: String(index + 1), strategy: 'trend_following', state: 'ready', reason: 'ready',
      evaluated_at: revision, cutoff: revision, valid_until: time(60_000), has_plan: true,
      rank: index + 1, score: '0.8',
    }))
    let phase = 0
    let visibility: DocumentVisibilityState = 'visible'
    vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => visibility)
    vi.stubGlobal('fetch', vi.fn(async input => {
      const url = String(input)
      if (url === '/api/auth/session') return Response.json({ expires_in_ms: 60_000 })
      if (url === '/api/trading-mode') return Response.json({ environment: 'paper', operation_mode: 'manual', revision })
      const publicGap = source === 'public book gap' && phase === 1
      const replacement = source === 'replacement lineup' && phase > 0
      const publication = replacement && phase === 3 ? time(10) : revision
      if (url === '/api/market-data') return Response.json({
        connection: 'connected', published_at: replacement ? time(10) : revision,
        refresh_due: false, updated_at: replacement ? revision : time(phase * 10),
        pairs: (replacement ? rows.slice(1) : rows).map((row, index) => ({
          symbol: row.symbol, base_asset: row.symbol.slice(0, -4), favorite: false, rank: row.rank,
          average_quote_volume: '10000', available: !(publicGap && index === 0),
          reason: publicGap && index === 0 ? 'Book gap' : null, observed_at: time(phase * 10),
        })),
      })
      const scope = {
        environment: 'paper', mode_revision: revision, server_time: time(phase * 10),
      }
      if (url === '/api/market-data/opportunities') {
        if (source === 'detail after failed list' && phase === 1) return new Response(null, { status: 503 })
        return Response.json({
          ...scope, market_snapshot_at: phase === 3 ? time(30) : revision,
          published_at: publication, regime: normal, opportunities: publication !== revision ? rows.slice(1) : rows,
        })
      }
      const broaderGap = (source === 'detail regime' || source === 'detail after failed list') && phase === 1
      return Response.json({
        ...scope, published_at: revision,
        market_snapshot_at: broaderGap || phase === 3 ? time(phase * 10) : revision,
        regime: broaderGap ? (source === 'detail after failed list' ? highRisk : unavailable) : normal,
        opportunity: broaderGap ? { ...rows[0], state: 'invalidated', reason: 'market_regime', rank: null, score: null } : rows[0],
        evidence: {
          version: 1, cutoff: revision, plan_evaluated_at: revision, timeframes: {},
          quote: { ticker_at: revision, book_at: revision }, regime: normal,
          scenario: {}, decision: { checks: [], plan: { reference: '100' }, factors: {} },
        },
      })
    }))
    render(<MemoryRouter initialEntries={['/scanner']}><App /></MemoryRouter>)
    const table = await screen.findByRole('table', { name: 'Strategy opportunities' })
    await user.click(within(table).getByRole('button', { name: 'Open BTCUSDT Trend Following analysis' }))
    const detail = screen.getByRole('dialog')
    expect(await within(detail).findByRole('heading', { name: 'Indicative trade plan' })).toBeVisible()

    async function repoll(next: number) {
      await act(async () => {
        phase = next
        visibility = 'hidden'
        document.dispatchEvent(new Event('visibilitychange'))
        visibility = 'visible'
        document.dispatchEvent(new Event('visibilitychange'))
      })
    }
    await repoll(1)
    expect(within(detail).getByRole('heading', { name: 'Historical trade plan' })).toBeVisible()
    const remainingRanks = source === 'public book gap' ? 1 : 0
    expect(within(table).queryAllByText('Ready')).toHaveLength(remainingRanks)
    if (source === 'detail regime') expect(screen.getByText('Market conditions · Unavailable')).toBeInTheDocument()
    if (source === 'detail after failed list') expect(screen.getByText('Market conditions · High Risk')).toBeInTheDocument()
    if (source === 'replacement lineup') expect(within(detail).getByText('Waiting for analysis of the latest lineup')).toBeVisible()
    await repoll(2)
    expect(within(table).queryAllByText('Ready')).toHaveLength(remainingRanks)
    await repoll(3)
    expect(within(table).getAllByText('Ready')).toHaveLength(source === 'replacement lineup' ? 1 : 2)
    expect(within(detail).getByRole('heading', {
      name: source === 'replacement lineup' ? 'Historical trade plan' : 'Indicative trade plan',
    })).toBeVisible()
  },
)

it('expires a cached Developing evaluation while both scanner responses are delayed', async () => {
  const user = userEvent.setup()
  const cutoff = new Date('2026-12-30T08:00:00Z')
  const boundary = cutoff.getTime() + 15 * 60_000
  let now = boundary - 1_000
  const previous = new Date(now).toISOString()
  const developing = {
    id: '1', symbol: 'BTCUSDT', strategy: 'breakout', state: 'developing', reason: 'trigger_pending',
    cutoff: cutoff.toISOString(), evaluated_at: previous, valid_until: new Date(boundary).toISOString(),
    has_plan: false, rank: null, score: null,
  }
  const scope = { environment: 'paper', mode_revision: previous, server_time: previous, market_snapshot_at: previous }
  const regime = { state: 'normal', measured: 3, required: 3, lineup_size: 3, declining: 0, measured_returns: {}, expires_at: previous }
  let visibility: DocumentVisibilityState = 'visible'
  vi.spyOn(Date, 'now').mockImplementation(() => now)
  vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => visibility)
  vi.stubGlobal('fetch', vi.fn(async input => {
    const url = String(input)
    if (url === '/api/auth/session') return Response.json({ expires_in_ms: 60_000 })
    if (url === '/api/trading-mode') return Response.json({ environment: 'paper', operation_mode: 'manual', revision: previous })
    if (url === '/api/market-data') return Response.json({
      connection: 'connected', published_at: previous, refresh_due: false, updated_at: previous, pairs: [],
    })
    if (now >= boundary) return new Promise<Response>(() => {})
    if (url === '/api/market-data/opportunities') return Response.json({
      ...scope, published_at: previous, regime, opportunities: [developing],
    })
    return Response.json({
      ...scope, published_at: previous, opportunity: developing, regime,
      evidence: { version: 1, cutoff: developing.cutoff, timeframes: {}, quote: {}, regime,
        scenario: {}, decision: { checks: [], plan: null, factors: {} } },
    })
  }))
  render(<MemoryRouter initialEntries={['/scanner']}><App /></MemoryRouter>)
  const table = await screen.findByRole('table', { name: 'Strategy opportunities' })
  await user.click(within(table).getByRole('button', { name: 'Open BTCUSDT Breakout analysis' }))
  const detail = screen.getByRole('dialog')
  expect(await within(detail).findByText('Waiting for a 15m trigger')).toBeVisible()
  await act(async () => {
    now = boundary
    visibility = 'hidden'
    document.dispatchEvent(new Event('visibilitychange'))
    visibility = 'visible'
    document.dispatchEvent(new Event('visibilitychange'))
  })
  expect(within(table).getByText('The next 15m candle closed')).toBeVisible()
  expect(within(detail).getByText('The next 15m candle closed')).toBeVisible()
})
