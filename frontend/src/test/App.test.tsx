import { act, render, screen } from '@testing-library/react'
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

const fetchMock = vi.fn<typeof fetch>()

beforeEach(() => {
  fetchMock.mockReset().mockImplementation(async () => session())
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
    fetchMock.mockResolvedValueOnce(session())
    fetchMock.mockImplementationOnce((_, init) => {
      sessionSignal = init?.signal
      return new Promise((resolve) => { finishSessionCheck = resolve })
    })
    fetchMock.mockImplementationOnce(() => new Promise((resolve) => { finishLogout = resolve }))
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
    fetchMock.mockResolvedValueOnce(session())
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 401 }))
    renderApp('/reports')
    await screen.findByRole('heading', { name: 'Reports' })
    await act(async () => window.dispatchEvent(new Event('focus')))
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeVisible()
    expect(screen.getByRole('status')).toHaveTextContent('Your session expired.')
    expect(screen.getByTestId('current-path')).toHaveTextContent('/login')
  })
})
