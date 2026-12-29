import { useEffect, useState } from 'react'

const POLL_INTERVAL = 5_000
const REQUEST_TIMEOUT = 10_000
export const SNAPSHOT_TTL = 15_000

export function useVisibleSnapshot<T>(
  path: string | null, validate: (value: unknown) => value is T,
  onSessionExpired: () => void, onSnapshot?: (value: T, requestedAt: number) => void,
) {
  const [snapshot, setSnapshot] = useState<{ path: string; data: T; requestedAt: number } | null>(null)
  const [failedPath, setFailedPath] = useState<string | null>(null)
  const [now, setNow] = useState(Date.now)

  useEffect(() => {
    if (!path) return
    const address = path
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
        const response = await fetch(address, {
          cache: 'no-store', credentials: 'same-origin', redirect: 'error', signal,
        })
        if (controller.signal.aborted) return
        if (response.status === 401) {
          sessionExpired = true
          onSessionExpired()
          return
        }
        if (!response.ok) throw new Error('Scanner data is unavailable')
        const data: unknown = await response.json()
        if (controller.signal.aborted) return
        signal.throwIfAborted()
        if (!validate(data)) throw new Error('Invalid scanner snapshot')
        onSnapshot?.(data, requestedAt)
        setSnapshot({ path: address, data, requestedAt })
        setFailedPath(null)
        setNow(Date.now())
      } catch {
        if (!controller.signal.aborted) setFailedPath(address)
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
  }, [path, validate, onSessionExpired, onSnapshot])

  const current = path !== null && snapshot?.path === path ? snapshot : null
  const snapshotExpired = current !== null && now - current.requestedAt >= SNAPSHOT_TTL
  return { data: current?.data ?? null, requestedAt: current?.requestedAt, now, readFailed: path !== null && failedPath === path, snapshotExpired }
}
