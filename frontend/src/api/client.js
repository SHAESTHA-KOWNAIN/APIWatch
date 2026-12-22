export class ApiError extends Error {
  constructor(status, data, message) {
    super(message)
    this.status = status
    this.data = data
  }
}

export function createApiClient() {
  let csrfToken
  let csrfBootstrap

  async function send(path, method, body, token) {
    const headers = { Accept: 'application/json' }
    if (body !== undefined) headers['Content-Type'] = 'application/json'
    if (token) headers['X-CSRFToken'] = token

    let response
    let data
    try {
      response = await fetch(`/api${path}`, {
        method,
        headers,
        body: JSON.stringify(body),
        credentials: 'same-origin',
        mode: 'same-origin',
        redirect: 'error',
        cache: 'no-store',
        signal: AbortSignal.timeout(10_000),
      })

      if (response.headers.get('content-type')?.includes('application/json')) {
        data = await response.json()
      }
    } catch {
      throw new ApiError(0, null, 'Could not reach APIWatch. Check your connection and try again.')
    }

    if (!response.ok) {
      throw new ApiError(response.status, data, 'The request failed. Please try again.')
    }
    if (response.status === 204) return null
    if (!data || typeof data !== 'object') {
      throw new ApiError(0, null, 'APIWatch returned an unexpected response. Please try again.')
    }
    return data
  }

  function updateCsrfToken(token) {
    if (typeof token !== 'string' || !token) {
      throw new ApiError(0, null, 'Could not verify request security. Please try again.')
    }
    csrfToken = token
    return token
  }

  async function getCsrfToken() {
    if (csrfToken) return csrfToken
    csrfBootstrap ??= send('/auth/csrf', 'GET')
      .then((data) => updateCsrfToken(data.csrfToken))
      .finally(() => {
        csrfBootstrap = undefined
      })
    return csrfBootstrap
  }

  async function mutate(path, method, body) {
    const token = await getCsrfToken()
    try {
      return await send(path, method, body, token)
    } catch (error) {
      // A different tab can rotate the cookie. Refresh on the next submission.
      if (error.status === 403 && csrfToken === token) csrfToken = undefined
      throw error
    }
  }

  const post = (path, body) => mutate(path, 'POST', body)
  const detail = (id) => `/monitors/${id}/`

  return {
    incidents: id => send(id ? detail(id) + 'incidents/' : '/incidents/', 'GET'),
    monitors: {
      list: () => send('/monitors/', 'GET'),
      detail: (id) => send(detail(id), 'GET'),
      create: (data) => post('/monitors/', data),
      edit: (id, data) => mutate(detail(id), 'PATCH', data),
      remove: (id) => mutate(detail(id), 'DELETE'),
      pause: (id) => post(detail(id) + 'pause'),
      resume: (id) => post(detail(id) + 'resume'),
    },
    register: (credentials) => post('/auth/register', credentials),
    async login(credentials) {
      const data = await post('/auth/login', credentials)
      updateCsrfToken(data.csrfToken)
      return data.user
    },
    async currentUser() {
      try {
        return await send('/auth/me', 'GET')
      } catch (error) {
        // DRF SessionAuthentication returns a JSON 403 for an anonymous user.
        if (error.status === 403 && error.data?.detail === 'Authentication credentials were not provided.') {
          return null
        }
        throw error
      }
    },
    async logout() {
      await post('/auth/logout')
      csrfToken = undefined
    },
  }
}

export const api = createApiClient()
