import { useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState, type SubmitEvent } from 'react'
import { ApiError } from '../api/client.ts'
import { dropData, signIn } from '../session.ts'

const REASONS = {
  ended: 'Please sign in again.',
  'not-staff': 'This app is for staff.',
}

export function SignIn({ why }: { why?: keyof typeof REASONS }) {
  const client = useQueryClient()
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [missing, setMissing] = useState({ email: false, password: false })
  const [problem, setProblem] = useState<string | null>(null)
  const [isBusy, setIsBusy] = useState(false)
  const emailField = useRef<HTMLInputElement>(null)
  const passwordField = useRef<HTMLInputElement>(null)

  useEffect(() => dropData(client), [client])
  useEffect(() => {
    document.title = 'Sign in · Serviqra'
    emailField.current?.focus()
  }, [])

  async function submit(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault()
    if (isBusy) return
    const empty = { email: !email.trim(), password: !password }
    setMissing(empty)
    setProblem(null)
    if (empty.email) return emailField.current?.focus()
    if (empty.password) return passwordField.current?.focus()
    setIsBusy(true)
    try {
      await signIn(client, email.trim(), password)
    } catch (error) {
      setProblem(explain(error))
      passwordField.current?.focus()
    } finally {
      setPassword('')
      setIsBusy(false)
    }
  }

  return (
    <main className="sign-in">
      <h1>Serviqra</h1>
      {why && !problem && <p role="status">{REASONS[why]}</p>}
      {/* Never sent by the browser itself, which would put the password into the address. */}
      <form method="post" onSubmit={submit} noValidate>
        <div className="field">
          <label htmlFor="email">Email</label>
          <input
            ref={emailField}
            id="email"
            type="email"
            autoComplete="username"
            spellCheck={false}
            value={email}
            onChange={(event) => setEmail(event.target.value)}
            aria-invalid={missing.email}
            aria-describedby={missing.email ? 'email-missing' : undefined}
          />
          {missing.email && (
            <p id="email-missing" className="problem" role="alert">
              Enter your email
            </p>
          )}
        </div>
        <div className="field">
          <label htmlFor="password">Password</label>
          <input
            ref={passwordField}
            id="password"
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            aria-invalid={missing.password}
            aria-describedby={missing.password ? 'password-missing' : undefined}
          />
          {missing.password && (
            <p id="password-missing" className="problem" role="alert">
              Enter your password
            </p>
          )}
        </div>
        {problem && (
          <p className="problem" role="alert">
            {problem}
          </p>
        )}
        {/* Not `disabled`, which would take the focus away. */}
        <button type="submit" className="primary" aria-disabled={isBusy}>
          {isBusy ? 'Signing in' : 'Sign in'}
        </button>
      </form>
    </main>
  )
}

function explain(error: unknown): string {
  if (!(error instanceof ApiError) || error.isUnreachable) {
    return 'Serviqra cannot be reached. Try again.'
  }
  if (error.status === 401) return 'The email or password is not right.'
  if (error.status === 422) return 'Check the email address.'
  if (error.status === 429) {
    const minutes = Math.ceil((error.retryAfterSeconds ?? 60) / 60)
    const wait = minutes === 1 ? 'a minute' : `${minutes} minutes`
    return `Too many failed sign-ins. Try again in ${wait}.`
  }
  return error.message || 'Signing in did not work. Try again.'
}
