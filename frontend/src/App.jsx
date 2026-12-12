import { BrowserRouter, Link, Navigate, Route, Routes } from 'react-router'
import AuthProvider from './auth/AuthProvider.jsx'
import SessionRoutes from './auth/SessionRoutes.jsx'
import { Layout, Panel } from './components/Layout.jsx'
import AuthPage from './pages/AuthPage.jsx'
import Dashboard from './pages/Dashboard.jsx'

export default function App() {
  return (
    <BrowserRouter>
      <AuthProvider>
        <Routes>
          <Route element={<Layout />}>
            <Route index element={<Navigate to="/dashboard" replace />} />
            <Route element={<SessionRoutes guestOnly />}>
              <Route path="login" element={<AuthPage key="login" />} />
              <Route path="register" element={<AuthPage key="register" registration />} />
            </Route>
            <Route element={<SessionRoutes />}>
              <Route path="dashboard" element={<Dashboard />} />
            </Route>
            <Route path="*" element={
              <Panel title="Page not found">
                <p>The page you requested doesn’t exist.</p>
                <Link to="/">Back to APIWatch</Link>
              </Panel>
            } />
          </Route>
        </Routes>
      </AuthProvider>
    </BrowserRouter>
  )
}
