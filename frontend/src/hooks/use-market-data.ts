import { useEffect, useState } from 'react'

const POLL_INTERVAL = 5_000
const REQUEST_TIMEOUT = 10_000
const SNAPSHOT_TTL = 15_000

export type MarketConnection = 'starting' | 'connected' | 'reconnecting' | 'stale'

export interface MarketPair {
  symbol: string
  base_asset: string
  favorite: boolean
  rank: number
  average_quote_volume: string
  available: boolean
  reason: string | null
  observed_at: string | null
}

interface MarketData {
  connection: MarketConnection
  published_at: string | null
  refresh_due: boolean
  updated_at: string | null
  pairs: MarketPair[]
}

function isTimestamp(value: unknown) {
  return value === null || (typeof value === 'string' && Number.isFinite(Date.parse(value)))
}

function isMarketPair(value: unknown): value is MarketPair {
  if (typeof value !== 'object' || value === null) return false
  const pair = value as Record<string, unknown>
  return typeof pair.symbol === 'string' && typeof pair.base_asset === 'string' &&
    typeof pair.favorite === 'boolean' && typeof pair.rank === 'number' &&
    Number.isInteger(pair.rank) && pair.rank > 0 &&
    typeof pair.average_quote_volume === 'string' && pair.average_quote_volume.trim() !== '' &&
    Number.isFinite(Number(pair.average_quote_volume)) &&
    typeof pair.available === 'boolean' && (pair.reason === null || typeof pair.reason === 'string') &&
    isTimestamp(pair.observed_at)
}

function isMarketData(value: unknown): value is MarketData {
  if (typeof value !== 'object' || value === null) return false
  const data = value as Record<string, unknown>
  return (data.connection === 'starting' || data.connection === 'connected' ||
    data.connection === 'reconnecting' || data.connection === 'stale') &&
    isTimestamp(data.published_at) && isTimestamp(data.updated_at) &&
    typeof data.refresh_due === 'boolean' && Array.isArray(data.pairs) && data.pairs.every(isMarketPair)
}

export function useMarketData(onSessionExpired: () => void) {
  const [snapshot, setSnapshot] = useState<{ data: MarketData; requestedAt: number } | null>(null)
  const [readFailed, setReadFailed] = useState(false)
  const [now, setNow] = useState(Date.now)

  useEffect(() => {
    let request: AbortController | null = null
    let nextPoll: number | undefined

    async function poll() {
      if (request || document.visibilityState !== 'visible') return
      const controller = new AbortController()
      const requestedAt = Date.now()
      let sessionExpired = false
      request = controller
      try {
        const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(REQUEST_TIMEOUT)])
        const response = await fetch('/api/market-data', {
          cache: 'no-store', credentials: 'same-origin', redirect: 'error', signal,
        })
        if (controller.signal.aborted) return
        if (response.status === 401) {
          sessionExpired = true
          onSessionExpired()
          return
        }
        if (!response.ok) throw new Error('Market data is unavailable')
        const data: unknown = await response.json()
        if (controller.signal.aborted) return
        signal.throwIfAborted()
        if (!isMarketData(data)) throw new Error('Invalid market data snapshot')
        setSnapshot({ data, requestedAt })
        setReadFailed(false)
        setNow(Date.now())
      } catch {
        if (!controller.signal.aborted) setReadFailed(true)
      } finally {
        if (request === controller) {
          request = null
          if (!sessionExpired && document.visibilityState === 'visible') {
            nextPoll = window.setTimeout(poll, POLL_INTERVAL)
          }
        }
      }
    }

    function stopPolling() {
      window.clearTimeout(nextPoll)
      request?.abort()
      request = null
    }

    function onVisibilityChange() {
      if (document.visibilityState === 'visible') {
        setNow(Date.now())
        window.clearTimeout(nextPoll)
        void poll()
      } else {
        stopPolling()
      }
    }

    const clock = window.setInterval(() => {
      if (document.visibilityState === 'visible') setNow(Date.now())
    }, 1_000)
    void poll()
    document.addEventListener('visibilitychange', onVisibilityChange)
    return () => {
      document.removeEventListener('visibilitychange', onVisibilityChange)
      window.clearInterval(clock)
      stopPolling()
    }
  }, [onSessionExpired])

  const snapshotExpired = snapshot !== null && now - snapshot.requestedAt >= SNAPSHOT_TTL
  return { data: snapshot?.data ?? null, now, readFailed, snapshotExpired }
}
