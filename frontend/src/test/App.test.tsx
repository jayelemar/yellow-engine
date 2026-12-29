import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, useLocation } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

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
    renderApp('/reports')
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
    renderApp('/reports')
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
