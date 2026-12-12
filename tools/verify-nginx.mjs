import assert from 'node:assert/strict'
import { randomUUID } from 'node:crypto'

const origin = 'http://localhost:8080'
const cookies = new Map()
const email = `apiwatch-nginx-smoke-${randomUUID()}@example.invalid`
const credentials = { email, password: `Smoke-${randomUUID()}!` }

async function request(path, status, options = {}) {
  const headers = new Headers(options.headers)
  if (cookies.size) {
    headers.set('Cookie', [...cookies].map(([key, value]) => `${key}=${value}`).join('; '))
  }
  const response = await fetch(new URL(path, origin), {
    ...options,
    headers,
    redirect: 'manual',
    signal: AbortSignal.timeout(10_000),
  })
  assert.equal(response.status, status, `${options.method ?? 'GET'} ${path}`)
  for (const cookie of response.headers.getSetCookie()) {
    const pair = cookie.split(';', 1)[0]
    const separator = pair.indexOf('=')
    const name = pair.slice(0, separator)
    const value = pair.slice(separator + 1)
    if (value) cookies.set(name, value)
    else cookies.delete(name)
  }
  return response
}

function assertCookie(response, name) {
  const cookie = response.headers.getSetCookie().find((value) => value.startsWith(`${name}=`))
  assert.ok(cookie && /;\s*HttpOnly(?:;|$)/i.test(cookie), `${name} is HttpOnly`)
  assert.ok(/;\s*SameSite=Lax(?:;|$)/i.test(cookie), `${name} uses SameSite=Lax`)
}

function post(path, status, { csrfToken, requestOrigin = origin, body } = {}) {
  const headers = { Origin: requestOrigin, Accept: 'application/json' }
  if (csrfToken) headers['X-CSRFToken'] = csrfToken
  if (body) headers['Content-Type'] = 'application/json'
  return request(`/api/auth${path}`, status, {
    method: 'POST',
    headers,
    body: JSON.stringify(body),
  })
}

const index = await (await request('/', 200)).text()
const jsAsset = index.match(/src="(\/assets\/[^"]+\.js)"/)?.[1]
const cssAsset = index.match(/href="(\/assets\/[^"]+\.css)"/)?.[1]
assert.ok(jsAsset && cssAsset, 'index references the Vite production JavaScript and CSS')
const js = await request(jsAsset, 200)
assert.match(js.headers.get('content-type'), /javascript/)
await js.arrayBuffer()
const css = await request(cssAsset, 200)
assert.match(css.headers.get('content-type'), /text\/css/)
await css.arrayBuffer()
await request('/assets/missing-smoke-asset.js', 404)
for (const path of ['/login', '/register', '/dashboard']) {
  assert.equal((await (await request(path, 200)).text()) === index, true, `${path} serves the SPA`)
}
const missingApi = await request('/api/unknown-smoke-route', 404)
assert.ok((await missingApi.text()) !== index, 'unknown API route bypasses SPA fallback')
const anonymous = await request('/api/auth/me', 403)
assert.match(anonymous.headers.get('content-type'), /application\/json/)
await anonymous.json()
console.log('Production shell, JavaScript, CSS, SPA routes, and API errors passed.')

const csrf = await request('/api/auth/csrf', 200)
assertCookie(csrf, 'csrftoken')
assert.match(csrf.headers.get('cache-control'), /no-store/)
const { csrfToken } = await csrf.json()
assert.ok(csrfToken, 'CSRF bootstrap returned a token')
await post('/register', 403, { body: credentials })
await post('/register', 403, {
  csrfToken,
  requestOrigin: 'https://untrusted.example',
  body: credentials,
})

// This disposable registration remains in the local development database.
console.log(`Registering local smoke account ${email}`)
const registration = await post('/register', 201, { csrfToken, body: credentials })
assert.ok((await registration.json()).email === email, 'registered the smoke account')
await request('/api/auth/me', 403)
const login = await post('/login', 200, { csrfToken, body: credentials })
assertCookie(login, 'sessionid')
assertCookie(login, 'csrftoken')
const session = await login.json()
assert.ok(session.user.email === email && session.csrfToken, 'login returned a user and CSRF token')
const profile = await request('/api/auth/me', 200)
assert.ok((await profile.json()).email === email, 'session authenticates profile requests')
await post('/logout', 403, { csrfToken })
await post('/logout', 204, { csrfToken: session.csrfToken })
await request('/api/auth/me', 403)
console.log('Registration, login, profile, CSRF rejection, cookie flags, and logout passed.')
