import { useRef, useState, type FormEvent } from 'react'

import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { authRequest } from '@/lib/auth'

function signInError(response: Response) {
  if (response.status === 401) return 'Invalid email or password.'
  if (response.status === 429) {
    const retryAfter = Number(response.headers.get('Retry-After'))
    if (!Number.isFinite(retryAfter) || retryAfter <= 0) return 'Too many attempts. Try again later.'
    const minutes = Math.ceil(retryAfter / 60)
    return 'Too many attempts. Try again in ' + minutes + (minutes === 1 ? ' minute.' : ' minutes.')
  }
  if (response.status === 400) return 'Check the email and password and try again.'
  return 'Authentication is unavailable. Try again.'
}

export default function SignInPage({
  expired,
  onSignedIn,
}: {
  expired: boolean
  onSignedIn: () => void
}) {
  const passwordInput = useRef<HTMLInputElement>(null)
  const [message, setMessage] = useState('')
  const [pending, setPending] = useState(false)

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (pending) return
    const form = new FormData(event.currentTarget)
    const password = passwordInput.current
    setPending(true)
    setMessage('')
    try {
      const response = await authRequest('/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email: form.get('email'), password: form.get('password') }),
      })
      if (response.status === 204) onSignedIn()
      else setMessage(signInError(response))
    } catch {
      setMessage('Authentication is unavailable. Try again.')
    } finally {
      if (password) password.value = ''
      setPending(false)
    }
  }

  return (
    <main className="grid min-h-svh place-items-center p-5">
      <section className="w-full max-w-sm rounded-xl border bg-card p-6 text-card-foreground shadow-sm sm:p-8">
        <h1 className="text-2xl font-semibold tracking-tight">Sign in</h1>
        <p className="mt-1 text-sm text-muted-foreground">Personal Trading Workspace</p>
        {expired && <p className="mt-4 text-sm" role="status">Your session expired. Sign in again.</p>}
        <form className="mt-6 grid gap-4" onSubmit={submit} aria-describedby={message ? 'sign-in-error' : undefined}>
          <div className="grid gap-2">
            <label className="text-sm font-medium" htmlFor="owner-email">Email</label>
            <Input id="owner-email" name="email" type="email" autoComplete="username" required maxLength={254} />
          </div>
          <div className="grid gap-2">
            <label className="text-sm font-medium" htmlFor="owner-password">Password</label>
            <Input id="owner-password" name="password" type="password" autoComplete="current-password" required ref={passwordInput} />
          </div>
          {message && <p id="sign-in-error" className="text-sm text-destructive" role="alert">{message}</p>}
          <Button type="submit" disabled={pending}>{pending ? 'Signing in…' : 'Sign in'}</Button>
        </form>
      </section>
    </main>
  )
}
