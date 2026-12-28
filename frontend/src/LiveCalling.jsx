import React, { useCallback, useEffect, useRef, useState } from 'react'
import { Bell, PhoneIncoming, PhoneOff, Video, X } from 'lucide-react'
import ring from './assets/call-ring.wav'
import './live-calling.css'

const mediaStates = ['CONNECTING', 'ACTIVE', 'RECONNECTING']
const closed = ['COMPLETED', 'DECLINED', 'CANCELLED', 'MISSED', 'FAILED']
const statuses = [...['RINGING', ...mediaStates, 'ENDING'], ...closed]
const label = {
  RINGING: 'Ringing', CONNECTING: 'Connecting', ACTIVE: 'On video call',
  RECONNECTING: 'Reconnecting', ENDING: 'Ending', COMPLETED: 'Completed',
  DECLINED: 'Declined', CANCELLED: 'Cancelled', MISSED: 'No answer', FAILED: 'Failed',
  AVAILABLE: 'Available', CAPTURE_RESERVED: 'Loan capture reserved',
  CAPTURE_ACTIVE: 'Loan capture active', CALL_RESERVED: 'Ringing / connecting',
  CALL_ACTIVE: 'On video call', CALL_RECONNECTING: 'Reconnecting',
  RECOVERY_REQUIRED: 'Awaiting machine cleanup',
}
const format = value => value ? new Date(value).toLocaleString() : '—'
export const auditEvents = new EventTarget()

export const callJSON = body => ({
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
})

function useCallSounds(incoming) {
  const player = useRef(null)
  const [blocked, setBlocked] = useState(false)
  const incomingId = incoming?.call_id
  useEffect(() => {
    if (!incomingId) { setBlocked(false); return }
    let live = true
    let unlock
    const play = async () => {
      player.current = new Audio(ring)
      player.current.loop = true
      try { await player.current.play() } catch { if (live) setBlocked(true) }
    }
    if (navigator.locks) {
      navigator.locks.request('embsys-call-ringtone', { ifAvailable: true }, async lock => {
        if (!lock || !live) return
        const lifetime = new Promise(resolve => { unlock = resolve })
        play()
        await lifetime
      }).catch(() => {})
    } else play()
    return () => { live = false; player.current?.pause(); player.current = null; unlock?.() }
  }, [incomingId])
  async function enable() {
    try { if (player.current) await player.current.play(); setBlocked(false) } catch { setBlocked(true) }
  }
  return { blocked, enable }
}

export function useCalls(api, onError) {
  const [enabled, setEnabled] = useState(false)
  const [remoteAudit, setRemoteAudit] = useState(false)
  const [weightHz, setWeightHz] = useState(5)
  const [call, setCall] = useState(null)
  const [machines, setMachines] = useState([])
  const [notifications, setNotifications] = useState({ items: [], unread: 0 })
  const [connection, setConnection] = useState('Connecting')
  const [error, setError] = useState('')
  const [revision, setRevision] = useState(0)
  const [busy, setBusy] = useState(false)
  const pending = useRef(new Map())
  const acting = useRef(false)

  const fail = useCallback(e => { onError(e); setError(e.message) }, [onError])
  const save = useCallback(next => {
    if (!next) return
    const measured = { ...next, clockOffset: Date.parse(next.server_time) - Date.now() }
    setCall(previous => previous?.call_id === next.call_id && previous.state_version > next.state_version
      ? previous : measured)
  }, [])
  const loadMachines = useCallback(async () => setMachines(await api('/calls/recipients')), [api])
  const loadNotifications = useCallback(async () => setNotifications(await api('/calls/notifications')), [api])
  const callRef = useRef(null)
  callRef.current = call
  const reconcile = useCallback(async () => {
    const previous = callRef.current
    const current = await api('/calls/current')
    if (previous && current?.call_id !== previous.call_id && !closed.includes(previous.status)) {
      const latest = await api('/calls/' + previous.call_id)
      if (latest.outgoing || latest.can_end || latest.can_answer) save(latest)
      else setCall(existing => existing?.call_id === previous.call_id ? null : existing)
      if (latest.outgoing && closed.includes(latest.status)) return
    }
    if (current) save(current)
  }, [api, save])

  useEffect(() => {
    let live = true
    api('/calls/config').then(result => { if (live) { setEnabled(result.enabled); setRemoteAudit(!!result.remote_audit_enabled); setWeightHz(result.weight_hz || 5) } }).catch(onError)
    return () => { live = false }
  }, [api, onError])
  useEffect(() => {
    if (!enabled) return
    let live = true
    let socket
    let retry
    let delay = 500
    const seen = new Set()
    const update = () => Promise.all([reconcile(), loadNotifications(), loadMachines()]).catch(fail)
    function connect() {
      const url = new URL('/api/v1/calls/events', window.location.href)
      url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
      socket = new WebSocket(url)
      socket.onmessage = event => {
        if (!live) return
        const message = JSON.parse(event.data)
        if (seen.has(message.event_id)) return
        if (seen.size >= 250) seen.clear()
        seen.add(message.event_id)
        if (message.type === 'connection.ready') {
          delay = 500
          setConnection('Connected')
          update()
        } else if (message.type === 'machine.availability_changed') {
          loadMachines().catch(fail)
        } else if (message.type === 'notification.updated') {
          loadNotifications().catch(fail)
        } else if (message.type.startsWith('audit.') || message.type.startsWith('call.message.') || message.type === 'call.weight.updated') {
          auditEvents.dispatchEvent(new CustomEvent('update', { detail: message }))
        } else if (message.type.startsWith('call.')) {
          setRevision(value => value + 1)
          const next = message.payload.call
          if (next && callRef.current?.call_id === next.call_id && message.type !== 'call.answered_elsewhere') save(next)
          if (message.type === 'call.answered_elsewhere') {
            setCall(current => current?.call_id === message.call_id ? null : current)
          }
          Promise.all([reconcile(), loadNotifications()]).catch(fail)
        }
      }
      socket.onclose = () => {
        if (!live) return
        setConnection('Reconnecting')
        retry = setTimeout(connect, delay)
        delay = Math.min(8000, delay * 2)
      }
    }
    update()
    connect()
    const fallback = setInterval(update, 10000)
    return () => { live = false; clearTimeout(retry); clearInterval(fallback); socket.close() }
  }, [enabled, fail, loadMachines, loadNotifications, reconcile, save])

  async function command(action, target) {
    if (acting.current) return
    acting.current = true
    setBusy(true)
    setError('')
    const creating = action === 'create'
    const pathname = creating ? '/calls' : '/calls/' + target.call_id + '/' + action
    const key = creating ? pathname + target.station_id : pathname + target.state_version
    const id = pending.current.get(key) || crypto.randomUUID()
    pending.current.set(key, id)
    const payload = creating
      ? { target_type: 'station', station_id: target.station_id, client_request_id: id }
      : { expected_version: target.state_version, client_request_id: id }
    try {
      const result = await api(pathname, callJSON(payload))
      pending.current.delete(key)
      if (action === 'reject') setCall(previous => previous?.call_id === result.call_id ? null : previous)
      else save(result)
      setRevision(value => value + 1)
      await Promise.all([loadMachines(), loadNotifications()])
    } catch (e) {
      if (e.status) pending.current.delete(key)
      fail(e)
      if (e.status === 409 || e.status === 410) reconcile().catch(fail)
    } finally { acting.current = false; setBusy(false) }
  }

  async function read(id) {
    const path = id ? '/calls/notifications/' + id + '/read' : '/calls/notifications/read-all'
    try { await api(path, { method: 'POST' }); await loadNotifications() } catch (e) { fail(e) }
  }

  const active = call && (mediaStates.includes(call.status) || call.status === 'ENDING') && (call.can_end || call.status === 'ENDING')
  const outgoing = call?.outgoing && ['RINGING', 'MISSED', 'DECLINED', 'CANCELLED', 'FAILED'].includes(call.status)
  const incoming = !active && !outgoing ? (call?.can_answer ? call : notifications.items.find(n => n.call.can_answer)?.call) : null
  return { enabled, remoteAudit, weightHz, machines, notifications, call, incoming, outgoing, active, connection, revision, error, busy,
    fail, command, read, dismiss: () => { setCall(null); setError(''); loadNotifications().catch(fail) } }
}

function CallActions({ call, manager, callback = false }) {
  const machine = manager.machines.find(row => row.station_id === call.station_id)
  if (call.can_answer) return <div className="button-row">
    <button className="button call-accept" disabled={manager.busy} onClick={() => manager.command('accept', call)}>Accept</button>
    <button className="button danger" disabled={manager.busy} onClick={() => manager.command('reject', call)}>Decline</button>
  </div>
  if (callback && closed.includes(call.status)) return <button className="button secondary"
    disabled={manager.busy || !machine?.callable} onClick={() => manager.command('create', call)}>Call back</button>
  return null
}

export function CallBell({ manager }) {
  const [open, setOpen] = useState(false)
  const anchor = useRef(null)
  useEffect(() => {
    if (!open) return
    function close(event) {
      if (event.key === 'Escape' || (event.type === 'pointerdown' && !anchor.current?.contains(event.target))) setOpen(false)
    }
    window.addEventListener('pointerdown', close)
    window.addEventListener('keydown', close)
    return () => { window.removeEventListener('pointerdown', close); window.removeEventListener('keydown', close) }
  }, [open])
  if (!manager.enabled) return null
  return <div ref={anchor} className="call-bell">
    <button className="icon-button" type="button" aria-expanded={open} aria-controls="call-notifications"
      aria-label={'Call notifications, ' + manager.notifications.unread + ' unread'} onClick={() => setOpen(!open)}>
      <Bell size={20} />{manager.notifications.unread > 0 && <span className="call-unread">{manager.notifications.unread}</span>}
    </button>
    {open && <section id="call-notifications" className="call-notifications card" aria-label="Call notifications">
      <div className="call-section-heading"><strong>Call notifications</strong>
        <button className="button secondary" onClick={() => manager.read()} disabled={!manager.notifications.unread}>Mark all as read</button>
      </div>
      {!manager.notifications.items.length && <p>No call notifications.</p>}
      {manager.notifications.items.map(({ id, type, read_at, dismissed_at, call }) => <div key={id} className="call-notification">
        <strong>{call.station_id} · {call.branch_name}</strong>
        <small>{call.caller_name} · {format(call.requested_at)}</small>
        <span>{type === 'declined' ? 'Declined' : dismissed_at ? 'Invitation dismissed' : type === 'answered_elsewhere' ? 'Answered by another administrator'
          : type === 'incoming' && call.can_answer ? 'Incoming video call' : label[call.status]}</span>
        <div className="button-row">
          {!dismissed_at && <CallActions manager={manager} call={call} callback />}
          {!read_at && <button className="button secondary" onClick={() => manager.read(id)}>Mark as read</button>}
        </div>
      </div>)}
    </section>}
  </div>
}

function CallBadge({ status }) {
  return <span className={'call-badge call-badge-' + status.toLowerCase()}>{label[status] || status}</span>
}

function useCountdown(call) {
  const [remaining, setRemaining] = useState(null)
  useEffect(() => {
    if (!call) return
    const offset = call.clockOffset ?? Date.parse(call.server_time) - Date.now()
    const tick = () => setRemaining(Math.max(0, Math.ceil((Date.parse(call.expires_at) - Date.now() - offset) / 1000)))
    tick()
    const interval = setInterval(tick, 250)
    return () => clearInterval(interval)
  }, [call])
  return remaining
}

export function CallOverlays({ manager, MediaScreen }) {
  const current = manager.outgoing || manager.active ? manager.call : manager.incoming
  const seconds = useCountdown(current?.status === 'RINGING' ? current : null)
  const sound = useCallSounds(manager.enabled && seconds !== 0 ? manager.incoming : null)
  const dialog = useRef(null)
  const dialogId = !manager.active ? current?.call_id : null
  useEffect(() => {
    const element = dialog.current
    if (dialogId && element && !element.open) element.showModal()
  }, [dialogId])
  if (!manager.enabled || !current) return null
  if (manager.active) return <MediaScreen key={current.call_id} call={current} manager={manager} />
  return <dialog ref={dialog} className="call-dialog" aria-labelledby="call-dialog-title"
    onCancel={event => event.preventDefault()}>
    <div className="call-dialog-icon" aria-hidden="true">
      {manager.incoming ? <PhoneIncoming className={seconds ? 'call-ringing-icon' : ''} /> : <Video />}
    </div>
    <h2 id="call-dialog-title">{manager.incoming ? 'Incoming video call' : current.status === 'RINGING' ? 'Calling…' : label[current.status]}</h2>
    <p><strong>{current.branch_name}</strong><br />{current.station_id} · {current.machine_name}</p>
    {manager.incoming && <p>Caller {current.caller_name}</p>}
    {current.status === 'RINGING' && <p><span>{seconds ?? '—'} seconds remaining</span> · {manager.connection}</p>}
    {manager.error && <p role="alert">{manager.error}</p>}
    <div className="button-row call-dialog-actions">
      {sound.blocked && <button className="button secondary" onClick={sound.enable}>Enable call sounds</button>}
      {manager.incoming && seconds !== 0 && <CallActions manager={manager} call={current} />}
      {current.can_cancel && <button className="button danger" disabled={manager.busy}
        onClick={() => manager.command('cancel', current)}><PhoneOff size={16} /> Cancel call</button>}
      {closed.includes(current.status) && <>
        <button className="button secondary" onClick={() => { manager.dismiss(); window.location.hash = 'calls' }}><X size={16} /> Dismiss</button>
        <button className="button primary" disabled={manager.busy || !manager.machines.find(m => m.station_id === current.station_id)?.callable}
          onClick={() => manager.command('create', current)}>Call again</button>
      </>}
    </div>
  </dialog>
}

export function CallDirectory({ manager, history = false, api, branches = [] }) {
  const [search, setSearch] = useState('')
  const [filter, setFilter] = useState('')
  const [branch, setBranch] = useState('')
  const [date, setDate] = useState('')
  const [offset, setOffset] = useState(0)
  const [rows, setRows] = useState([])
  useEffect(() => {
    if (!history) return
    let live = true
    const params = new URLSearchParams({ q: search, offset, limit: 30 })
    if (filter) params.set('status', filter)
    if (branch) params.set('branch_id', branch)
    if (date) {
      const midnight = new Date(date + 'T00:00:00')
      params.set('since', midnight.toISOString())
      midnight.setDate(midnight.getDate() + 1)
      params.set('until', midnight.toISOString())
    }
    const timer = setTimeout(() => api('/calls/history?' + params).then(result => {
      if (live) setRows(result)
    }).catch(manager.fail), 150)
    return () => { live = false; clearTimeout(timer) }
  }, [history, search, filter, branch, date, offset, api, manager.fail, manager.revision])
  const machines = manager.machines.filter(machine => {
    const term = [machine.branch_name, machine.branch_id, machine.station_id, machine.machine_name].join(' ').toLowerCase()
    if (!term.includes(search.trim().toLowerCase())) return false
    if (filter === 'available') return machine.callable
    if (filter === 'busy') return machine.operation_state !== 'AVAILABLE'
    if (filter === 'online') return machine.online
    if (filter === 'offline') return !machine.online
    return true
  })
  const values = history ? rows : machines
  return <>
    <header className="page-heading"><div><h1>{history ? 'Call history' : 'Live Video Calling'}</h1>
      <p>{history ? 'Calls associated with your authorized branches.' : 'Call a registered Weight Scale machine.'}</p></div>
      <a className="button secondary" href={history ? '#calls' : '#call-history'}>{history ? 'Machine directory' : 'Call history'}</a>
    </header>
    <section className="card">
      <div className="call-filters">
        <label>Search<input value={search} onChange={e => { setSearch(e.target.value); setOffset(0) }} placeholder="Branch or Machine ID" /></label>
        <label>{history ? 'Result' : 'Availability'}<select value={filter} onChange={e => { setFilter(e.target.value); setOffset(0) }}>
          <option value="">All</option>{(history ? statuses : ['online', 'offline', 'available', 'busy']).map(value =>
            <option key={value} value={value}>{label[value] || value[0].toUpperCase() + value.slice(1)}</option>)}
        </select></label>
        {history && <>
          <label>Branch<select value={branch} onChange={e => { setBranch(e.target.value); setOffset(0) }}>
            <option value="">All branches</option>{branches.map(b => <option key={b.code} value={b.code}>{b.name}</option>)}
          </select></label>
          <label>Date<input type="date" value={date} onChange={e => { setDate(e.target.value); setOffset(0) }} /></label>
        </>}
      </div>
      {manager.error && <p role="alert" className="call-error">{manager.error}</p>}
      <div className="call-table-scroll"><table>
        <thead><tr>{(history
          ? ['Direction', 'Machine / branch', 'Initiator / accepted by', 'Requested / answered / ended', 'Duration', 'Result / reason', 'Actions']
          : ['Machine ID', 'Machine name', 'Branch', 'Connection', 'Operation', 'Last seen', 'Actions']).map(title => <th key={title}>{title}</th>)}</tr></thead>
        <tbody>{values.map(row => history ? <tr key={row.call_id}>
          <td>{row.initiator_type === 'los_user' ? 'Outgoing' : 'Incoming'}</td>
          <td>{row.station_id}<small>{row.branch_name}</small></td>
          <td>{row.caller_name}<small>{row.accepted_user_name || '—'}</small></td>
          <td>{format(row.requested_at)}<small>{format(row.accepted_at)}</small><small>{format(row.ended_at)}</small></td>
          <td>{row.connected_at && row.ended_at ? Math.max(0, Math.floor((Date.parse(row.ended_at) - Date.parse(row.connected_at)) / 1000)) + ' s' : '—'}</td>
          <td><CallBadge status={row.status} /><small>{row.end_reason?.replaceAll('_', ' ')}</small></td>
          <td><CallActions call={row} manager={manager} callback /></td>
        </tr> : <tr key={row.station_id}>
          <td><strong>{row.station_id}</strong></td><td>{row.machine_name}</td>
          <td>{row.branch_name}<small>{row.branch_id}</small></td>
          <td><span className={row.online ? 'call-online' : 'muted'}>{row.online ? 'Online' : 'Offline'}</span></td>
          <td>{row.operation_state === 'AVAILABLE' && !row.callable ? <span className="muted">Unavailable</span> : <CallBadge status={row.operation_state} />}</td>
          <td>{format(row.last_seen_at)}</td>
          <td><button className="button primary" disabled={manager.busy || !row.callable} onClick={() => manager.command('create', row)}>
            <Video size={16} /> Call</button></td>
        </tr>)}</tbody>
      </table></div>
      {!values.length && <p className="empty">{history ? 'No calls match these filters.' : 'No machines match these filters.'}</p>}
      {history && <div className="call-pagination button-row">
        <button className="button secondary" disabled={!offset} onClick={() => setOffset(offset - 30)}>Previous</button>
        <button className="button secondary" disabled={rows.length < 30} onClick={() => setOffset(offset + 30)}>Next</button>
      </div>}
    </section>
  </>
}
