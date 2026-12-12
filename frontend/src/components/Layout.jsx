import { Link, Outlet } from 'react-router'

export function Layout() {
  return (
    <>
      <header className="site-header">
        <div className="page-width">
          <Link to="/" className="brand">APIWatch</Link>
        </div>
      </header>
      <main className="page-width main-content">
        <Outlet />
      </main>
    </>
  )
}

export function Panel({ title, children }) {
  return (
    <section className="panel narrow-panel" aria-labelledby="page-title">
      <h1 id="page-title">{title}</h1>
      {children}
    </section>
  )
}
