// Local-only Batch B acceptance. Creates two disposable users and deletes the test monitor.
import assert from 'node:assert/strict'
import { randomUUID } from 'node:crypto'

const origin = 'http://localhost:8080'
const root = '/api/monitors/'

async function session() {
  const cookies = new Map()
  let csrf
  async function request(method, path, status, data, omitToken = false) {
    const headers = {
      Origin: origin,
      Cookie: [...cookies].map(([k, v]) => `${k}=${v}`).join('; '),
    }
    if (csrf && !omitToken) headers['X-CSRFToken'] = csrf
    if (data) headers['Content-Type'] = 'application/json'
    const response = await fetch(origin + path, {
      method, headers, body: JSON.stringify(data), redirect: 'manual',
      signal: AbortSignal.timeout(10000),
    })
    console.log(method, path, response.status)
    assert.equal(response.status, status)
    for (const cookie of response.headers.getSetCookie()) {
      const [name, value] = cookie.split(';')[0].split('=')
      if (value) cookies.set(name, value)
      else cookies.delete(name)
    }
    return status === 204 ? null : response.json()
  }

  const credentials = { email: `monitor-test-${randomUUID()}@example.invalid`, password: randomUUID() }
  csrf = (await request('GET', '/api/auth/csrf', 200)).csrfToken
  await request('POST', '/api/auth/register', 201, credentials)
  csrf = (await request('POST', '/api/auth/login', 200, credentials)).csrfToken
  return request
}

async function checkMonitor(owner, other) {
  const payload = { name: `Acceptance-${randomUUID()}`, url: 'https://8.8.8.8/health' }
  await owner('POST', root, 403, payload, true)
  const created = await owner('POST', root, 201, payload)
  assert.ok(Number.isSafeInteger(created.id) && created.id > 0 && created.name === payload.name)
  const path = root + created.id + '/'
  try {
    assert.equal(created.config_version, 1)
    assert.equal(created.current_status, 'UNKNOWN')
    assert.deepEqual(await owner('GET', root, 200), [created])
    assert.deepEqual(await owner('GET', path, 200), created)
    assert.deepEqual(await other('GET', root, 200), [])
    for (const verb of ['GET', 'PATCH', 'DELETE']) {
      await other(verb, path, 404, verb === 'PATCH' ? { name: 'Forbidden' } : undefined)
    }
    for (const action of ['pause', 'resume']) await other('POST', path + action, 404)
    const patch = { timeout_seconds: 11, max_redirects: 2 }
    const edited = await owner('PATCH', path, 200, patch)
    assert.equal(edited.config_version, 2)
    assert.equal(edited.timeout_seconds, patch.timeout_seconds)
    assert.equal(edited.max_redirects, patch.max_redirects)
    assert.deepEqual(await owner('PATCH', path, 200, patch), edited)
    const budget = await owner('PATCH', path, 400, { interval_minutes: 1 })
    assert.ok(budget.non_field_errors?.length)
    const blocked = await owner('PATCH', path, 400, { url: 'http://127.0.0.1/' })
    assert.ok(blocked.url?.length)
    assert.deepEqual(await owner('GET', path, 200), edited)
    const paused = await owner('POST', path + 'pause', 200)
    assert.equal(paused.is_active, false)
    assert.equal(paused.next_check_at, edited.next_check_at)
    const resumed = await owner('POST', path + 'resume', 200)
    assert.equal(resumed.is_active, true)
    assert.equal(resumed.config_version, 2)
    assert.ok(Date.parse(resumed.next_check_at) > Date.parse(edited.next_check_at))
  } finally {
    await owner('DELETE', path, 204)
  }
  await owner('GET', path, 404)
}

async function verify() {
  const sessions = []
  try {
    sessions.push(await session())
    sessions.push(await session())
    await checkMonitor(...sessions)
  } finally {
    const results = await Promise.allSettled(sessions.map(async request => {
      await request('POST', '/api/auth/logout', 204)
      await request('GET', root, 403)
    }))
    assert.ok(results.every(result => result.status === 'fulfilled'), 'Session cleanup failed')
  }
}

try {
  await verify()
  console.log('Monitor acceptance passed. Two disposable users remain in the local database.')
} catch {
  // Do not print assertion diffs or raw authentication response bodies.
  console.error('Monitor check failed. Inspect the request statuses above and local server logs.')
  process.exitCode = 1
}
