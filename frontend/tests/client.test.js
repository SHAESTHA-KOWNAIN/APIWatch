import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createApiClient } from '../src/api/client.js'

const user = { id: 1, email: 'tester@example.com' }
const credentials = { email: user.email, password: 'test-password' }
const anonymous = { detail: 'Authentication credentials were not provided.' }

function mockApi(t, steps) {
  const expected = [...steps]
  const fetch = t.mock.method(globalThis, 'fetch', async () => {
    const step = steps.shift()
    if (!step) throw new Error('Unexpected API request')
    if (step.networkError) throw new TypeError('offline')
    if (step.status === 204) return new Response(null, { status: 204 })
    if (step.html) return new Response('<html>Forbidden</html>', { status: step.status })
    return Response.json(step.data, { status: step.status ?? 200 })
  })
  t.after(() => {
    assert.equal(fetch.mock.callCount(), expected.length)
    for (const [index, step] of expected.entries()) {
      const [path, options] = fetch.mock.calls[index].arguments
      assert.equal(path, `/api/auth/${step.path}`)
      assert.equal(options.method, step.method ?? 'GET')
      assert.equal(options.credentials, 'same-origin')
      assert.equal(options.mode, 'same-origin')
      assert.equal(options.cache, 'no-store')
      assert.equal(options.redirect, 'error')
      assert.equal(options.headers['X-CSRFToken'], step.token)
      const body = ['register', 'login'].includes(step.path) ? JSON.stringify(credentials) : undefined
      assert.equal(options.body, body)
    }
  })
  return createApiClient()
}

test('registration bootstraps CSRF and leaves the session anonymous', async (t) => {
  const client = mockApi(t, [
    { path: 'csrf', data: { csrfToken: 'initial' } },
    { path: 'register', method: 'POST', token: 'initial', status: 201, data: user },
    { path: 'me', status: 403, data: anonymous },
  ])

  assert.deepEqual(await client.register(credentials), user)
  assert.equal(await client.currentUser(), null)
})

test('logout sends the rotated token and the next mutation bootstraps again', async (t) => {
  const client = mockApi(t, [
    { path: 'csrf', data: { csrfToken: 'initial' } },
    { path: 'login', method: 'POST', token: 'initial', data: { user, csrfToken: 'rotated' } },
    { path: 'me', data: user },
    { path: 'logout', method: 'POST', token: 'rotated', status: 204 },
    { path: 'csrf', data: { csrfToken: 'fresh' } },
    { path: 'login', method: 'POST', token: 'fresh', data: { user, csrfToken: 'second-login' } },
  ])

  assert.deepEqual(await client.login(credentials), user)
  assert.deepEqual(await client.currentUser(), user)
  await client.logout()
  assert.deepEqual(await client.login(credentials), user)
})

test('a stale CSRF token is cleared without silently replaying the mutation', async (t) => {
  const client = mockApi(t, [
    { path: 'csrf', data: { csrfToken: 'stale' } },
    { path: 'login', method: 'POST', token: 'stale', status: 403, html: true },
    { path: 'csrf', data: { csrfToken: 'fresh' } },
    { path: 'login', method: 'POST', token: 'fresh', data: { user, csrfToken: 'rotated' } },
  ])

  await assert.rejects(client.login(credentials), { status: 403 })
  assert.deepEqual(await client.login(credentials), user)
})

test('field and non-field validation errors survive transport', async (t) => {
  const data = { password: ['This password is too common.'], non_field_errors: ['Review your details.'] }
  const client = mockApi(t, [
    { path: 'csrf', data: { csrfToken: 'initial' } },
    { path: 'register', method: 'POST', token: 'initial', status: 400, data },
  ])

  await assert.rejects(client.register(credentials), { status: 400, data })
})

test('session restoration distinguishes service failures from anonymous sessions', async (t) => {
  const client = mockApi(t, [
    { path: 'me', networkError: true },
    { path: 'me', status: 403, html: true },
    { path: 'me', data: user },
  ])

  await assert.rejects(client.currentUser(), { status: 0 })
  await assert.rejects(client.currentUser(), { status: 403 })
  assert.deepEqual(await client.currentUser(), user)
})

test('a failed CSRF bootstrap cannot send an unsafe request', async (t) => {
  const client = mockApi(t, [
    { path: 'csrf', data: {} },
    { path: 'csrf', data: { csrfToken: 'fresh' } },
    { path: 'register', method: 'POST', token: 'fresh', status: 201, data: user },
  ])

  await assert.rejects(client.register(credentials), { status: 0 })
  assert.deepEqual(await client.register(credentials), user)
})
