import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, useLocation } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { MarketPair } from '@/hooks/use-market-data'
import App from '../App'

function CurrentPath() {
  return <span data-testid="current-path">{useLocation().pathname}</span>
}

function renderApp(initialEntry = '/') {
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <App />
      <CurrentPath />
    </MemoryRouter>,
  )
}

function session() {
  return Response.json({ expires_in_ms: 60_000 })
}

function tradingMode(environment: 'paper' | 'live' = 'paper', operation_mode: 'manual' | 'automated' = 'manual', revision = 'r1') {
  return Response.json({ environment, operation_mode, revision })
}

const fetchMock = vi.fn<typeof fetch>()

beforeEach(() => {
  fetchMock.mockReset().mockImplementation(async (input) => String(input) === '/api/trading-mode' ? tradingMode() : session())
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => vi.unstubAllGlobals())

describe('Application routing', () => {
  it.each([
    ['/', 'Dashboard'],
    ['/dashboard', 'Dashboard'],
    ['/scanner', 'Market Scanner'],
    ['/journal', 'Trading Journal'],
    ['/reports', 'Reports'],
    ['/settings', 'Settings'],
    ['/unknown-route', 'Dashboard'],
  ])('renders the signed-in page for %s', async (path, title) => {
    renderApp(path)
    expect(await screen.findByRole('heading', { name: title, level: 1 })).toBeVisible()
  })

  it('navigates with the sidebar and marks the current item active', async () => {
    const user = userEvent.setup()
    renderApp('/dashboard')
    await user.click(await screen.findByRole('link', { name: 'Market Scanner' }))
    expect(await screen.findByRole('heading', { name: 'Market Scanner' })).toBeVisible()
    expect(screen.getByRole('link', { name: 'Market Scanner' })).toHaveAttribute('data-active')
  })

  it('shows the Testnet target and submits a buy only after the owner approves the reviewed terms', async () => {
    let statusAvailable = true
    const candidate = { signal_id: '17', symbol: 'ETHUSDT', strategy: 'breakout' }
    const sizing = {
      entry_limit: '101', quantity: '0.25', buy_cost: '25.27525', entry_fee: '0.02525',
      stop: '98', target: '107', target_fee: '0.02675', stop_fee: '0.0245',
      gross_target: '1.5', net_target: '1.448', stop_loss: '0.79975',
      reward_risk: '1.81', spread_bps: '2', slippage_bps: '5',
    }
    fetchMock.mockImplementation(async (input) => {
      switch (String(input)) {
        case '/api/trading-mode':
          return Response.json({ environment: 'live', operation_mode: 'manual', revision: 'r1', exchange_target: 'testnet' })
        case '/api/live':
          return statusAvailable
            ? Response.json({ target: 'testnet', reason: null, available_usdt: '1000', candidates: [candidate], trades: [] })
            : new Response(null, { status: 503 })
        case '/api/live/review':
          return Response.json({
            ...candidate, sizing, revision: 'proposal', mode_revision: 'r1', target: 'testnet',
            expires_at: new Date(Date.now() + 30_000).toISOString(),
          })
        case '/api/live/decision':
          return Response.json({ trade_id: 'fixture-trade' })
        default:
          return session()
      }
    })
    const user = userEvent.setup()
    renderApp('/dashboard')
    expect(await screen.findByText('TESTNET · VIRTUAL FUNDS')).toBeVisible()
    await user.click(await screen.findByRole('button', { name: 'Review ETHUSDT' }))
    expect(await screen.findByText('25.27525 USDT')).toBeVisible()
    statusAvailable = false
    await act(async () => document.dispatchEvent(new Event('visibilitychange')))
    expect(await screen.findByText('Live exchange status is unavailable.')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Approve Testnet buy' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Reject buy' })).toBeDisabled()
    expect(fetchMock.mock.calls.some(([path]) => path === '/api/live/decision')).toBe(false)
    statusAvailable = true
    await act(async () => document.dispatchEvent(new Event('visibilitychange')))
    await user.click(screen.getByRole('button', { name: 'Approve Testnet buy' }))
    const decision = fetchMock.mock.calls.find(([path]) => path === '/api/live/decision')
    expect(decision?.[1]?.body).toBe(JSON.stringify({ signal_id: '17', revision: 'proposal', approve: true }))
    expect(await screen.findByText(/Decision recorded/)).toBeVisible()
  })

  it('distinguishes an unavailable first Live status read from loading', async () => {
    let complete: (response: Response) => void = () => undefined
    fetchMock.mockImplementation(async input => {
      if (input === '/api/trading-mode') return Response.json({
        environment: 'live', operation_mode: 'manual', revision: 'r1', exchange_target: 'testnet',
      })
      if (input === '/api/live') return new Promise(resolve => { complete = resolve })
      return session()
    })
    renderApp('/dashboard')
    expect(await screen.findByText('Waiting for Binance account status.')).toBeVisible()
    await act(async () => complete(new Response(null, { status: 503 })))
    expect(await screen.findByText('Live exchange status is unavailable.')).toBeVisible()
    expect(screen.queryByText('Waiting for Binance account status.')).toBeNull()
    expect(screen.queryByText('The displayed exchange status has expired.')).toBeNull()
  })

  it.each([
    ['paper', 'funding'], ['live', 'open'], ['live', 'residual'], ['paper', 'residual'],
  ] as const)('submits an explicit Binance reconciliation in %s for %s', async (environment, status) => {
    const funding = status === 'funding'
    const path = funding ? '/api/live/funding' : '/api/live/recovery'
    const trade = {
      id: 'trade-7', symbol: 'BTCUSDT', status, protection: 'none',
      alert: 'live_protection_unavailable', quantity: '1', average_entry: '100',
      stop: '95', target: '110', residual_value: null, proceeds: '0', realized: '0',
      extended: false, fills: [],
    }
    fetchMock.mockImplementation(async input => {
      switch (String(input)) {
        case '/api/trading-mode':
          return Response.json({ environment, operation_mode: 'manual', revision: 'r2', exchange_target: 'testnet' })
        case '/api/live':
          return Response.json({
            target: 'testnet', candidates: [],
            reason: funding ? 'live_manual_required' : 'live_balances_unreconciled',
            available_usdt: funding ? null : '1000',
            funding_increase_usdt: funding ? '25.12500000' : null,
            trades: status === 'open' ? [trade] : [],
            residuals: status === 'residual' ? [trade] : [],
          })
        case path:
          return new Response(null, { status: 204 })
        default:
          return session()
      }
    })
    const user = userEvent.setup()
    renderApp('/dashboard')
    const button = await screen.findByRole('button', {
      name: funding ? 'Confirm 25.125 USDT funding' : 'Reconcile Binance sale',
    })
    expect(fetchMock.mock.calls.some(([input]) => input === path)).toBe(false)
    if (!funding) {
      expect(button).toBeDisabled()
      await user.type(screen.getByLabelText('Binance order ID'), '9123456789123456789')
    }
    await user.click(button)
    expect(await screen.findByText(funding ? /USDT funding recorded/ : /Binance sale was reconciled/)).toBeVisible()
    expect(fetchMock.mock.calls.find(([input]) => input === path)?.[1]).toMatchObject({
      method: 'POST', credentials: 'same-origin',
      body: JSON.stringify({
        target: 'testnet', mode_revision: 'r2',
        ...(funding ? { amount_usdt: '25.12500000', confirmed: true } : { trade_id: 'trade-7', order_id: '9123456789123456789' }),
      }),
    })
  })

  it('pages retained residuals in the journal', async () => {
    const residual = {
      id: 'first', symbol: 'BTCUSDT', status: 'residual', protection: 'none',
      alert: null, quantity: '0.001', average_entry: '100', stop: null, target: null,
      residual_value: '0.10', proceeds: '10', realized: '1', extended: false, fills: [],
    }
    fetchMock.mockImplementation(async input => {
      if (input === '/api/trading-mode') return Response.json({
        environment: 'live', operation_mode: 'manual', revision: 'r1', exchange_target: 'testnet',
      })
      if (input === '/api/live' || input === '/api/live?residual_before=first') {
        const firstPage = input === '/api/live'
        return Response.json({
          target: 'testnet', reason: null, candidates: [], trades: [],
          residuals: [firstPage ? residual : { ...residual, id: 'second', symbol: 'ETHUSDT' }],
          next_residual_before: firstPage ? 'first' : null,
        })
      }
      return session()
    })
    const user = userEvent.setup()
    renderApp('/journal')
    expect(await screen.findByRole('heading', { name: 'BTCUSDT · residual' })).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Older residuals' }))
    expect(await screen.findByRole('heading', { name: 'ETHUSDT · residual' })).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Newer residuals' }))
    expect(await screen.findByRole('heading', { name: 'BTCUSDT · residual' })).toBeVisible()
  })

  it('updates the Paper portfolio total and target distance with the current mark', async () => {
    const at = new Date().toISOString()
    let moved = false
    let currentFx = true
    let currentMark = true
    fetchMock.mockImplementation(async (input) => {
      if (String(input) === '/api/trading-mode') return tradingMode()
      if (String(input) === '/api/paper') return Response.json({
        environment: 'paper', mode_revision: 'r1', server_time: at, approvals: [], journal: [],
        wallet: {
          free: '394.9889666733', reserved: '0', fees: '0.6044', net_realized: '0', reconciled: true,
          holdings_value_usdt: currentMark ? (moved ? '609.957123' : '603.982423') : null,
          estimated_total_usdt: currentMark ? (moved ? '1004.9460896733' : '998.9713896733') : null,
          estimated_total_php: currentFx && currentMark ? (moved ? '58286.87' : '57940.34') : null,
          estimated_net_pnl_usdt: currentMark ? (moved ? '4.03' : '-1.93') : null,
          estimated_net_pnl_php: currentFx && currentMark ? (moved ? '233.74' : '-111.94') : null,
        },
        positions: [{
          id: '1',
          mark_value_usdt: currentMark ? (moved ? '609.957123' : '603.982423') : null,
          net_unrealized: currentMark ? '-1.93' : null,
          position: { symbol: 'ETHUSDT', quantity: '5.9747', average_entry: '101.161', stop: '99.748',
            target: '104.481', mark: moved ? '102.09' : '101.09', mark_at: at, dust: null, health: null, extended: false },
        }],
      })
      return session()
    })
    const user = userEvent.setup()
    renderApp('/dashboard')
    const value = await screen.findByRole('region', { name: 'Estimated total value' })
    expect(within(value).getByText('₱57,940.34')).toBeVisible()
    expect(within(value).getByText('Estimated net P/L').nextElementSibling).toHaveTextContent('-₱111.94')
    expect(within(value).getByText('ETHUSDT · To take-profit')).toBeVisible()
    expect(within(value).getByText('3.35% rise needed')).toBeVisible()
    expect(screen.getByText('Current position value').nextElementSibling).toHaveTextContent('603.98 USDT')
    await user.click(within(value).getByRole('button', { name: 'USD' }))
    expect(within(value).getByText('$998.97')).toBeVisible()
    expect(within(value).getByText('Estimated net P/L').nextElementSibling).toHaveTextContent('-$1.93')
    expect(within(value).queryByRole('img', { name: /Estimated value (rose|fell)/ })).toBeNull()

    moved = true
    await act(async () => document.dispatchEvent(new Event('visibilitychange')))
    expect(await within(value).findByText('$1,004.95')).toBeVisible()
    expect(within(value).getByText('Estimated net P/L').nextElementSibling).toHaveTextContent('+$4.03')
    expect(within(value).getByRole('img', { name: 'Estimated value rose' })).toBeVisible()
    expect(within(value).getByText('2.34% rise needed')).toBeVisible()
    await user.click(within(value).getByRole('button', { name: 'PHP' }))
    expect(within(value).getByText('₱58,286.87')).toBeVisible()
    expect(within(value).getByText('Estimated net P/L').nextElementSibling).toHaveTextContent('+₱233.74')

    currentFx = false
    await act(async () => document.dispatchEvent(new Event('visibilitychange')))
    expect(await within(value).findByText('A current PHP/USDT quote is needed for the peso estimate.')).toBeVisible()
    await user.click(within(value).getByRole('button', { name: 'USD' }))
    expect(within(value).getByText('$1,004.95')).toBeVisible()

    moved = false
    await act(async () => document.dispatchEvent(new Event('visibilitychange')))
    expect(await within(value).findByText('$998.97')).toBeVisible()
    expect(within(value).getByRole('img', { name: 'Estimated value fell' })).toBeVisible()

    currentMark = false
    await act(async () => document.dispatchEvent(new Event('visibilitychange')))
    expect(await within(value).findByText('Waiting for a current mark')).toBeVisible()
    expect(within(value).getByText('Estimated net P/L').nextElementSibling).toHaveTextContent('Unavailable')
    expect(within(value).queryByRole('img', { name: /Estimated value (rose|fell)/ })).toBeNull()
  })

  it('keeps a Paper approval available when an execution is rolled back', async () => {
    const serverTime = Date.now()
    let posts = 0
    fetchMock.mockImplementation(async (input, options) => {
      const path = String(input)
      if (path === '/api/trading-mode') return tradingMode()
      if (path === '/api/paper') return Response.json({
        environment: 'paper', mode_revision: 'r1', server_time: new Date(serverTime).toISOString(),
        wallet: null, positions: [], journal: [],
        approvals: [{
          signal_id: '1', symbol: 'BTCUSDT', strategy: 'breakout', revision: 1,
          expires_at: new Date(serverTime + 60_000).toISOString(),
          terms: { quantity: '2', max_spend: '40', limit: '20', stop: '18', target: '25', fee_bps: '10', slippage_bps: '5', reasons: [] },
        }],
      })
      if (path === '/api/paper/approval' && options?.method === 'POST') {
        expect(JSON.parse(String(options.body)).expected_revision).toBe(1)
        return ++posts === 1 ? new Response(null, { status: 503 }) : Response.json({ status: 'processed' })
      }
      return session()
    })
    const user = userEvent.setup()
    renderApp('/scanner')
    const approve = await screen.findByRole('button', { name: 'Approve simulated buy for BTCUSDT' })
    expect(screen.getByText('10 bps')).toBeVisible()
    expect(screen.getByText('5 bps')).toBeVisible()
    await user.click(approve)
    expect(await screen.findByText(/The response could not be confirmed/)).toBeVisible()
    expect(approve).toBeEnabled()
    await user.click(approve)
    expect(await screen.findByText(/Approval processed/)).toBeVisible()
    expect(posts).toBe(2)
  })

  it('shows server mode in the shared shell on routes and keeps the Live warning persistent', async () => {
    fetchMock.mockImplementation(async (input) => String(input) === '/api/trading-mode' ? tradingMode('live', 'manual') : session())
    const user = userEvent.setup()
    renderApp('/dashboard')
    await waitFor(() => expect(screen.getByTestId('trading-mode-status')).toHaveTextContent('Live · Manual'))
    expect(screen.getByText('LIVE')).toBeVisible()
    await user.click(screen.getByRole('link', { name: 'Settings' }))
    expect(screen.getByText('LIVE')).toBeVisible()
  })

  it('requires explicit confirmation to switch to Live and applies only the server result', async () => {
    let current: { environment: 'paper' | 'live'; operation_mode: 'manual' | 'automated'; revision: string } = { environment: 'paper', operation_mode: 'automated', revision: 'r7' }
    fetchMock.mockImplementation(async (input, init) => {
      if (String(input) === '/api/trading-mode') {
        if (init?.method === 'POST') {
          const body = JSON.parse(String(init.body))
          expect(body).toEqual({ environment: 'live', operation_mode: 'manual', expected_revision: 'r7', confirmed: true })
          current = { environment: 'live', operation_mode: 'manual', revision: 'r8' }
        }
        return Response.json(current)
      }
      return session()
    })
    const user = userEvent.setup()
    renderApp('/settings')
    await waitFor(() => expect(screen.getByTestId('trading-mode-status')).toHaveTextContent('Paper · Automated'))
    await user.click(screen.getByRole('button', { name: 'Switch to Live' }))
    expect(screen.getByRole('heading', { name: 'Confirm switch to Live Manual' })).toBeVisible()
    expect(screen.getByRole('button', { name: 'Confirm change' })).toBeDisabled()
    await user.click(screen.getByLabelText('I understand and confirm this change.'))
    await user.click(screen.getByRole('button', { name: 'Confirm change' }))
    expect(await screen.findByTestId('trading-mode-status')).toHaveTextContent('Live · Manual')
    expect(screen.getByText('LIVE')).toBeVisible()
  })

  it('cancels a confirmation without sending a mode change', async () => {
    const user = userEvent.setup()
    renderApp('/settings')
    await waitFor(() => expect(screen.getByTestId('trading-mode-status')).toHaveTextContent('Paper · Manual'))
    await user.click(screen.getByRole('button', { name: 'Enable Paper Automated' }))
    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('heading', { name: 'Confirm Paper Automated' })).toBeNull()
    expect(fetchMock.mock.calls.some(([url, init]) => String(url) === '/api/trading-mode' && init?.method === 'POST')).toBe(false)
  })

  it('invalidates a pending confirmation when a background refresh reports a new revision', async () => {
    let automated = false
    fetchMock.mockImplementation(async (input) => String(input) === '/api/trading-mode'
      ? tradingMode('paper', automated ? 'automated' : 'manual', automated ? 'r2' : 'r1')
      : session())
    const user = userEvent.setup()
    renderApp('/settings')
    await user.click(await screen.findByRole('button', { name: 'Switch to Live' }))
    await user.click(screen.getByLabelText('I understand and confirm this change.'))
    automated = true
    await act(async () => window.dispatchEvent(new Event('focus')))
    await waitFor(() => expect(screen.getByTestId('trading-mode-status')).toHaveTextContent('Paper · Automated'))
    expect(screen.queryByRole('button', { name: 'Confirm change' })).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Switch to Live' }))
    expect(screen.getByRole('button', { name: 'Confirm change' })).toBeDisabled()
  })

  it('keeps the last confirmed Live warning and disables controls when mode status is unavailable', async () => {
    let unavailable = false
    fetchMock.mockImplementation(async (input) => String(input) === '/api/trading-mode'
      ? unavailable ? new Response(null, { status: 503 }) : tradingMode('live')
      : session())
    const user = userEvent.setup()
    renderApp('/settings')
    expect(await screen.findByText('LIVE')).toBeVisible()
    unavailable = true
    await act(async () => window.dispatchEvent(new Event('focus')))
    expect(await screen.findByRole('alert')).toHaveTextContent('Trading mode is unavailable.')
    expect(screen.getByText('LIVE')).toBeVisible()
    expect(screen.getByTestId('trading-mode-status')).toHaveTextContent('Live · Manual (last known)')
    expect(screen.getByRole('button', { name: 'Switch to Paper' })).toBeDisabled()
    unavailable = false
    await user.click(screen.getByRole('button', { name: 'Retry' }))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Switch to Paper' })).toBeEnabled())
  })

  it.each(['timeout', 'gateway error'])('revalidates in the visible tab after a %s with a late commit', async (failure) => {
    let refreshMode: (() => void) | undefined
    const nativeInterval = window.setInterval.bind(window)
    const interval = vi.spyOn(window, 'setInterval').mockImplementation((handler, timeout) => {
      if (timeout === 5_000 && typeof handler === 'function') {
        refreshMode = handler as () => void
        return 0
      }
      return nativeInterval(handler, timeout)
    })
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    let live = false
    fetchMock.mockImplementation(async (input, init) => {
      if (String(input) !== '/api/trading-mode') return session()
      if (init?.method === 'POST') {
        if (failure === 'gateway error') return new Response(null, { status: 502 })
        throw new DOMException('Mode request timed out', 'TimeoutError')
      }
      return live ? tradingMode('live', 'manual', 'r2') : tradingMode()
    })
    try {
      const user = userEvent.setup()
      renderApp('/settings')
      await user.click(await screen.findByRole('button', { name: 'Switch to Live' }))
      await user.click(screen.getByLabelText('I understand and confirm this change.'))
      await user.click(screen.getByRole('button', { name: 'Confirm change' }))
      expect(await screen.findByRole('alert')).toHaveTextContent('The mode change could not be confirmed.')
      expect(screen.getByTestId('trading-mode-status')).toHaveTextContent('Paper · Manual')
      live = true
      expect(refreshMode).toBeDefined()
      await act(async () => refreshMode?.())
      expect(await screen.findByText('LIVE')).toBeVisible()
      expect(screen.getByTestId('trading-mode-status')).toHaveTextContent('Live · Manual')
    } finally {
      interval.mockRestore()
      visibility.mockRestore()
    }
  })

  it('does not expose a Live Automated activation action and reports the lock', async () => {
    const user = userEvent.setup()
    renderApp('/settings')
    await waitFor(() => expect(screen.getByTestId('trading-mode-status')).toHaveTextContent('Paper · Manual'))
    const locked = screen.getByRole('button', { name: 'Live Automated — Locked' })
    expect(locked).toBeDisabled()
    await user.click(locked)
    expect(fetchMock.mock.calls.some(([url, init]) => String(url) === '/api/trading-mode' && init?.method === 'POST')).toBe(false)
  })

  it('refreshes safely after a stale revision conflict', async () => {
    let reads = 0
    fetchMock.mockImplementation(async (input, init) => {
      if (String(input) === '/api/trading-mode') {
        if (init?.method === 'POST') return Response.json({ detail: 'Reconciliation blocked this change.' }, { status: 409 })
        reads += 1
        return tradingMode('paper', 'automated', reads > 1 ? 'r2' : 'r1')
      }
      return session()
    })
    const user = userEvent.setup()
    renderApp('/settings')
    await waitFor(() => expect(screen.getByTestId('trading-mode-status')).toHaveTextContent('Paper · Automated'))
    await user.click(screen.getByRole('button', { name: 'Use Manual' }))
    expect(await screen.findByText('Reconciliation blocked this change.')).toBeVisible()
    expect(screen.getByTestId('trading-mode-status')).toHaveTextContent('Paper · Automated')
    await act(async () => window.dispatchEvent(new Event('focus')))
    await waitFor(() => expect(reads).toBe(3))
    expect(screen.getByRole('alert')).toHaveTextContent('Reconciliation blocked this change.')
  })
})

async function submitCredentials(user: ReturnType<typeof userEvent.setup>) {
  await user.type(screen.getByLabelText('Email'), 'fixture@example.com')
  await user.type(screen.getByLabelText('Password'), 'synthetic-test-password')
  await user.click(screen.getByRole('button', { name: 'Sign in' }))
}

describe('Market Scanner', () => {
  const publishedAt = '2026-12-30T00:05:00Z'
  const pairs: MarketPair[] = [
    { symbol: 'ETHUSDT', base_asset: 'ETH', favorite: true, rank: 1, average_quote_volume: '20500000.50', available: true, reason: null, observed_at: publishedAt },
    { symbol: 'ABCUSDT', base_asset: 'ABC', favorite: false, rank: 2, average_quote_volume: '10200000', available: false, reason: 'Order book data is incomplete.', observed_at: publishedAt },
  ]

  function marketData(connection = 'connected', refreshDue = false, lineup = pairs) {
    return Response.json({ connection, published_at: publishedAt, updated_at: publishedAt, refresh_due: refreshDue, pairs: lineup })
  }

  beforeEach(() => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date(publishedAt))
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('keeps the ordered lineup visible through a failed read and worker recovery', async () => {
    let respond = () => Response.json({ connection: 'starting', published_at: null, updated_at: null, refresh_due: false, pairs: [] })
    fetchMock.mockImplementation(async (input) => {
      if (input === '/api/market-data') return respond()
      if (input === '/api/trading-mode') return tradingMode('live')
      return session()
    })
    await act(async () => { renderApp('/scanner') })
    await act(async () => { await vi.advanceTimersByTimeAsync(1) })
    expect(screen.getByText('Starting')).toBeVisible()
    expect(screen.getByText('No lineup published yet')).toBeVisible()

    respond = () => marketData()
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000) })

    const [, firstPair, secondPair] = screen.getAllByRole('row')
    expect(firstPair).toHaveTextContent(/1ETH\/USDT/)
    expect(firstPair).toHaveTextContent('Favorite')
    expect(firstPair).toHaveTextContent('20,500,000.5')
    expect(secondPair).toHaveTextContent(/2ABC\/USDT/)
    expect(secondPair).toHaveTextContent('Order book data is incomplete.')
    expect(screen.getByText('Connected')).toBeVisible()
    expect(screen.getByText('Worker heartbeat').nextElementSibling).toHaveTextContent('5s ago')
    expect(screen.getByText('Dec 30, 2026, 00:05 UTC')).toBeVisible()
    expect(screen.getByText('LIVE')).toBeVisible()

    respond = () => new Response(null, { status: 503 })
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000) })
    expect(screen.getByText('Showing the last published lineup. Pair availability is unconfirmed.')).toBeVisible()
    expect(firstPair).toHaveTextContent('Unconfirmed')

    respond = () => marketData('reconnecting', true)
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000) })
    expect(screen.getByText('Reconnecting')).toBeVisible()
    expect(screen.getByText('Daily lineup refresh is delayed.')).toBeVisible()
    expect(firstPair).toHaveTextContent('Unconfirmed')

    respond = () => marketData()
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000) })
    expect(screen.getByText('Connected')).toBeVisible()
    expect(firstPair).toHaveTextContent('Available')

    respond = () => marketData('connected', false, [])
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000) })
    expect(screen.getByText('No eligible pairs')).toBeVisible()
    expect(screen.queryByRole('table')).toBeNull()
  })

  it('shows observation ages independently of a fresh worker heartbeat', async () => {
    fetchMock.mockImplementation(async (input) => {
      if (input === '/api/trading-mode') return tradingMode()
      if (input !== '/api/market-data') return session()
      return marketData('connected', false, [
        { ...pairs[0], available: false, reason: 'Live market data is stale', observed_at: '2026-12-30T00:03:45Z' },
        { ...pairs[1], observed_at: null },
      ])
    })
    await act(async () => { renderApp('/scanner') })

    expect(screen.getByText('Worker heartbeat').nextElementSibling).toHaveTextContent('0s ago')
    const [, firstPair, secondPair] = screen.getAllByRole('row')
    expect(firstPair).toHaveTextContent('Unavailable')
    expect(firstPair).toHaveTextContent('Live market data is stale')
    expect(firstPair).toHaveTextContent(/Last observation\s*1m ago/)
    expect(firstPair.querySelector('time')).toHaveAttribute('datetime', '2026-12-30T00:03:45Z')
    expect(secondPair).toHaveTextContent('No observation reported')
  })

  it('aborts an in-flight read when hidden, expires the lineup on return, and stops polling after navigation', async () => {
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    let requests = 0
    let pendingSignal: AbortSignal | null | undefined
    let completeHiddenRead: (response: Response) => void = () => undefined
    let recover: (response: Response) => void = () => undefined
    fetchMock.mockImplementation(async (input, init) => {
      if (input === '/api/trading-mode') return tradingMode()
      if (input !== '/api/market-data') return session()
      requests += 1
      if (requests === 1) return marketData()
      if (requests === 2) {
        pendingSignal = init?.signal
        return new Promise(resolve => { completeHiddenRead = resolve })
      }
      return new Promise(resolve => { recover = resolve })
    })
    await act(async () => { renderApp('/scanner') })
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000) })
    expect(screen.getByText('Connected')).toBeVisible()
    expect(pendingSignal?.aborted).toBe(false)

    visibility.mockReturnValue('hidden')
    await act(async () => { document.dispatchEvent(new Event('visibilitychange')) })
    expect(pendingSignal?.aborted).toBe(true)
    await act(async () => { await vi.advanceTimersByTimeAsync(20_000) })
    expect(requests).toBe(2)

    visibility.mockReturnValue('visible')
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'))
      completeHiddenRead(marketData('connected', false, []))
    })
    expect(screen.getByText('Stale')).toBeVisible()
    expect(screen.getByText('ETH/USDT')).toBeVisible()
    await act(async () => { recover(marketData('connected', false, [])) })
    expect(screen.getByText('No eligible pairs')).toBeVisible()

    await act(async () => { screen.getByRole('link', { name: 'Dashboard' }).click() })
    await act(async () => { await vi.advanceTimersByTimeAsync(20_000) })
    expect(screen.getByRole('heading', { name: 'Dashboard' })).toBeVisible()
    expect(requests).toBe(3)
  })

  it('returns to sign-in when a scanner poll detects a revoked session', async () => {
    let revoked = false
    fetchMock.mockImplementation(async (input) => {
      if (input === '/api/trading-mode') return tradingMode()
      if (revoked) return new Response(null, { status: 401 })
      return input === '/api/market-data' ? marketData() : session()
    })
    await act(async () => { renderApp('/scanner') })
    await act(async () => { await vi.advanceTimersByTimeAsync(1) })
    expect(screen.getByText('ETH/USDT')).toBeVisible()
    revoked = true
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000) })
    expect(screen.getByRole('heading', { name: 'Sign in' })).toBeVisible()
    expect(screen.getByRole('status')).toHaveTextContent('Your session expired.')
    expect(screen.queryByText('ETH/USDT')).toBeNull()
  })
})

describe('Owner session', () => {
  it('waits for the session, then restores the requested page on sign-in', async () => {
    let finishSessionCheck: (response: Response) => void = () => undefined
    fetchMock.mockImplementationOnce(() => new Promise((resolve) => { finishSessionCheck = resolve }))
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }))
    const user = userEvent.setup()
    renderApp('/reports')
    expect(screen.getByRole('status')).toHaveTextContent('Checking your session')
    expect(screen.queryByRole('heading', { name: 'Reports' })).toBeNull()
    await act(async () => finishSessionCheck(new Response(null, { status: 401 })))
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeVisible()
    expect(screen.getByTestId('current-path')).toHaveTextContent('/login')
    await submitCredentials(user)
    expect(await screen.findByRole('heading', { name: 'Reports' })).toBeVisible()
    expect(screen.getByTestId('current-path')).toHaveTextContent('/reports')
  })

  it.each([
    [401, 'Invalid email or password.'],
    [429, 'Too many attempts. Try again in 2 minutes.'],
    [503, 'Authentication is unavailable. Try again.'],
  ])('shows the outcome of a rejected sign-in (%s)', async (status, message) => {
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 401 }))
    fetchMock.mockResolvedValueOnce(new Response(null, { status, headers: { 'Retry-After': '120' } }))
    const user = userEvent.setup()
    renderApp('/dashboard')
    await screen.findByRole('heading', { name: 'Sign in' })
    await submitCredentials(user)
    expect(await screen.findByRole('alert')).toHaveTextContent(message)
    expect(screen.getByLabelText('Password')).toHaveValue('')
  })

  it('distinguishes unavailable session checks and lets the owner retry', async () => {
    fetchMock.mockRejectedValueOnce(new TypeError('API unreachable'))
    const user = userEvent.setup()
    renderApp('/settings')
    expect(await screen.findByRole('alert')).toHaveTextContent('Authentication is unavailable.')
    expect(screen.queryByRole('heading', { name: 'Settings' })).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByRole('heading', { name: 'Settings' })).toBeVisible()
  })

  it('submits a password within the server length limit even when it contains surrogate pairs', async () => {
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 401 }))
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }))
    const user = userEvent.setup()
    const password = '🌿'.repeat(600)
    renderApp('/dashboard')
    await screen.findByRole('heading', { name: 'Sign in' })
    await user.type(screen.getByLabelText('Email'), 'fixture@example.com')
    await user.click(screen.getByLabelText('Password'))
    await user.paste(password)
    await user.click(screen.getByRole('button', { name: 'Sign in' }))
    await screen.findByRole('heading', { name: 'Dashboard' })

    const loginRequest = fetchMock.mock.calls.find(([url]) => url === '/api/auth/login')
    expect(JSON.parse(String(loginRequest?.[1]?.body)).password.length).toBe(password.length)
  })

  it('signs out from the shell and hides the protected page', async () => {
    fetchMock.mockResolvedValueOnce(session())
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }))
    const user = userEvent.setup()
    renderApp('/journal')
    await user.click(await screen.findByRole('button', { name: 'Sign out' }))
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeVisible()
    expect(screen.queryByRole('heading', { name: 'Trading Journal' })).toBeNull()
    expect(screen.getByTestId('current-path')).toHaveTextContent('/login')
  })

  it('stays signed out when a session check finishes after logout', async () => {
    let finishSessionCheck: (response: Response) => void = () => undefined
    let finishLogout: (response: Response) => void = () => undefined
    let sessionSignal: AbortSignal | null | undefined
    let sessionRequests = 0
    fetchMock.mockImplementation((input, init) => {
      if (String(input) === '/api/trading-mode') return Promise.resolve(tradingMode())
      if (init?.method === 'POST') return new Promise((resolve) => { finishLogout = resolve })
      sessionRequests += 1
      if (sessionRequests === 1) return Promise.resolve(session())
      sessionSignal = init?.signal
      return new Promise((resolve) => { finishSessionCheck = resolve })
    })
    const user = userEvent.setup()
    await act(async () => { renderApp('/reports') })
    await screen.findByRole('heading', { name: 'Reports' })
    await act(async () => window.dispatchEvent(new Event('focus')))
    expect(sessionSignal?.aborted).toBe(false)
    await user.click(screen.getByRole('button', { name: 'Sign out' }))
    expect(sessionSignal?.aborted).toBe(true)
    const staleSession = session()
    vi.spyOn(staleSession, 'json').mockResolvedValue({ expires_in_ms: 60_000 })
    await act(async () => {
      finishLogout(new Response(null, { status: 204 }))
      await Promise.resolve()
      finishSessionCheck(staleSession)
    })

    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeVisible()
    expect(screen.queryByRole('heading', { name: 'Reports' })).toBeNull()
  })

  it('returns to sign-in when the server reports an expired session', async () => {
    let sessionRequests = 0
    fetchMock.mockImplementation((input) => {
      if (String(input) === '/api/trading-mode') return Promise.resolve(tradingMode())
      sessionRequests += 1
      return Promise.resolve(sessionRequests === 1 ? session() : new Response(null, { status: 401 }))
    })
    await act(async () => { renderApp('/reports') })
    await screen.findByRole('heading', { name: 'Reports' })
    await act(async () => window.dispatchEvent(new Event('focus')))
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeVisible()
    expect(screen.getByRole('status')).toHaveTextContent('Your session expired.')
    expect(screen.getByTestId('current-path')).toHaveTextContent('/login')
  })

  it('explains session expiry when trading mode reports it before the session check', async () => {
    let sessionRequests = 0
    fetchMock.mockImplementation(async (input) => {
      if (String(input) === '/api/trading-mode') return new Response(null, { status: 401 })
      sessionRequests += 1
      return sessionRequests === 1 ? session() : new Response(null, { status: 401 })
    })
    renderApp('/settings')
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeVisible()
    expect(screen.getByRole('status')).toHaveTextContent('Your session expired.')
    expect(screen.queryByRole('heading', { name: 'Settings' })).toBeNull()
  })

  it('keeps the manual sign-out result when a pending mode request also returns 401', async () => {
    let finishMode: (response: Response) => void = () => undefined
    let finishLogout: (response: Response) => void = () => undefined
    fetchMock.mockImplementation(async (input) => {
      if (String(input) === '/api/trading-mode') return new Promise(resolve => { finishMode = resolve })
      if (String(input) === '/api/auth/logout') return new Promise(resolve => { finishLogout = resolve })
      return session()
    })
    const user = userEvent.setup()
    renderApp('/settings')
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith('/api/trading-mode', expect.anything()))
    await user.click(screen.getByRole('button', { name: 'Sign out' }))
    await act(async () => {
      finishLogout(new Response(null, { status: 204 }))
      finishMode(new Response(null, { status: 401 }))
    })
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeVisible()
    expect(screen.queryByText('Your session expired.')).toBeNull()
  })
})
