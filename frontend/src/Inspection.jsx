import React, { useEffect, useState } from 'react'
import { ArrowLeft, ClipboardCheck } from 'lucide-react'
import { BranchOptions } from './Administration.jsx'

const checks = { application: 'App', camera: 'Camera', scale: 'Scale', connection: 'Connection' }
const states = {
  ok: 'Healthy', fault: 'Fault', warning: 'Preview inactive', waiting: 'Waiting for button',
  stale: 'Stale', unknown: 'Unknown', online: 'Online', disabled: 'Disabled',
}
const jobs = { capture_jewellery: 'Jewellery capture', pledge: 'Pledge tare', release: 'Release tare' }
const jobStatus = { queued: 'Queued', acknowledged: 'In capture', cancelled: 'Reset pending' }

function Job({ station }) {
  return station.job_operation ? <>{jobs[station.job_operation]}<small className="station-id">{jobStatus[station.job_status]}</small></> : 'Idle'
}

function useInspectionData(api, path, onError) {
  const [result, setResult] = useState({ path: null })
  const [refresh, setRefresh] = useState(0)
  useEffect(() => {
    let active = true
    let timer
    const controller = new AbortController()
    async function load() {
      try {
        const data = await api(path, { signal: controller.signal })
        if (active) setResult({ path, data })
      } catch (error) {
        if (active) {
          onError(error)
          setResult(previous => ({ path, data: previous.path === path ? previous.data : null, error: error.message }))
        }
      }
      if (active) timer = setTimeout(load, 10000)
    }
    load()
    return () => { active = false; clearTimeout(timer); controller.abort() }
  }, [api, onError, path, refresh])
  return [result.path === path ? result : {}, () => setRefresh(value => value + 1)]
}

function StationTable({ rows, date, elapsedTime, Badge }) {
  return <div className="table-wrap"><table className="inspection-table">
    <thead><tr>
      <th>Station</th><th>Branch</th><th>Connection / last seen</th>
      <th>Camera</th><th>Scale</th><th>App</th><th>Sample time</th>
      <th>Uptime</th><th>Daily captures</th><th>Current job</th>
    </tr></thead>
    <tbody>{rows.map(station => {
      const captures = station.daily_captures
      return <tr key={station.id}>
        <td><a className="loan-id" href={'#inspection/' + encodeURIComponent(station.id)}>{station.name}</a>
          <small className="station-id">{station.id}{station.serial_number && ' · ' + station.serial_number}</small></td>
        <td>{station.branch_name}<small className="station-id">{station.branch_code}</small></td>
        <td><Badge state={station.connection}>{states[station.connection]}</Badge>
          <small className="station-id">{date(station.last_seen_at, station.timezone, true)}</small></td>
        {['camera', 'scale', 'application'].map(check => {
          const state = station.checks?.[check] || 'unknown'
          return <td key={check}><Badge state={state}>{state === 'fault' && check === 'scale' ? 'Disconnected' : states[state]}</Badge></td>
        })}
        <td>{station.sampled_at ? date(station.sampled_at, station.timezone, true) : 'No diagnostics received'}</td>
        <td>{station.uptime_seconds == null ? '—' : elapsedTime(station.uptime_seconds)}</td>
        <td>{captures ? <>{captures.jewellery} jewellery · {captures.tare} tare<small className="station-id">{captures.day}</small></> : '—'}</td>
        <td><Job station={station} /></td>
      </tr>
    })}</tbody>
  </table></div>
}

function ServiceForm({ api, path, reload, onError, Notice }) {
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  async function save(event) {
    event.preventDefault()
    const form = event.currentTarget
    const fields = new FormData(form)
    setSaving(true)
    setError('')
    try {
      await api(path + '/service', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ note: fields.get('note'), next_due_date: fields.get('due') || null }),
      })
      form.reset()
      reload()
    } catch (err) {
      onError(err)
      setError(err.message)
    } finally {
      setSaving(false)
    }
  }
  return <form className="fields inspection-service-form" onSubmit={save}>
    <Notice>{error}</Notice>
    <label>Service note<textarea name="note" rows={3} maxLength={2000} required placeholder="Describe the repair or maintenance. Omit customer and loan details." /></label>
    <label>Next due date<input type="date" name="due" /></label>
    <button className="button primary" disabled={saving}>{saving ? 'Saving…' : 'Record service'}</button>
  </form>
}

export function InspectionDetail({ stationKey, api, onError, Header, Notice, ...view }) {
  const [filters, setFilters] = useState({ from_date: '', to_date: '', check_type: '' })
  const [before, setBefore] = useState('')
  const path = '/inspection/stations/' + stationKey
  const params = new URLSearchParams(Object.entries({ ...filters, before }).filter(([, value]) => value))
  const [{ data, error }, reload] = useInspectionData(api, path + '?' + params, onError)
  const station = data?.station
  function changeFilter(event) {
    setFilters({ ...filters, [event.target.name]: event.target.value })
    setBefore('')
  }
  const stateLabel = (type, state) => state === 'fault' && type === 'scale' ? 'Disconnected' : states[state]
  return <>
    <Header title={station?.name || 'Station inspection'} subtitle={station && `${station.id} · ${station.branch_name}`}
      action={<a className="button secondary" href="#inspection"><ArrowLeft size={17} />All stations</a>} />
    <Notice>{error}</Notice>
    {station && <section className="card"><StationTable rows={[station]} {...view} /></section>}
    <section className="card">
      <div className="card-toolbar"><h2>Fault and recovery timeline</h2></div>
      <div className="fields inspection-filters">
        <label>From<input type="date" name="from_date" value={filters.from_date} onChange={changeFilter} /></label>
        <label>Through<input type="date" name="to_date" value={filters.to_date} onChange={changeFilter} /></label>
        <label>Check type<select name="check_type" value={filters.check_type} onChange={changeFilter}>
          <option value="">All checks</option>
          {Object.entries(checks).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select></label>
      </div>
      {data && (data.events.length ? <ul className="timeline inspection-events">
        {data.events.map(event => <li key={event.occurred_at + event.check_type}>
          <strong>{checks[event.check_type]}</strong>
          {event.previous && <span>{stateLabel(event.check_type, event.previous)} →</span>}
          <view.Badge state={event.state}>{stateLabel(event.check_type, event.state)}</view.Badge>
          <time dateTime={event.occurred_at}>{view.date(event.occurred_at, station.timezone, true)}</time>
        </li>)}
      </ul> : <p className="empty">No check changes match these filters.</p>)}
      {!data && !error && <p className="empty">Loading history…</p>}
      {(before || data?.next_before) && <div className="inspection-page-actions">
        {before && <button className="button secondary" onClick={() => setBefore('')}>Latest events</button>}
        {data?.next_before && <button className="button secondary" onClick={() => setBefore(data.next_before)}>Older events</button>}
      </div>}
    </section>
    {station && <section className="card">
      <div className="card-toolbar"><h2>Service records</h2>
        <span className="muted">Next due {data.service[0]?.next_due_date || '—'}</span></div>
      <ServiceForm api={api} path={path} onError={onError} reload={reload} Notice={Notice} />
      {data.service.length > 0 && <ul className="inspection-service-list">
        {data.service.map(entry => <li key={entry.id}>
          <strong>{entry.recorded_by}</strong><time dateTime={entry.recorded_at}>{view.date(entry.recorded_at, station.timezone)}</time>
          <p>{entry.note}</p>
          {entry.next_due_date && <small>Next due {entry.next_due_date}</small>}
        </li>)}
      </ul>}
    </section>}
  </>
}

export function Inspection({ branches, api, onError, Header, Notice, ...view }) {
  const [branch, setBranch] = useState('')
  const path = '/inspection/stations' + (branch ? '?' + new URLSearchParams({ branch_code: branch }) : '')
  const [{ data, error }] = useInspectionData(api, path, onError)
  return <>
    <Header title="Inspection" subtitle="Monitor station health, capture activity and maintenance." />
    <Notice>{error}</Notice>
    <section className="card">
      <div className="card-toolbar"><h2><ClipboardCheck size={19} /> Station health</h2></div>
      <div className="fields inspection-filters">
        <label>Branch<select value={branch} onChange={event => setBranch(event.target.value)}>
          <option value="">All branches</option><BranchOptions branches={branches} />
        </select></label>
      </div>
      {data?.length > 0 && <StationTable rows={data} {...view} />}
      {data?.length === 0 && <div className="empty">No stations are registered for this selection.</div>}
      {!data && !error && <div className="empty">Loading stations…</div>}
    </section>
  </>
}
