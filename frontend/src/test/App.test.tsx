
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'
import { MemoryRouter } from 'react-router'

import App from '../App'

function renderApp(initialEntry = '/') {
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <App />
    </MemoryRouter>,
  )
}

describe('Application routing', () => {
  it('redirects the root route to the dashboard', () => {
    renderApp('/')

    expect(
      screen.getByRole('heading', { name: 'Dashboard', level: 1 }),
    ).toBeTruthy()
  })

  it.each([
    ['/dashboard', 'Dashboard'],
    ['/scanner', 'Market Scanner'],
    ['/journal', 'Trading Journal'],
    ['/reports', 'Reports'],
    ['/settings', 'Settings'],
  ])('renders the correct page for %s', (path, title) => {
    renderApp(path)

    expect(
      screen.getByRole('heading', { name: title, level: 1 }),
    ).toBeTruthy()
  })

  it('redirects unknown routes to the dashboard', () => {
    renderApp('/unknown-route')

    expect(
      screen.getByRole('heading', { name: 'Dashboard', level: 1 }),
    ).toBeTruthy()
  })
})

describe('Sidebar navigation', () => {
  it('navigates to the Market Scanner page', async () => {
    const user = userEvent.setup()

    renderApp('/dashboard')

    await user.click(
      screen.getByRole('link', { name: 'Market Scanner' }),
    )

    expect(
      screen.getByRole('heading', { name: 'Market Scanner', level: 1 }),
    ).toBeTruthy()
  })

  it('marks the current navigation item as active', () => {
    renderApp('/journal')

    const journalLink = screen.getByRole('link', {
      name: 'Trading Journal',
    })

    expect(journalLink.hasAttribute('data-active')).toBe(true)
  })
})
