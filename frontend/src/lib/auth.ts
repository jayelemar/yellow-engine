export function authRequest(path: '/session' | '/login' | '/logout', init?: RequestInit) {
  return fetch('/api/auth' + path, {
    ...init,
    cache: 'no-store',
    credentials: 'same-origin',
    redirect: 'error',
    signal: init?.signal ?? AbortSignal.timeout(10_000),
  })
}
