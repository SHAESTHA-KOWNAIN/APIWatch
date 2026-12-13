import { useRef, useState } from 'react'
import { budget, defaults, errorsFor, fields, prepare, presets } from './config.js'

export default function MonitorForm({ original, onSave, onCancel }) {
  const [values, setValues] = useState(original ?? defaults)
  const [initial] = useState(original)
  const [errors, setErrors] = useState({})
  const [pending, setPending] = useState(false)
  const inFlight = useRef(false)
  const result = budget(values)

  async function submit(event) {
    event.preventDefault()
    if (inFlight.current) return
    const { errors, payload } = prepare(values, initial)
    setErrors(errors)
    if (Object.keys(errors).length) return
    inFlight.current = true
    setPending(true)
    try {
      await onSave(payload)
    } catch (error) {
      setErrors(errorsFor(error))
    } finally {
      inFlight.current = false
      setPending(false)
    }
  }

  return (
    <form onSubmit={submit} noValidate aria-label={original ? 'Edit monitor' : 'Create monitor'}>
      <fieldset disabled={pending}>
        <legend>HTTP method · GET</legend>
        <div className="monitor-actions">
          {presets.map((preset) => (
            <button key={preset.timeout_seconds} type="button" className="secondary-button"
              onClick={() => setValues((current) => ({ ...current, ...preset }))}>
              1 minute · {preset.timeout_seconds}s timeout · {preset.retry_count} {preset.retry_count === 1 ? 'retry' : 'retries'}
            </button>
          ))}
        </div>
        <div className="monitor-fields">
          {fields.map(([key, label, options]) => {
            const props = {
              id: `monitor-${key}`, value: values[key], required: true,
              'aria-invalid': Boolean(errors[key]),
              'aria-describedby': errors[key] ? `error-${key}` : undefined,
              onChange: (event) => setValues({ ...values, [key]: event.target.value }),
            }
            return (
              <div className="field" key={key}>
                <label htmlFor={props.id}>{label}</label>
                {key === 'interval_minutes' ? (
                  <select {...props}>{[1, 5, 10].map(n => <option key={n}>{n}</option>)}</select>
                ) : <input type={options.min === undefined ? 'text' : 'number'} {...options} {...props} />}
                {errors[key] && <p className="form-errors" id={`error-${key}`}>{errors[key]}</p>}
              </div>
            )
          })}
        </div>
        <div className="notice" role="status">
          <p>{result ? `${result.required}s required of ${result.available}s available · ${result.remaining < 0
            ? `Over budget by ${-result.remaining}s` : `Valid · ${result.remaining}s remaining`}`
            : 'Enter valid interval, timeout, retry count and retry delay to calculate the budget.'}</p>
          <p>The budget includes attempts, retry delays and 30 seconds of lease overhead.</p>
        </div>
        {errors.non_field_errors && <p role="alert" className="form-errors">{errors.non_field_errors}</p>}
        {Object.keys(errors).some(key => key !== 'non_field_errors') &&
          <p role="alert" className="form-errors">Review the highlighted fields.</p>}
        <div className="monitor-actions">
          <button type="submit">{pending ? 'Saving…' : original ? 'Save changes' : 'Create monitor'}</button>
          <button type="button" className="secondary-button" onClick={onCancel}>Cancel</button>
        </div>
      </fieldset>
    </form>
  )
}
