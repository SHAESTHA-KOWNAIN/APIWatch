import { useState } from 'react'
import { useAuth } from '../auth/useAuth.js'

export default function Dashboard() {
  const { user, logout } = useAuth()
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)

  async function handleLogout() {
    if (busy) return
    setBusy(true)
    setFailed(false)
    try {
      await logout()
    } catch {
      setFailed(true)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="dashboard">
      <div className="dashboard-heading">
        <div>
          <h1>Dashboard</h1>
          <p className="account-email">Signed in as {user.email}</p>
        </div>
        <button className="secondary-button" type="button" disabled={busy} onClick={handleLogout}>
          {busy ? 'Logging out…' : 'Log out'}
        </button>
      </div>
      {failed && <p className="form-errors" role="alert">We couldn’t confirm logout. Please try again.</p>}
      <section className="panel" aria-labelledby="monitors-title">
        <h2 id="monitors-title">Monitors</h2>
        <p>No monitors yet.</p>
      </section>
    </div>
  )
}
