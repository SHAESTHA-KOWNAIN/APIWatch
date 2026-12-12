import { useState } from 'react'
import { Link, Navigate, useLocation } from 'react-router'
import { ApiError } from '../api/client.js'
import { useAuth } from '../auth/useAuth.js'
import { Panel } from '../components/Layout.jsx'

function messages(value) {
  return (Array.isArray(value) ? value : [value]).filter((item) => typeof item === 'string')
}

function formErrors(error) {
  if (!(error instanceof ApiError)) {
    return { general: ['Something went wrong. Please try again.'] }
  }
  if (error.status === 403) {
    return { general: ['We couldn’t verify the request. Please try again.'] }
  }
  if (error.status !== 400) return { general: [error.message] }

  const { email, password, detail, non_field_errors } = error.data ?? {}
  const errors = {
    email: messages(email),
    password: messages(password),
    general: [...messages(detail), ...messages(non_field_errors)],
  }
  if (Object.values(errors).every((items) => items.length === 0)) {
    errors.general.push(error.message)
  }
  return errors
}

function ErrorMessages({ id, items }) {
  if (!items?.length) return null
  return (
    <ul className="form-errors" id={id} role="alert">
      {items.map((message, index) => <li key={index}>{message}</li>)}
    </ul>
  )
}

export default function AuthPage({ registration = false }) {
  const { login, register } = useAuth()
  const location = useLocation()
  const [errors, setErrors] = useState({})
  const [busy, setBusy] = useState(false)
  const [registeredEmail, setRegisteredEmail] = useState(null)
  const title = registration ? 'Create an account' : 'Log in'

  async function submit(event) {
    event.preventDefault()
    if (busy) return
    const { email, password } = Object.fromEntries(new FormData(event.currentTarget))
    setErrors({})
    setBusy(true)

    try {
      if (registration) {
        const user = await register({ email, password })
        setRegisteredEmail(user.email)
      } else {
        await login({ email, password })
      }
    } catch (error) {
      setErrors(formErrors(error))
    } finally {
      setBusy(false)
    }
  }

  if (registeredEmail) {
    return <Navigate to="/login" replace state={{ registeredEmail }} />
  }

  return (
    <Panel title={title}>
      {!registration && location.state?.registeredEmail && (
        <p className="notice" role="status">Your account is ready. Log in to continue.</p>
      )}
      <form onSubmit={submit}>
        <ErrorMessages items={errors.general} />
        <fieldset disabled={busy}>
          <div className="field">
            <label htmlFor="email">Email</label>
            <input
              id="email"
              name="email"
              type="email"
              autoComplete="username"
              maxLength={254}
              required
              defaultValue={registration ? '' : location.state?.registeredEmail}
              aria-invalid={Boolean(errors.email?.length)}
              aria-describedby={errors.email?.length ? 'email-errors' : undefined}
            />
            <ErrorMessages id="email-errors" items={errors.email} />
          </div>
          <div className="field">
            <label htmlFor="password">Password</label>
            <input
              id="password"
              name="password"
              type="password"
              autoComplete={registration ? 'new-password' : 'current-password'}
              maxLength={128}
              required
              aria-invalid={Boolean(errors.password?.length)}
              aria-describedby={errors.password?.length ? 'password-errors' : undefined}
            />
            <ErrorMessages id="password-errors" items={errors.password} />
          </div>
          <button type="submit">
            {busy ? (registration ? 'Creating account…' : 'Logging in…') : title}
          </button>
        </fieldset>
      </form>
      <p className="auth-switch">
        {registration ? 'Already have an account? ' : 'New to APIWatch? '}
        <Link to={registration ? '/login' : '/register'}>
          {registration ? 'Log in' : 'Create an account'}
        </Link>
      </p>
    </Panel>
  )
}
