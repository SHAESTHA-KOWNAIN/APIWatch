import { Navigate, Outlet } from 'react-router'
import { useAuth } from './useAuth.js'
import { Panel } from '../components/Layout.jsx'

export default function SessionRoutes({ guestOnly = false }) {
  const { status, user, retry } = useAuth()

  if (status === 'loading') {
    return (
      <Panel title="Checking your session">
        <p role="status">Connecting to APIWatch…</p>
      </Panel>
    )
  }

  if (status === 'error') {
    return (
      <Panel title="Connection problem">
        <p role="alert">We couldn’t verify your session. Check your connection and try again.</p>
        <button type="button" onClick={retry}>Try again</button>
      </Panel>
    )
  }

  if (guestOnly && user) return <Navigate to="/dashboard" replace />
  if (!guestOnly && !user) return <Navigate to="/login" replace />
  return <Outlet />
}
