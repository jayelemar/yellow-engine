import { useCallback, useEffect, useRef, useState } from 'react'

import { authRequest } from '@/lib/auth'

type SessionState =
  | { kind: 'checking'; expired?: boolean }
  | { kind: 'signed-out'; expired: boolean }
  | { kind: 'signed-in'; expiresIn: number }
  | { kind: 'unavailable' }

export function useOwnerSession() {
  const [state, setState] = useState<SessionState>({ kind: 'checking' })
  const [logoutPending, setLogoutPending] = useState(false)
  const [logoutFailed, setLogoutFailed] = useState(false)
  const sessionCheck = useRef<AbortController | null>(null)

  useEffect(() => {
    if (state.kind !== 'checking' && state.kind !== 'signed-in') return

    const expired = state.kind === 'signed-in' || state.expired === true
    const controller = new AbortController()
    sessionCheck.current = controller
    let timer: number | undefined
    let pending = false
    async function check() {
      if (pending || controller.signal.aborted) return
      pending = true
      window.clearTimeout(timer)
      try {
        const response = await authRequest('/session', {
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10_000)]),
        })
        if (controller.signal.aborted) return
        if (response.status === 401) {
          setState({ kind: 'signed-out', expired })
          return
        }
        if (!response.ok) throw new Error('Session status unavailable')
        const data = await response.json()
        const expiresIn = data?.expires_in_ms
        if (typeof expiresIn !== 'number' || !Number.isFinite(expiresIn) || expiresIn < 0) {
          throw new Error('Invalid session status')
        }
        if (!controller.signal.aborted) setState({ kind: 'signed-in', expiresIn })
      } catch {
        if (!controller.signal.aborted) setState({ kind: 'unavailable' })
      }
    }

    if (state.kind === 'checking') void check()
    else timer = window.setTimeout(check, Math.min(state.expiresIn, 15_000))
    window.addEventListener('focus', check)
    return () => {
      controller.abort()
      if (sessionCheck.current === controller) sessionCheck.current = null
      window.clearTimeout(timer)
      window.removeEventListener('focus', check)
    }
  }, [state])

  const checkSession = useCallback(() => {
    setState({ kind: 'checking' })
  }, [])

  const recheckExpiredSession = useCallback(() => {
    sessionCheck.current?.abort()
    setState(current => current.kind === 'signed-in' ? { kind: 'checking', expired: true } : current)
  }, [])

  async function signOut() {
    sessionCheck.current?.abort()
    setLogoutPending(true)
    try {
      const response = await authRequest('/logout', { method: 'POST' })
      if (!response.ok && response.status !== 401) throw new Error('Sign-out unavailable')
      setLogoutFailed(false)
      setState({ kind: 'signed-out', expired: false })
    } catch {
      setLogoutFailed(true)
      setState({ kind: 'unavailable' })
    } finally {
      setLogoutPending(false)
    }
  }

  return { state, checkSession, recheckExpiredSession, signOut, logoutPending, logoutFailed }
}
