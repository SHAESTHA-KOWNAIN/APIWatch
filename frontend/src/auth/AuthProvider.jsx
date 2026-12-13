import { useEffect, useState } from 'react'
import { api } from '../api/client.js'
import { AuthContext } from './useAuth.js'

export default function AuthProvider({ children }) {
  const [session, setSession] = useState({ status: 'loading' })
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    let active = true

    api.currentUser().then(
      (user) => {
        if (active) setSession({ status: 'ready', user })
      },
      () => {
        if (active) setSession({ status: 'error' })
      },
    )

    return () => {
      active = false
    }
  }, [attempt])

  function retry() {
    setSession({ status: 'loading' })
    setAttempt((count) => count + 1)
  }

  async function login(credentials) {
    const user = await api.login(credentials)
    setSession({ status: 'ready', user })
  }

  async function logout() {
    try {
      await api.logout()
    } catch (error) {
      // An expired session or a logout from another tab may have ended it.
      if (error.status !== 403 || await api.currentUser()) throw error
    }
    setSession({ status: 'ready', user: null })
  }

  async function checkSession() {
    try {
      const user = await api.currentUser()
      setSession((current) => current === session ? { status: 'ready', user } : current)
    } catch {
      // Keep service failures distinguishable from an expired session.
    }
  }

  return (
    <AuthContext.Provider value={{ ...session, retry, login, logout, checkSession, register: api.register }}>
      {children}
    </AuthContext.Provider>
  )
}
