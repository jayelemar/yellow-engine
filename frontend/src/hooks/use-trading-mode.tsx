import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'

export type TradingEnvironment = 'paper' | 'live'
export type OperationMode = 'manual' | 'automated'
export interface TradingMode {
  environment: TradingEnvironment
  operation_mode: OperationMode
  revision: string
  exchange_target?: 'disabled' | 'production' | 'testnet'
}

type TradingModeContextValue = {
  mode: TradingMode | null
  available: boolean
  loading: boolean
  pending: boolean
  error: string | null
  refresh: () => Promise<boolean>
  transition: (environment: TradingEnvironment, operationMode: OperationMode, confirmedRevision?: string) => Promise<boolean>
}

const TradingModeContext = createContext<TradingModeContextValue | null>(null)
const MODE_REFRESH_INTERVAL = 5_000
const UNAVAILABLE_MESSAGE = 'Trading mode is unavailable. Retry to load the current server state.'

function isTradingMode(value: unknown): value is TradingMode {
  if (!value || typeof value !== 'object') return false
  const mode = value as Record<string, unknown>
  return (mode.environment === 'paper' || mode.environment === 'live') &&
    (mode.operation_mode === 'manual' || mode.operation_mode === 'automated') &&
    typeof mode.revision === 'string'
}

async function readResponse(response: Response): Promise<TradingMode> {
  const value: unknown = await response.json()
  if (!isTradingMode(value)) throw new Error('The trading mode response was invalid.')
  return value
}

export function TradingModeProvider({ children, onSessionExpired }: { children: React.ReactNode; onSessionExpired: () => void }) {
  const [mode, setMode] = useState<TradingMode | null>(null)
  const [available, setAvailable] = useState(false)
  const [loading, setLoading] = useState(true)
  const [pending, setPending] = useState(false)
  const [transitionError, setTransitionError] = useState<string | null>(null)
  const active = useRef(false)
  const requestVersion = useRef(0)
  const readInFlight = useRef(false)
  const transitionInFlight = useRef(false)

  const refresh = useCallback(async ({ background = false } = {}) => {
    if (!active.current || transitionInFlight.current || (background && readInFlight.current)) return false
    const version = ++requestVersion.current
    readInFlight.current = true
    if (!background) setLoading(true)
    try {
      const response = await fetch('/api/trading-mode', {
        cache: 'no-store', credentials: 'same-origin', redirect: 'error',
        signal: AbortSignal.timeout(10_000),
      })
      if (version !== requestVersion.current) return false
      if (response.status === 401) {
        onSessionExpired()
        return false
      }
      if (!response.ok) throw new Error(UNAVAILABLE_MESSAGE)
      const current = await readResponse(response)
      if (version !== requestVersion.current) return false
      setMode(current)
      setAvailable(true)
      return true
    } catch {
      if (version === requestVersion.current) {
        setAvailable(false)
      }
      return false
    } finally {
      if (version === requestVersion.current) {
        readInFlight.current = false
        setLoading(false)
      }
    }
  }, [onSessionExpired])

  useEffect(() => {
    active.current = true
    const initialLoad = window.setTimeout(() => { void refresh() }, 0)
    const onFocus = () => { void refresh() }
    const refreshTimer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void refresh({ background: true })
    }, MODE_REFRESH_INTERVAL)
    window.addEventListener('focus', onFocus)
    return () => {
      active.current = false
      requestVersion.current += 1
      readInFlight.current = false
      window.clearTimeout(initialLoad)
      window.clearInterval(refreshTimer)
      window.removeEventListener('focus', onFocus)
    }
  }, [refresh])

  const transition = useCallback(async (environment: TradingEnvironment, operationMode: OperationMode, confirmedRevision?: string) => {
    if (!active.current || !mode || !available || loading || pending || transitionInFlight.current) return false
    transitionInFlight.current = true
    const version = ++requestVersion.current
    readInFlight.current = false
    setPending(true)
    setTransitionError(null)
    try {
      const response = await fetch('/api/trading-mode', {
        method: 'POST', cache: 'no-store', credentials: 'same-origin', redirect: 'error',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          environment,
          operation_mode: operationMode,
          expected_revision: confirmedRevision ?? mode.revision,
          ...(confirmedRevision ? { confirmed: true } : {}),
        }),
        signal: AbortSignal.timeout(10_000),
      })
      if (version !== requestVersion.current) return false
      if (response.status === 401) {
        onSessionExpired()
        return false
      }
      if (response.status === 409) {
        let detail = 'The mode changed elsewhere. Current server state refreshed.'
        try { detail = (await response.json()).detail || detail } catch { /* keep safe fallback */ }
        setTransitionError(detail)
        transitionInFlight.current = false
        await refresh()
        return false
      }
      if (response.status === 403) {
        let detail = 'Live Automated is locked until Phase 12.'
        try { detail = (await response.json()).detail || detail } catch { /* keep safe fallback */ }
        setTransitionError(detail)
        return false
      }
      if (response.status >= 500) throw new Error('The mode change could not be confirmed.')
      if (!response.ok) {
        let detail = 'The requested change was denied. Your current mode has not changed.'
        try { detail = (await response.json()).detail || detail } catch { /* keep safe fallback */ }
        setTransitionError(detail)
        return false
      }
      const updated = await readResponse(response)
      if (version === requestVersion.current) setMode(updated)
      return true
    } catch {
      if (version !== requestVersion.current) return false
      transitionInFlight.current = false
      setAvailable(false)
      setTransitionError('The mode change could not be confirmed. Review the current server state before trying again.')
      await refresh()
      return false
    } finally {
      transitionInFlight.current = false
      setPending(false)
      if (version === requestVersion.current) setLoading(false)
    }
  }, [available, loading, mode, onSessionExpired, pending, refresh])

  const error = available ? transitionError : UNAVAILABLE_MESSAGE
  const value = useMemo(
    () => ({ mode, available, loading, pending, error, refresh, transition }),
    [mode, available, loading, pending, error, refresh, transition],
  )
  return <TradingModeContext.Provider value={value}>{children}</TradingModeContext.Provider>
}

// eslint-disable-next-line react-refresh/only-export-components
export function useTradingMode() {
  const value = useContext(TradingModeContext)
  if (!value) throw new Error('useTradingMode must be used inside TradingModeProvider')
  return value
}
