import { useEffect, useRef, useState } from 'react'
import { QueryClient, QueryClientProvider, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '../api/client.js'
import { useAuth } from '../auth/useAuth.js'
import { destinationLabel, errorsFor, monitorState } from './config.js'
import MonitorForm from './MonitorForm.jsx'

const polling = { refetchInterval: 15_000, refetchIntervalInBackground: false }

export default function MonitorSession({ userId }) {
  const [client] = useState(() => new QueryClient({
    // Let fetch fail immediately when offline instead of queueing an unsafe
    // operation to be resumed on reconnect.
    defaultOptions: { queries: { retry: false }, mutations: { retry: false, networkMode: 'always' } },
  }))
  return <QueryClientProvider client={client}><Monitors userId={userId} /></QueryClientProvider>
}

function DeleteDialog({ monitor, pending, error, onCancel, onDelete }) {
  const dialog = useRef(null)
  useEffect(() => {
    const element = dialog.current
    element.showModal()
    return () => element.close()
  }, [])
  return (
    <dialog ref={dialog} aria-labelledby="delete-title" aria-describedby="delete-warning"
      onCancel={(event) => { event.preventDefault(); if (!pending) onCancel() }}>
      <h2 id="delete-title">Delete {monitor.name}?</h2>
      <p id="delete-warning">Deleting this monitor is permanent. All monitoring history, incidents, alert logs and rollups will be permanently deleted. This action cannot be undone.</p>
      {error && <p className="form-errors" role="alert">{error}</p>}
      <div className="monitor-actions">
        <button type="button" autoFocus className="secondary-button" disabled={pending} onClick={onCancel}>Cancel</button>
        <button type="button" className="danger-button" disabled={pending} onClick={onDelete}>
          {pending ? 'Deleting…' : 'Delete monitor'}
        </button>
      </div>
    </dialog>
  )
}

function timestamp(value, fallback) {
  const date = new Date(value)
  return value && Number.isFinite(date.getTime()) ? <time dateTime={value}>{date.toLocaleString()}</time> : fallback
}

function Monitors({ userId }) {
  const client = useQueryClient()
  const { checkSession } = useAuth()
  const listKey = ['monitors', userId]
  const [editor, setEditor] = useState(null)
  const [deleting, setDeleting] = useState(null)
  const [message, setMessage] = useState('')
  const [actionError, setActionError] = useState('')
  const lock = useRef(false)
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [])

  async function checked(request) {
    try {
      return await request()
    } catch (error) {
      if (error.status === 403) await checkSession()
      throw error
    }
  }
  const list = useQuery({ queryKey: listKey, queryFn: () => checked(api.monitors.list), ...polling })
  const [filter, setFilter] = useState('')
  const selected = list.data?.find(item => String(item.id) === filter)?.id
  const incidentKey = ['incidents', userId]
  const history = useQuery({
    queryKey: [...incidentKey, selected ?? 'all'],
    queryFn: () => checked(() => api.incidents(selected)),
    enabled: list.isSuccess && !editor,
    ...polling,
  })
  const detailKey = [...listKey, editor?.id]
  const detail = useQuery({
    queryKey: detailKey, enabled: Boolean(editor?.id),
    queryFn: () => checked(() => api.monitors.detail(editor.id)),
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  })
  const mutation = useMutation({ mutationFn: ({ action, args }) => checked(() => api.monitors[action](...args)) })

  async function run(action, args, success) {
    if (lock.current) return false
    lock.current = true
    setActionError('')
    setMessage('')
    try {
      const monitor = await mutation.mutateAsync({ action, args })
      const id = monitor?.id ?? args[0]
      client.setQueryData(listKey, (previous) => {
        if (!previous) return previous
        if (action === 'create') return [...previous.filter(item => item.id !== id), monitor].sort((a, b) => a.id - b.id)
        if (action === 'remove') return previous.filter(item => item.id !== id)
        return previous.map(item => item.id === id ? monitor : item)
      })
      if (monitor) client.setQueryData([...listKey, id], monitor)
      else client.removeQueries({ queryKey: [...listKey, id], exact: true })
      void client.invalidateQueries({ queryKey: listKey, exact: true })
      if (action === 'remove') {
        if (selected === id) setFilter('')
        client.removeQueries({ queryKey: [...incidentKey, id] })
        client.setQueryData([...incidentKey, 'all'], rows => rows?.filter(row => row.monitor_id !== id))
      }
      void client.invalidateQueries({ queryKey: incidentKey })
      setMessage(success)
      return true
    } finally {
      lock.current = false
    }
  }

  async function action(action, id, success) {
    try {
      if (await run(action, [id], success) && action === 'remove') setDeleting(null)
    } catch (error) {
      setActionError(errorsFor(error).non_field_errors ?? 'The monitor action failed.')
    }
  }

  return (
    <>
    <section className="panel" aria-labelledby="monitors-title">
      <div className="dashboard-heading">
        <h2 id="monitors-title">Monitors</h2>
        {!editor && <button type="button" disabled={mutation.isPending} onClick={() => setEditor({})}>Create monitor</button>}
      </div>
      {list.isSuccess && !editor && <p>{list.data.length} total · {list.data.filter(m => !m.is_active).length} paused · {list.data.filter(m => monitorState(m, now) === 'Down').length} down · Refreshes every 15 seconds</p>}
      {message && <p className="notice" role="status">{message}</p>}
      {actionError && !deleting && <p className="form-errors" role="alert">{actionError}</p>}
      {editor ? (
        <>
          <h2>{editor.id ? 'Edit monitor' : 'Create monitor'}</h2>
          {editor.id && detail.isFetching && !detail.data && <p role="status">Loading monitor…</p>}
          {editor.id && detail.isError && <div className="monitor-actions">
            <p role="alert">{errorsFor(detail.error).non_field_errors}</p>
            {detail.error.status !== 404 && <button onClick={() => detail.refetch()}>Try again</button>}
            <button className="secondary-button" onClick={() => setEditor(null)}>Back to monitors</button>
          </div>}
          {(!editor.id || (detail.data && !detail.isError)) && <MonitorForm key={editor.id ?? 'create'}
            original={editor.id ? detail.data : undefined} onCancel={() => setEditor(null)}
            onSave={async (payload) => {
              if (editor.id && !Object.keys(payload).length) { setEditor(null); return }
              const saved = await run(editor.id ? 'edit' : 'create',
                editor.id ? [editor.id, payload] : [payload], editor.id ? 'Monitor updated.' : 'Monitor created.')
              if (saved) setEditor(null)
            }} />}
        </>
      ) : list.isPending ? <p role="status">Loading monitors…</p> :
        list.isError ? <div className="monitor-actions">
          <p className="form-errors" role="alert">{errorsFor(list.error).non_field_errors}</p>
          <button type="button" onClick={() => list.refetch()}>Try again</button>
        </div> : list.data.length === 0 ? <p>No monitors yet. Create a monitor to get started.</p> :
          <ul className="monitor-list">{list.data.map(monitor => (
            <li key={monitor.id} className="monitor-card">
              <h3>{monitor.name}</h3>
              <p className="monitor-url">{destinationLabel(monitor.url)}</p>
              <dl>
                <div><dt>Method and interval</dt><dd>{monitor.http_method} · Every {monitor.interval_minutes} min</dd></div>
                <div><dt>State</dt><dd>{monitorState(monitor, now)}</dd></div>
                <div><dt>Last checked</dt><dd>{timestamp(monitor.last_checked_at, 'Never')}</dd></div>
                {monitor.is_active && <div><dt>Next scheduled check</dt><dd>{timestamp(monitor.next_check_at, 'Unscheduled')}</dd></div>}
              </dl>
              <div className="monitor-actions" aria-label={`Actions for ${monitor.name}`} role="group">
                <button className="secondary-button" disabled={mutation.isPending} onClick={() => {
                  client.removeQueries({ queryKey: [...listKey, monitor.id], exact: true })
                  setEditor({ id: monitor.id })
                }}>Edit</button>
                <button className="secondary-button" disabled={mutation.isPending} onClick={() => action(
                  monitor.is_active ? 'pause' : 'resume', monitor.id, monitor.is_active ? 'Monitor paused.' : 'Monitor resumed.',
                )}>{monitor.is_active ? 'Pause' : 'Resume'}</button>
                <button className="secondary-button" disabled={mutation.isPending}
                  onClick={() => { setActionError(''); setDeleting(monitor) }}>Delete</button>
              </div>
            </li>
          ))}</ul>}
      {deleting && <DeleteDialog monitor={deleting} pending={mutation.isPending} error={actionError}
        onCancel={() => setDeleting(null)} onDelete={() => action('remove', deleting.id, 'Monitor deleted.')} />}
    </section>
    {!editor && list.isSuccess && <section className="panel" aria-labelledby="history-title">
      <div className="dashboard-heading">
        <h2 id="history-title">Incident history</h2>
        <label>Monitor <select value={selected ?? ''} onChange={event => setFilter(event.target.value)}>
          <option value="">All monitors</option>
          {list.data.map(m => <option key={m.id} value={m.id}>{m.name} (#{m.id})</option>)}
        </select></label>
      </div>
      {history.isPending ? <p role="status">Loading incidents…</p> :
        history.isError ? <div className="monitor-actions">
          <p role="alert">Could not load incident history.</p>
          <button onClick={() => history.refetch()}>Retry history</button>
        </div> : history.data.length === 0 ? <p>No incidents recorded.</p> :
          <IncidentList rows={history.data} now={now} />}
    </section>}
    </>
  )
}

function IncidentList({ rows, now }) {
  const open = rows.filter(row => row.status === 'OPEN').length
  return <>
    <p>{open} open · {rows.length - open} resolved</p>
    <ul className="monitor-list">{rows.map(row => {
      const active = row.status === 'OPEN'
      const seconds = active ? Math.max(0, Math.floor((now - Date.parse(row.started_at)) / 1000)) : row.duration_seconds
      return <li key={row.id} className="monitor-card">
        <h3>{row.monitor_name} · Incident #{row.id}</h3>
        <strong>{active ? (row.is_active ? 'Open' : 'Open, monitoring paused') : 'Resolved'}</strong>
        <dl>
          <div><dt>Started</dt><dd>{timestamp(row.started_at, 'Unavailable')}</dd></div>
          <div><dt>Resolved at</dt><dd>{timestamp(row.ended_at, 'Ongoing')}</dd></div>
          <div><dt>Duration</dt><dd>{Number.isFinite(seconds) ? seconds + ' s' : 'Unavailable'}</dd></div>
          <div><dt>Failed runs</dt><dd>{row.failed_run_count}</dd></div>
          <div><dt>Last failure</dt><dd>{timestamp(row.last_failure_at, 'Unavailable')}</dd></div>
          <div><dt>Cause</dt><dd>{row.cause || 'Unavailable'}</dd></div>
        </dl>
      </li>
    })}</ul>
  </>
}
