export const fields = [
  ['name', 'Name', { maxLength: 120 }],
  ['url', 'Destination URL', { type: 'url' }],
  ['interval_minutes', 'Check interval (minutes)'],
  ['timeout_seconds', 'Timeout (seconds)', { min: 1, max: 30 }],
  ['expected_status_codes', 'Expected status codes', { maxLength: 100 }],
  ['max_redirects', 'Maximum redirects', { min: 0, max: 10 }],
  ['retry_count', 'Retry count', { min: 0, max: 5 }],
  ['retry_delay_seconds', 'Retry delay (seconds)', { min: 1, max: 60 }],
]
export const defaults = {
  name: '', url: '', interval_minutes: 5, timeout_seconds: 10,
  expected_status_codes: '200-299', max_redirects: 5, retry_count: 2, retry_delay_seconds: 5,
}
export const presets = [10, 5].map((timeout, index) => ({
  interval_minutes: 1, timeout_seconds: timeout, retry_count: index + 1, retry_delay_seconds: 5,
}))

function readNumber(value) {
  return /^\d+$/.test(String(value)) ? Number(value) : NaN
}

function validNumber(key, value, limits) {
  return key === 'interval_minutes' ? [1, 5, 10].includes(value) :
    Number.isInteger(value) && value >= limits.min && value <= limits.max
}

export function budget(values) {
  const keys = ['interval_minutes', 'timeout_seconds', 'retry_count', 'retry_delay_seconds']
  const numbers = keys.map(key => readNumber(values[key]))
  if (keys.some((key, i) => !validNumber(key, numbers[i], fields.find(([name]) => name === key)[2]))) {
    return null
  }
  const [interval, timeout, retries, delay] = numbers
  const required = (retries + 1) * timeout + retries * delay + 30
  const available = interval * 60
  return { required, available, remaining: available - required }
}

export function prepare(values, original) {
  const errors = {}
  const payload = {}
  for (const [key, , options] of fields) {
    if (key === 'name' || key === 'url' || key === 'expected_status_codes') {
      payload[key] = key === 'name' ? values[key].trim() : values[key]
    } else {
      const number = readNumber(values[key])
      if (!validNumber(key, number, options)) {
        errors[key] = key === 'interval_minutes' ? 'Choose 1, 5 or 10 minutes.' :
          `Enter an integer from ${options.min} to ${options.max}.`
      }
      payload[key] = number
    }
  }
  if (!payload.name || payload.name.length > 120) errors.name = 'Enter a name of up to 120 characters.'
  try {
    const url = new URL(payload.url)
    if (!/^https?:\/\/[^/?#]+/i.test(payload.url) || !url.hostname ||
        url.username || url.password || /[\s\\]/.test(payload.url) ||
        payload.url.split(/[/?#]/)[2].includes('@')) throw new Error()
  } catch {
    errors.url = 'Enter a complete HTTP or HTTPS URL without credentials.'
  }
  const codes = /^([1-5][0-9]{2})(?:-([1-5][0-9]{2}))?$/.exec(payload.expected_status_codes)
  if (!codes || codes[0] !== payload.expected_status_codes || (codes[2] && codes[1] > codes[2])) {
    errors.expected_status_codes = 'Enter one code or an inclusive range within 100–599.'
  }
  const result = budget(values)
  if (result && result.remaining < 0) errors.non_field_errors = 'Reduce execution time or choose a longer interval.'
  if (original) for (const key of Object.keys(payload)) {
    if (payload[key] === original[key]) delete payload[key]
  }
  return { errors, payload }
}

export function destinationLabel(value) {
  try {
    const { protocol, host, pathname } = new URL(value)
    if (protocol === 'http:' || protocol === 'https:') return `${protocol}//${host}${pathname}`
  } catch {
    // Stored data may predate the current validation policy.
  }
  return 'Destination unavailable'
}

export function monitorState(monitor, now = Date.now()) {
  const known = { UP: 'Operational', DOWN: 'Down' }[monitor.current_status] || 'Unknown'
  if (!monitor.is_active) return `Paused (last known: ${known})`
  if (monitor.current_status === 'UNKNOWN') return 'Pending first check'
  const checked = Date.parse(monitor.last_checked_at)
  if (!Number.isFinite(checked) || now - checked > monitor.interval_minutes * 180_000) {
    return `Unverified (last known: ${known})`
  }
  return known
}

export function errorsFor(error) {
  if (error.status === 400) {
    const errors = {}
    for (const [key] of [...fields, ['non_field_errors']]) {
      const messages = error.data?.[key]
      if (Array.isArray(messages)) errors[key] = messages.join(' ')
    }
    if (Object.keys(errors).length) return errors
  }
  const message = error.status === 404 ? 'This monitor no longer exists.' :
    error.status === 403 ? 'Session or request verification failed. Sign in again if your session expired.' :
    'Could not complete the request. Check your connection and try again.'
  return { non_field_errors: message }
}
