import { useCallback, useState } from 'react'
import { useVisibleSnapshot } from './use-visible-snapshot'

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

export interface MarketGateFailures {
  publishedAt: number
  feedAt: number
  pairAt: ReadonlyMap<string, number>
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
  const [gateFailures, setGateFailures] = useState<MarketGateFailures>({
    publishedAt: Number.NEGATIVE_INFINITY, feedAt: Number.NEGATIVE_INFINITY, pairAt: new Map(),
  })
  const rememberFailures = useCallback((data: MarketData) => {
    const publishedAt = data.published_at ? Date.parse(data.published_at) : Number.NEGATIVE_INFINITY
    const at = data.updated_at ? Date.parse(data.updated_at) : Number.NEGATIVE_INFINITY
    setGateFailures(previous => {
      const newestPublication = Math.max(previous.publishedAt, publishedAt)
      if (data.connection !== 'connected') {
        return { ...previous, publishedAt: newestPublication, feedAt: Math.max(previous.feedAt, at) }
      }
      const pairAt = new Map(
        [...previous.pairAt].filter(([, failedAt]) => failedAt >= at - 30 * 60_000),
      )
      for (const pair of data.pairs) {
        if (!pair.available) pairAt.set(pair.symbol, Math.max(pairAt.get(pair.symbol) ?? at, at))
      }
      return { ...previous, publishedAt: newestPublication, pairAt }
    })
  }, [])
  const snapshot = useVisibleSnapshot('/api/market-data', isMarketData, onSessionExpired, rememberFailures)
  return { ...snapshot, gateFailures }
}
