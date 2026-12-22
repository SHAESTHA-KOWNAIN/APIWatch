import assert from 'node:assert/strict'
import { after, afterEach, test } from 'node:test'
import { createElement } from 'react'
import { JSDOM } from 'jsdom'
import { createServer } from 'vite'
import { onlineManager } from '@tanstack/react-query'
import { defaults } from '../src/monitors/config.js'

const vite = await createServer({
  server: { middlewareMode: true, watch: null, ws: false }, appType: 'custom',
})
const { default: MonitorSession } = await vite.ssrLoadModule('/src/monitors/Monitors.jsx')
const { default: AuthProvider } = await vite.ssrLoadModule('/src/auth/AuthProvider.jsx')
const { AuthContext, useAuth } = await vite.ssrLoadModule('/src/auth/useAuth.js')
const { window } = new JSDOM('<!doctype html><body></body>')
Object.assign(globalThis, { window, document: window.document, HTMLElement: window.HTMLElement })
window.HTMLDialogElement.prototype.showModal = function () { this.setAttribute('open', '') }
window.HTMLDialogElement.prototype.close = function () { this.removeAttribute('open') }
const { act, cleanup, fireEvent, render, waitFor } = await import('@testing-library/react')
afterEach(cleanup)
after(async () => { window.close(); await vite.close() })
const button = (view, name) => view.getByRole('button', { name, exact: true })
const make = id => createElement(AuthContext.Provider, { value: { checkSession: async () => {} } },
  createElement(MonitorSession, { userId: id, key: id }))

test('dashboard shows loading, retries a failure, then isolates account caches', async t => {
  let request = 0
  let resolve
  t.mock.method(globalThis, 'fetch', async path => {
    if (path.endsWith('/incidents/')) return Response.json([])
    request++
    if (request === 1) return new Promise(done => { resolve = done })
    return Response.json(request === 2 ? [{ id: 2, name: 'First owner', is_active: false,
      current_status: 'UNKNOWN', url: 'https://8.8.8.8' }] : [])
  })
  const view = render(make(1))
  assert.ok(view.getByText('Loading monitors…'))
  await waitFor(() => assert.ok(resolve))
  resolve(Response.json({}, { status: 503 }))
  fireEvent.click(await view.findByRole('button', { name: 'Try again' }))
  await view.findByText('First owner')
  view.rerender(make(2))
  assert.equal(view.queryByText('First owner'), null)
  await view.findByText(/No monitors yet/)
  assert.equal(request, 3)
})

test('offline mutation fails immediately and reconnect does not replay it', async t => {
  const row = { ...defaults, id: 7, name: 'Health', is_active: true, current_status: 'UNKNOWN',
    url: 'https://user:secret@api.example/path?private=value#fragment', last_checked_at: 'invalid' }
  let attempts = 0
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    if (path.endsWith('/incidents/')) return Response.json([])
    if (path.endsWith('/csrf')) return Response.json({ csrfToken: 'fixture' })
    if (options.method === 'GET') return Response.json([row])
    attempts++
    throw new TypeError('Offline')
  })
  const view = render(make(8))
  await view.findByText('https://api.example/path')
  assert.doesNotMatch(view.container.textContent, /secret|private=|fragment|Invalid Date/)
  onlineManager.setOnline(false)
  try {
    fireEvent.click(button(view, 'Pause'))
    await view.findByRole('alert')
    assert.ok(button(view, 'Pause'))
    assert.equal(attempts, 1)
  } finally {
    onlineManager.setOnline(true)
  }
  assert.equal(attempts, 1)
})

test('late mutation completion stays in the old account cache', async t => {
  const row = { ...defaults, id: 7, name: 'First owner', is_active: true, current_status: 'UNKNOWN',
    url: 'https://8.8.8.8' }
  let owner = 1
  let finish
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    if (path.endsWith('/incidents/')) return Response.json([])
    if (path.endsWith('/csrf')) return Response.json({ csrfToken: 'fixture' })
    if (options.method === 'GET') return Response.json(owner === 1 ? [row] : [])
    return new Promise(resolve => { finish = resolve })
  })
  const view = render(make(1))
  await view.findByText('First owner')
  fireEvent.click(button(view, 'Pause'))
  await waitFor(() => assert.ok(finish))
  owner = 2
  view.rerender(make(2))
  await view.findByText(/No monitors yet/)
  await act(async () => finish(Response.json({ ...row, is_active: false })))
  assert.equal(view.queryByText('First owner'), null)
  assert.equal(view.queryByText('Monitor paused.'), null)
})

test('expired session during a monitor write removes the account dashboard', async t => {
  let expired = false
  let writes = 0
  const row = { ...defaults, id: 7, name: 'Private monitor', is_active: true, current_status: 'UNKNOWN',
    url: 'https://8.8.8.8' }
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    if (path.endsWith('/me')) return expired
      ? Response.json({ detail: 'Authentication credentials were not provided.' }, { status: 403 })
      : Response.json({ id: 1 })
    if (path.endsWith('/incidents/')) return Response.json([])
    if (path.endsWith('/csrf')) return Response.json({ csrfToken: 'fixture' })
    if (options.method === 'GET') return Response.json([row])
    writes++
    expired = true
    return Response.json({}, { status: 403 })
  })
  function SessionView() {
    const { user } = useAuth()
    return user ? createElement(MonitorSession, { userId: user.id, key: user.id }) : 'Signed out'
  }
  const view = render(createElement(AuthProvider, null, createElement(SessionView)))
  await view.findByText('Private monitor')
  fireEvent.click(button(view, 'Pause'))
  await view.findByText('Signed out')
  assert.equal(view.queryByText('Private monitor'), null)
  assert.equal(writes, 1)
})

test('create, failed edit, retry, pause, resume and confirmed deletion', async t => {
  let monitor
  let finishCreate
  let firstEdit = true
  const methods = []
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    const { method, body } = options
    if (path.endsWith('/incidents/')) return Response.json([])
    if (path.endsWith('/csrf')) return Response.json({ csrfToken: 'fixture' })
    methods.push([method, path])
    if (method === 'GET') return Response.json(path.endsWith('/3/') ? monitor : monitor ? [monitor] : [])
    if (method === 'DELETE') { monitor = null; return new Response(null, { status: 204 }) }
    if (path.endsWith('/pause') || path.endsWith('/resume')) {
      monitor = { ...monitor, is_active: path.endsWith('/resume') }
      return Response.json(monitor)
    }
    const payload = JSON.parse(body)
    if (method === 'POST') {
      assert.equal(payload.interval_minutes, 1)
      assert.equal(payload.timeout_seconds, 5)
      monitor = { ...defaults, ...payload, id: 3, is_active: true, http_method: 'GET', current_status: 'UNKNOWN' }
      return new Promise(resolve => { finishCreate = () => resolve(Response.json(monitor, { status: 201 })) })
    }
    assert.deepEqual(payload, { name: 'Edited' })
    if (firstEdit) {
      firstEdit = false
      return Response.json({ name: ['Name rejected.'], non_field_errors: ['Try another name.'] }, { status: 400 })
    }
    monitor = { ...monitor, ...payload }
    return Response.json(monitor)
  })
  const view = render(make(3))
  await view.findByText(/No monitors yet/)
  fireEvent.click(button(view, 'Create monitor'))
  // React's uncontrolled value tracker needs real input events under jsdom.
  fireEvent.change(view.getByLabelText('Name'), { target: { value: 'Health' } })
  fireEvent.change(view.getByLabelText('Destination URL'), { target: { value: 'https://8.8.8.8' } })
  fireEvent.click(button(view, '1 minute · 5s timeout · 2 retries'))
  const form = view.getByRole('form', { name: 'Create monitor' })
  fireEvent.submit(form)
  fireEvent.submit(form)
  await waitFor(() => assert.ok(finishCreate))
  assert.equal(methods.filter(([method]) => method === 'POST').length, 1)
  finishCreate()
  await view.findByText('Pending first check')
  fireEvent.click(button(view, 'Edit'))
  const name = await view.findByLabelText('Name')
  fireEvent.change(name, { target: { value: 'Edited' } })
  fireEvent.click(button(view, 'Save changes'))
  await view.findByText('Name rejected.')
  assert.ok(view.getByText('Try another name.'))
  assert.equal(name.value, 'Edited')
  fireEvent.click(button(view, 'Save changes'))
  await view.findByText('Monitor updated.')
  // A successful edit populated the detail cache. A new edit must consult
  // the backend before initializing the draft, even when there is cached data.
  monitor = { ...monitor, name: 'Edited elsewhere' }
  fireEvent.click(button(view, 'Edit'))
  const latest = await view.findByDisplayValue('Edited elsewhere')
  fireEvent.change(latest, { target: { value: 'Discard this' } })
  fireEvent.click(button(view, 'Cancel'))
  assert.equal(methods.filter(([method]) => method === 'PATCH').length, 2)
  fireEvent.click(button(view, 'Pause'))
  await view.findByText('Paused (last known: Unknown)')
  fireEvent.click(button(view, 'Resume'))
  await view.findByText('Pending first check')
  fireEvent.click(button(view, 'Delete'))
  fireEvent.click(button(view, 'Cancel'))
  assert.equal(methods.filter(([method]) => method === 'DELETE').length, 0)
  fireEvent.click(button(view, 'Delete'))
  assert.match(view.getByRole('dialog').textContent, /cannot be undone/)
  fireEvent.click(button(view, 'Delete monitor'))
  await view.findByText(/No monitors yet/)
  assert.equal(methods.filter(([method]) => method === 'DELETE').length, 1)
  assert.ok(methods.filter(([method, path]) => method === 'GET' && path === '/api/monitors/').length > 1)
})

const incident = { id: 17, monitor_name: 'Health', monitor_id: 7, status: 'OPEN',
  is_active: true, started_at: new Date().toISOString(), failed_run_count: 2, cause: 'HTTP 503' }
const target = { ...defaults, id: 7, name: 'Health', is_active: true, current_status: 'DOWN',
  last_checked_at: incident.started_at, url: 'https://8.8.8.8' }

test('history retries, switches scope, and clears private data on account change', async t => {
  let attempts = 0
  let owner = 1
  t.mock.method(globalThis, 'fetch', async path => {
    if (owner === 2) return Response.json([])
    if (path === '/api/monitors/') return Response.json([target])
    if (path === '/api/incidents/') {
      if (!attempts++) return Response.json({}, { status: 503 })
      return Response.json([incident])
    }
    assert.equal(path, '/api/monitors/7/incidents/')
    return Response.json([{ ...incident, status: 'RESOLVED', duration_seconds: 42, ended_at: incident.started_at }])
  })
  const view = render(make(1))
  fireEvent.click(await view.findByText('Retry history'))
  await view.findByText('HTTP 503')
  fireEvent.change(view.getByRole('combobox'), { target: { value: '7' } })
  await view.findByText('42 s')
  assert.ok(view.getByText('Resolved'))
  owner = 2
  view.rerender(make(2))
  assert.equal(view.queryByText('HTTP 503'), null)
  await view.findByText('No incidents recorded.')
})

test('history refreshes after pause, resume and permanent deletion', async t => {
  let active = true
  let deleted = false
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    if (path.endsWith('/csrf')) return Response.json({ csrfToken: 'fixture' })
    if (options.method === 'DELETE') { deleted = true; return new Response(null, { status: 204 }) }
    if (deleted) return Response.json([])
    if (path.endsWith('/incidents/')) return Response.json([{ ...incident, is_active: active }])
    if (options.method === 'POST') active = path.endsWith('/resume')
    const row = { ...target, is_active: active }
    return Response.json(options.method === 'GET' ? [row] : row)
  })
  const view = render(make(1))
  await view.findByText('Open')
  fireEvent.click(button(view, 'Pause'))
  await view.findByText('Open, monitoring paused')
  fireEvent.click(button(view, 'Resume'))
  await view.findByText('Open')
  fireEvent.click(button(view, 'Delete'))
  fireEvent.click(button(view, 'Delete monitor'))
  await view.findByText('No incidents recorded.')
  assert.equal(view.queryByText('HTTP 503'), null)
})
