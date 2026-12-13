import assert from 'node:assert/strict'
import { test } from 'node:test'
import { budget, defaults, errorsFor, monitorState, prepare, presets } from '../src/monitors/config.js'
import { createApiClient } from '../src/api/client.js'

for (const [interval, retries, delay, required, remaining] of [
  [5, 2, 5, 70, 230], [1, 1, 5, 55, 5], [1, 2, 5, 70, -10],
  [1, 1, 10, 60, 0], [1, 1, 11, 61, -1],
]) {
  test(`budget ${interval}/${retries}/${delay}`, () => {
    const values = { ...defaults, interval_minutes: interval, retry_count: retries, retry_delay_seconds: delay }
    assert.deepEqual(budget(values), { required, available: interval * 60, remaining })
    assert.equal(Boolean(prepare(values).errors.non_field_errors), remaining < 0)
  })
}

test('invalid numerics suppress budget; presets preserve unrelated inputs', () => {
  for (const invalid of ['', '1.5', '-1', '31']) assert.equal(budget({ ...defaults, timeout_seconds: invalid }), null)
  for (const preset of presets) {
    assert.deepEqual(Object.keys(preset).sort(), ['interval_minutes', 'retry_count', 'retry_delay_seconds', 'timeout_seconds'])
    assert.equal(budget({ ...defaults, ...preset }).required, 55)
  }
})

test('patch contains only changed writable values as integers', () => {
  const old = { ...defaults, name: 'Health', url: 'https://8.8.8.8', config_version: 7 }
  assert.deepEqual(prepare({ ...old, timeout_seconds: '11', config_version: 9 }, old), {
    errors: {}, payload: { timeout_seconds: 11 },
  })
})

test('URL and status validation do not return submitted secrets', () => {
  for (const url of ['', 'ftp://example.org', 'https:///x', 'https://u:secret@example.org', 'https://[']) {
    const { errors } = prepare({ ...defaults, url, expected_status_codes: '400-200' })
    assert.ok(errors.url && errors.expected_status_codes)
    assert.ok(!JSON.stringify(errors).includes('secret'))
  }
  assert.deepEqual(errorsFor({ status: 400, data: { url: ['Blocked.'], non_field_errors: ['Maximums'] } }),
    { url: 'Blocked.', non_field_errors: 'Maximums' })
})

test('monitor state uses confirmed health and the three-interval boundary', () => {
  const monitor = { is_active: true, current_status: 'UP', interval_minutes: 1, last_checked_at: new Date(0).toISOString() }
  assert.equal(monitorState(monitor, 180000), 'Operational')
  assert.equal(monitorState(monitor, 180001), 'Unverified (last known: Operational)')
  assert.equal(monitorState({ ...monitor, current_status: 'DOWN' }, 0), 'Down')
  assert.equal(monitorState({ ...monitor, is_active: false }, 0), 'Paused (last known: Operational)')
  assert.equal(monitorState({ ...monitor, current_status: 'UNKNOWN', last_checked_at: null }), 'Pending first check')
  assert.equal(monitorState({ ...monitor, last_checked_at: null }), 'Unverified (last known: Operational)')
})

test('monitor endpoints, JSON integers and CSRF reuse', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', async path =>
    Response.json(path.endsWith('/csrf') ? { csrfToken: 'fixture' } : {}))
  const api = createApiClient().monitors
  await api.list()
  await api.detail(12)
  await api.create({ interval_minutes: 5 })
  await api.edit(12, { retry_count: 1 })
  await api.pause(12)
  await api.resume(12)
  await api.remove(12)
  const requests = fetch.mock.calls.map(call => call.arguments)
  assert.deepEqual(requests.map(([path, opts]) => [opts.method, path]), [
    ['GET', '/api/monitors/'], ['GET', '/api/monitors/12/'], ['GET', '/api/auth/csrf'],
    ['POST', '/api/monitors/'], ['PATCH', '/api/monitors/12/'], ['POST', '/api/monitors/12/pause'],
    ['POST', '/api/monitors/12/resume'], ['DELETE', '/api/monitors/12/'],
  ])
  for (const [, options] of requests.slice(3)) {
    assert.equal(options.headers['X-CSRFToken'], 'fixture')
    assert.equal(options.credentials, 'same-origin')
  }
  assert.equal(requests[3][1].body, '{"interval_minutes":5}')
  assert.equal(requests[4][1].body, '{"retry_count":1}')
})
