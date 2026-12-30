
import { Navigate, Route, Routes, useLocation } from 'react-router'
import { Button } from '@/components/ui/button'
import { RiskPanel } from '@/components/RiskPanel'
import { PaperPanel } from '@/components/PaperPanel'
import { LivePanel } from '@/components/LivePanel'
import { useOwnerSession } from '@/hooks/use-owner-session'
import AppLayout from './components/layout/AppLayout'
import MarketScannerPage from './pages/MarketScannerPage'
import PlaceholderPage from './pages/PlaceholderPage'
import SignInPage from './pages/SignInPage'
import { TradingModeProvider } from './hooks/use-trading-mode'

function App() {
  const location = useLocation()
  const { state, checkSession, recheckExpiredSession, signOut, logoutPending, logoutFailed } = useOwnerSession()
  const onLoginPage = location.pathname === '/login'

  if (state.kind === 'checking') {
    return <main className="grid min-h-svh place-items-center p-5"><p role="status">Checking your session…</p></main>
  }

  if (state.kind === 'unavailable') {
    return (
      <main className="grid min-h-svh place-items-center p-5">
        <div className="grid justify-items-center gap-4 text-center">
          <p role="alert">{logoutFailed ? 'Sign-out could not be confirmed.' : 'Authentication is unavailable.'}</p>
          <Button onClick={logoutFailed ? signOut : checkSession} disabled={logoutPending}>
            {logoutFailed ? 'Retry sign-out' : 'Retry'}
          </Button>
        </div>
      </main>
    )
  }

  if (state.kind === 'signed-out') {
    if (onLoginPage) return <SignInPage expired={state.expired} onSignedIn={checkSession} />
    return <Navigate to="/login" replace state={{ returnTo: location.pathname + location.search + location.hash }} />
  }

  if (onLoginPage) {
    const returnTo: unknown = location.state?.returnTo
    const isLocalPath = typeof returnTo === 'string' && /^\/(?![\\/])/.test(returnTo)
    return <Navigate to={isLocalPath ? returnTo : '/dashboard'} replace />
  }

  return (
    <TradingModeProvider onSessionExpired={recheckExpiredSession}>
    <Routes>
      <Route element={<AppLayout onSignOut={signOut} signingOut={logoutPending} />}>
        <Route index element={<Navigate to="/dashboard" replace />} />

        <Route
          path="dashboard"
          element={
            <section className="mx-auto flex w-full max-w-6xl flex-col gap-6">
              <h1 className="text-3xl font-semibold tracking-tight">Dashboard</h1>
              <PaperPanel view="dashboard" onSessionExpired={recheckExpiredSession} />
              <LivePanel onSessionExpired={recheckExpiredSession} />
              <RiskPanel onSessionExpired={recheckExpiredSession} />
            </section>
          }
        />

        <Route
          path="scanner"
          element={<MarketScannerPage onSessionExpired={recheckExpiredSession} />}
        />

        <Route
          path="journal"
          element={
            <section className="mx-auto flex w-full max-w-6xl flex-col gap-6">
              <h1 className="text-3xl font-semibold tracking-tight">Trading Journal</h1>
              <PaperPanel view="journal" onSessionExpired={recheckExpiredSession} />
              <LivePanel view="journal" onSessionExpired={recheckExpiredSession} />
            </section>
          }
        />

        <Route
          path="reports"
          element={
            <PlaceholderPage
              title="Reports"
              description="Review performance reports and summaries."
            />
          }
        />

        <Route
          path="settings"
          element={
            <PlaceholderPage
              title="Settings"
              description="Choose the trading environment and manage Paper automation."
              settings
              afterSettings={<RiskPanel settings onSessionExpired={recheckExpiredSession} />}
            />
          }
        />

        <Route path="*" element={<Navigate to="/dashboard" replace />} />
      </Route>
    </Routes>
    </TradingModeProvider>
  )
}

export default App
