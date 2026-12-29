import React, { useCallback, useEffect, useRef, useState } from 'react'
import { Camera, ClipboardCheck, MessageSquare, ScanLine, Send, Settings2, Zap } from 'lucide-react'
import { auditEvents, callJSON } from './LiveCalling.jsx'

const recorded = 'Not Recorded'
const labels = value => value ? value.toLowerCase().replaceAll('_', ' ').replace(/^./, c => c.toUpperCase()) : recorded
const date = value => value ? new Date(value).toLocaleString() : recorded
const grams = value => value == null ? recorded : value + ' g'
const targets = [
  ['INDIVIDUAL', 'Individual jewellery'], ['COMBINED', 'Combined jewellery'],
  ['EMPTY_PACKET', 'Empty packet tare'], ['SEALED_PACKET', 'Sealed packet'],
]
const tabs = ['Loan Overview', 'Jewellery', 'Audit Checklist', 'Evidence', 'Activity']
const decisions = ['PASSED', 'FAILED', 'REVIEW_REQUIRED', 'INCOMPLETE']
const visualChoices = ['MATCH', 'MISMATCH', 'UNCERTAIN']

export function useRemoteAudit(call, manager, api, mediaReconnecting) {
  const supported = manager.remoteAudit && call.remote_audit_version === 1
  const base = '/calls/' + call.call_id
  const [audit, setAudit] = useState(null)
  const [detail, setDetail] = useState(null)
  const [messages, setMessages] = useState([])
  const [weight, setWeight] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const sending = useRef(false)
  const retryIds = useRef(new Map())
  const version = useRef(0)
  const weightTime = useRef(0)
  const chatVersion = useRef(0)

  const refreshMessages = useCallback(async () => {
    const id = ++chatVersion.current
    const chat = await api(base + '/messages')
    if (id === chatVersion.current) setMessages(chat)
  }, [api, base])

  function showMessage(message) {
    setMessages(previous => previous.some(item => item.id === message.id) ? previous : [...previous, message])
    refreshMessages().catch(() => {})
  }

  const refresh = useCallback(async () => {
    const id = ++version.current
    const current = await api(base + '/audits')
    const data = current ? await api('/audits/' + current.id) : null
    if (id === version.current) {
      setAudit(current)
      setDetail(data)
    }
  }, [api, base])

  const saveWeight = useCallback(next => {
    const stamp = Date.parse(next.server_time)
    if (stamp < weightTime.current) return
    weightTime.current = stamp
    setWeight(next)
  }, [])

  useEffect(() => {
    if (!supported) return
    const load = () => Promise.all([refresh(), refreshMessages()]).catch(e => setError(e.message))
    const notify = e => {
      if (e.detail.call_id !== call.call_id) return
      if (e.detail.type === 'call.weight.updated') saveWeight(e.detail.payload)
      else if (e.detail.type === 'call.message.created') refreshMessages().catch(e => setError(e.message))
      else refresh().catch(e => setError(e.message))
    }
    auditEvents.addEventListener('update', notify)
    const poll = setInterval(load, 4000)
    load()
    return () => {
      clearInterval(poll)
      auditEvents.removeEventListener('update', notify)
      version.current++
      chatVersion.current++
    }
  }, [call.call_id, refresh, refreshMessages, saveWeight, supported])

  useEffect(() => {
    if (!supported || call.status !== 'ACTIVE' || mediaReconnecting) { setWeight(null); return }
    let live = true
    let timer
    async function poll() {
      try {
        const next = await api(base + '/weight/latest')
        if (live) saveWeight(next)
      } catch {
        if (live) setWeight(null)
      } finally {
        if (live) timer = setTimeout(poll, manager.connection === 'Connected' ? 1000 : 1000 / manager.weightHz)
      }
    }
    poll()
    return () => { live = false; clearTimeout(timer) }
  }, [api, base, call.status, manager.connection, manager.weightHz, mediaReconnecting, saveWeight, supported])

  async function mutate(path, body, key = null) {
    if (sending.current) return
    sending.current = true
    setBusy(true)
    setError('')
    const requestKey = key && path + JSON.stringify(body)
    if (requestKey && !retryIds.current.has(requestKey)) retryIds.current.set(requestKey, crypto.randomUUID())
    try {
      const result = await api(path, body ? callJSON({
        ...body, ...(requestKey ? { request_id: retryIds.current.get(requestKey) } : {}),
      }) : { method: 'POST' })
      retryIds.current.delete(requestKey)
      await refresh()
      return result
    } catch (e) {
      if (e.status) retryIds.current.delete(requestKey)
      setError(e.message)
    } finally {
      sending.current = false
      setBusy(false)
    }
  }

  const active = call.status === 'ACTIVE' && !mediaReconnecting
  const latest = active && weight?.valid ? weight.reading : null
  const weightAge = weight && Date.parse(weight.server_time) - Date.parse(weight.reading?.reading_at)
  const [fresh, setFresh] = useState(false)
  useEffect(() => {
    if (!latest || !Number.isFinite(weightAge)) { setFresh(false); return }
    const remaining = Math.max(0, ((weight.stale_seconds || 3) * 1000) - weightAge)
    setFresh(remaining > 0)
    const timer = setTimeout(() => setFresh(false), remaining)
    return () => clearTimeout(timer)
  }, [latest, weight, weightAge])
  return {
    api, base, supported, active, audit, detail, messages, showMessage, weight, reading: latest && fresh ? latest : null,
    busy, error, setError, mutate, start: () => mutate(base + '/audits', null),
    command: (type, data = {}) => mutate(base + '/audit-actions', { action_type: type, ...data }, true),
    canAct: active && audit?.status === 'IN_PROGRESS' && !busy,
  }
}

export function WeightIndicator({ audit }) {
  const reading = audit.reading
  const status = !audit.active ? 'Call disconnected' : audit.weight?.valid && !reading
    ? 'Stale reading' : labels(audit.weight?.status || 'NO_READING')
  return <div className="audit-weight">
    <div><span>Live scale weight</span><strong>{reading ? Number(reading.weight_g).toFixed(reading.precision) : '—'} <small>g</small></strong></div>
    <div><b>{status}</b><span>{reading ? [reading.stable === true ? 'Stable' : reading.stable === false ? 'Unstable' :
      'Hardware stability unavailable', reading.mode && labels(reading.mode)].filter(Boolean).join(' · ') : 'Weight verification unavailable'}</span>
      <span>Last received {audit.weight?.last_received_at ? date(audit.weight.last_received_at) : recorded}</span></div>
  </div>
}

export function CallChat({ audit, open }) {
  const [templates, setTemplates] = useState(null)
  const [language, setLanguage] = useState('en')
  const [category, setCategory] = useState('')
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [message, setMessage] = useState('')
  const [sending, setSending] = useState(false)
  const [error, setError] = useState('')
  const [templateError, setTemplateError] = useState('')
  const inFlight = useRef(false)
  const retryIds = useRef(new Map())
  const log = useRef(null)
  const atLatest = useRef(true)
  const lastMessageId = audit.messages.at(-1)?.id

  useEffect(() => {
    let current = true
    audit.api('/quick-chat-templates').then(result => {
      if (current) setTemplates(result)
    }).catch(e => {
      if (current) setTemplateError(e.message)
    })
    return () => { current = false }
  }, [audit.api])

  useEffect(() => {
    if (open && atLatest.current) log.current.scrollTop = log.current.scrollHeight
  }, [lastMessageId, open])

  async function send(data) {
    if (!audit.active || inFlight.current) return false
    inFlight.current = true
    setSending(true)
    setError('')
    const body = { ...data, language }
    const key = JSON.stringify(body)
    if (!retryIds.current.has(key)) retryIds.current.set(key, crypto.randomUUID())
    try {
      const result = await audit.api(audit.base + '/messages', callJSON({ ...body, request_id: retryIds.current.get(key) }))
      retryIds.current.delete(key)
      atLatest.current = true
      audit.showMessage(result)
      return true
    } catch (e) {
      if (e.status) retryIds.current.delete(key)
      setError(e.message)
      return false
    } finally {
      inFlight.current = false
      setSending(false)
    }
  }

  const categories = [...new Set(templates?.map(t => t.category))]
  const replies = templates?.filter(t => !category || t.category === category)
    .sort((a, b) => Number(b.category === 'General') - Number(a.category === 'General'))
  const canSend = audit.active && !sending

  return <section className="call-chat" id="call-chat" aria-labelledby="call-chat-title">
    <header className="call-chat-header">
      <h2 id="call-chat-title"><MessageSquare size={18} /> Call chat</h2>
      <button type="button" className="icon-button" aria-label="Chat settings" title="Chat settings"
        aria-expanded={settingsOpen} aria-controls="call-chat-settings" onClick={() => setSettingsOpen(!settingsOpen)}>
        <Settings2 size={19} />
      </button>
      <div className="call-chat-settings" id="call-chat-settings" hidden={!settingsOpen}>
        <label>Machine display language<select value={language} onChange={e => setLanguage(e.target.value)}>
          <option value="en">English</option><option value="ta">தமிழ்</option><option value="hi">हिन्दी</option>
        </select></label>
        {categories.length > 1 && <label>Reply category<select value={category} onChange={e => setCategory(e.target.value)}>
          <option value="">All categories</option>
          {categories.map(item => <option key={item}>{item}</option>)}
        </select></label>}
      </div>
    </header>
    <div className="call-chat-history" ref={log} role="log" aria-label="Messages" tabIndex={0} onScroll={e => {
      const box = e.currentTarget
      atLatest.current = box.scrollHeight - box.scrollTop - box.clientHeight < 24
    }}>
      {!audit.messages.length ? <p className="call-chat-empty">Send a message to the machine operator.</p> :
        <ol className="call-chat-log">{audit.messages.map(m => <li key={m.id}>
          <span lang={m.language}>{m.content}</span>
          <small>Sent · <time dateTime={m.sent_at}>{date(m.sent_at)}</time></small>
        </li>)}</ol>}
    </div>
    <div className="call-chat-footer">
      <div className="call-chat-reply-heading">
        <h3><Zap size={15} /> Quick replies</h3>
        <span>Tap to send</span>
      </div>
      {templateError ? <p className="audit-error" role="alert">{templateError}</p> : replies?.length ?
        <div className="call-chat-replies" key={category} role="group" aria-label="Tap a quick reply to send">
          {replies.map(t => <button type="button" key={t.id} disabled={!canSend} onClick={() => send({ template_id: t.id })}>
            {t.translations[language]}
          </button>)}
        </div> : <p className="call-chat-hint">{replies ? 'No quick replies available.' : 'Loading quick replies…'}</p>}
      {error && <p className="audit-error" role="alert">{error}</p>}
      {!audit.active && <p className="call-chat-hint" role="status">Messages can be sent when the call is connected.</p>}
      <form className="call-chat-compose" onSubmit={async e => {
        e.preventDefault()
        const content = message.trim()
        if (content && await send({ content })) setMessage(current => current === message ? '' : current)
      }}>
        <input aria-label="Message to the machine operator" placeholder="Type a message…" value={message}
          maxLength={1000} onChange={e => setMessage(e.target.value)} />
        <button type="submit" className="button primary" disabled={!canSend || !message.trim()}>
          <Send size={16} /> Send
        </button>
      </form>
    </div>
  </section>
}

function Identify({ audit, select }) {
  const [query, setQuery] = useState('')
  const [manual, setManual] = useState(null)
  const latestScan = audit.detail?.actions.filter(a => a.action_type === 'SCAN_PACKET').at(-1)
  const results = manual || latestScan?.result
  const activeScan = ['REQUESTED', 'RECEIVED', 'PROCESSING'].includes(latestScan?.status)
  async function lookup(packet) {
    try {
      const response = await audit.api(audit.base + '/audit-loans/search?q=' + encodeURIComponent(query) + '&packet=' + packet)
      setManual({ ...response, packet_id: packet ? query.trim() : null })
    } catch (e) { audit.setError(e.message) }
  }
  async function confirm(match) {
    const record = await audit.mutate(audit.base + '/audit-loans', {
      loan_id: match.loan_id,
      ...(!manual ? { scan_action_id: latestScan.action_id } : manual.packet_id ? { packet_id: manual.packet_id } : {}),
    })
    if (record) select(record.id)
  }
  return <section className="audit-card">
    <div className="audit-row"><h3>Identify loan</h3><button className="button primary" disabled={!audit.canAct || activeScan}
      onClick={() => { setManual(null); audit.command('SCAN_PACKET') }}><ScanLine size={17} /> Scan Packet</button></div>
    {latestScan && !manual && <p>{labels(latestScan.status)} · {labels(results?.verification_result)}
      {results?.evidence_id && <> · <a href={'/api/v1/audits/' + audit.audit.id + '/evidence/' + results.evidence_id} target="_blank" rel="noreferrer">Scan evidence</a></>}</p>}
    {results?.lookup_status && <p>{labels(results.lookup_status)}{results.packet_id && ' · ' + results.packet_id}</p>}
    {results?.matches?.map(match => <div className="audit-match" key={match.loan_id}>
      <span><strong>{match.loan_id}</strong><small>{match.branch_code} · {labels(match.status)}</small></span>
      <button className="button secondary" disabled={!audit.canAct} onClick={() => confirm(match)}>Confirm loan</button>
    </div>)}
    <label>Packet identifier or loan search<input value={query} maxLength={160}
      onChange={e => setQuery(e.target.value)} /></label>
    <div className="audit-row">
      <button className="button secondary" disabled={!query.trim()} onClick={() => lookup(true)}>Find packet</button>
      <button className="button secondary" disabled={!query.trim()} onClick={() => lookup(false)}>Search loans</button>
    </div>
    {manual && !manual.matches.length && <p>No accessible matches</p>}
  </section>
}

function LoanOverview({ link, audit }) {
  const source = link.source
  const pledge = source.pledge?.result
  const release = source.release?.result
  const groups = source.result?.group_photos || []
  const combined = groups.filter(group => group.combined_weight_g != null)
    .sort((a, b) => Date.parse(a.captured_at) - Date.parse(b.captured_at)).at(-1)
  const [borrower, setBorrower] = useState(null)
  const [history, setHistory] = useState([])
  useEffect(() => {
    let live = true
    Promise.all([audit.api('/loans/' + encodeURIComponent(source.loan_id)),
      audit.api('/audits?loan_id=' + encodeURIComponent(source.loan_id))]).then(([loan, records]) => {
      if (live) { setBorrower(loan.customer_name); setHistory(records.filter(record => record.id !== audit.audit.id)) }
    }).catch(e => { if (live) audit.setError(e.message) })
    return () => { live = false }
  }, [source.loan_id, audit.api, audit.setError, audit.audit.id])
  const fields = [
    ['Loan ID', source.loan_id], ['Packet number', pledge?.packet_id], ['Branch', source.branch_name],
    ['Loan status', labels(source.status)], ['Customer', borrower], ['Declared jewellery count', source.declared_piece_count],
    ['Recorded jewellery count', source.result?.items?.length], ['Combined weight', grams(combined?.combined_weight_g)],
    ['Pledge tare', grams(pledge?.weight_g)], ['Release tare', grams(release?.weight_g)],
    ['Jewellery captured', date(combined?.captured_at || source.result?.items?.at(-1)?.captured_at)],
    ['Packet captured', date(pledge?.captured_at)],
  ]
  return <><dl className="audit-facts">{fields.map(([key, value]) => <div key={key}><dt>{key}</dt><dd>{value ?? recorded}</dd></div>)}</dl>
    <div className="audit-links">
      {pledge?.photo_url && <a href={pledge.photo_url} target="_blank" rel="noreferrer">Original packet image</a>}
      {release?.photo_url && <a href={release.photo_url} target="_blank" rel="noreferrer">Release packet image</a>}
      {source.result && <a href={'/api/v1/loans/' + source.loan_id + '/report.pdf'} target="_blank" rel="noreferrer">Loan report</a>}
      {source.station_report?.station_pdf_url && <a href={source.station_report.station_pdf_url} target="_blank" rel="noreferrer">Station report</a>}
    </div>
    <h3>Previous audits</h3>
    {history.length ? history.map(item => <p key={item.id}><a href={'/api/v1/audits/' + item.id + '/report.pdf'} target="_blank" rel="noreferrer">
      {date(item.started_at)} · {labels(item.status)}</a></p>) : <p>{recorded}</p>}
  </>
}

function ZoomPhoto({ url, label }) {
  const [zoom, setZoom] = useState(1)
  const dragging = useRef(null)
  return <figure className="audit-zoom">
    <figcaption>{label}</figcaption>
    {url ? <><div className="audit-image-viewport" onPointerDown={e => {
      const box = e.currentTarget
      box.setPointerCapture(e.pointerId)
      dragging.current = [e.clientX + box.scrollLeft, e.clientY + box.scrollTop]
    }} onPointerMove={e => {
      if (!dragging.current) return
      e.currentTarget.scrollLeft = dragging.current[0] - e.clientX
      e.currentTarget.scrollTop = dragging.current[1] - e.clientY
    }} onPointerUp={() => { dragging.current = null }} onPointerCancel={() => { dragging.current = null }}>
      <img className={'audit-zoom-' + zoom} draggable="false" src={url} alt={label} />
    </div><div className="audit-row"><label>Zoom<select value={zoom} onChange={e => setZoom(Number(e.target.value))}>
      {[1, 2, 3, 4].map(value => <option key={value} value={value}>{value}×</option>)}
    </select></label><a href={url} target="_blank" rel="noreferrer">Full resolution</a></div></> : <p>{recorded}</p>}
  </figure>
}

function Jewellery({ audit, link }) {
  const items = link.source.result?.items || []
  const [number, setNumber] = useState(items[0]?.item_number || '')
  const [notes, setNotes] = useState('')
  const item = items.find(entry => entry.item_number === Number(number))
  const current = audit.detail.actions.filter(a => a.audit_loan_id === link.id && a.action_type === 'CAPTURE_JEWELLERY_IMAGE'
    && a.parameters.item_number === item?.item_number && a.result?.evidence_id).at(-1)
  const image = id => id && '/api/v1/audits/' + audit.audit.id + '/evidence/' + id
  const active = audit.canAct && link.status === 'IN_PROGRESS' && item
  return <section className="audit-card">
    <label>Jewellery item<select value={number} onChange={e => setNumber(e.target.value)}>
      {!items.length && <option value="">{recorded}</option>}
      {items.map(entry => <option key={entry.item_number} value={entry.item_number}>
        {entry.item_number} · {entry.jewellery_type} · {grams(entry.weight_g)}</option>)}
    </select></label>
    <div className="audit-comparison">
      <ZoomPhoto key={'source' + number} url={item?.photo_url} label="Original jewellery" />
      <ZoomPhoto key={current?.action_id || 'current'} url={image(current?.result.evidence_id)} label="Current evidence" />
    </div>
    <button className="button secondary" disabled={!active} onClick={() => audit.command('CAPTURE_JEWELLERY_IMAGE',
      { audit_loan_id: link.id, item_number: item.item_number })}><Camera size={16} /> Capture comparison evidence</button>
    <label>Auditor comments<textarea value={notes} maxLength={1000} onChange={e => setNotes(e.target.value)} /></label>
    <div className="audit-row">{visualChoices.map(choice =>
      <button key={choice} className="button secondary" disabled={!active || !current} onClick={() => audit.command('COMPARE_JEWELLERY', {
        audit_loan_id: link.id, item_number: item.item_number, evidence_action_id: current.action_id,
        visual_result: choice, notes: notes.trim() || undefined,
      })}>{labels(choice)}</button>)}</div>
  </section>
}

function WeightCheck({ audit, link }) {
  const [target, setTarget] = useState('INDIVIDUAL')
  const [number, setNumber] = useState('')
  const [policies, setPolicies] = useState([])
  const reading = audit.reading
  const items = link.source.result?.items || []
  const item = items.find(entry => entry.item_number === Number(number))
  const group = (link.source.result?.group_photos || []).filter(entry => entry.combined_weight_g != null)
    .sort((a, b) => Date.parse(a.captured_at) - Date.parse(b.captured_at)).at(-1)
  const ref = {
    INDIVIDUAL: item?.weight_g, COMBINED: group?.combined_weight_g,
    EMPTY_PACKET: link.source.pledge?.result?.weight_g,
  }[target]
  const policy = policies.find(p => p.target === target && p.precision === reading?.precision)
  const active = audit.canAct && link.status === 'IN_PROGRESS'
  const measurement = audit.detail.actions.filter(a => a.audit_loan_id === link.id &&
    a.action_type === 'CAPTURE_WEIGHT' && a.parameters.target === target &&
    (target !== 'INDIVIDUAL' || a.parameters.item_number === Number(number))).at(-1)
  const confirmed = measurement && audit.detail.actions.some(a => a.action_type === 'CONFIRM_WEIGHT'
    && a.parameters.evidence_action_id === measurement.action_id && a.status === 'COMPLETED')
  const pending = ['REQUESTED', 'RECEIVED', 'PROCESSING'].includes(measurement?.status)
  const allowed = reading && reading.mode !== 'NET' && policy && (reading.stable === true ||
    (reading.stable == null && policy.fallback_samples > 0))
  useEffect(() => {
    audit.api('/audit-weight-policies').then(setPolicies).catch(e => audit.setError(e.message))
  }, [audit.api, audit.setError])
  return <section className="audit-card">
    <h3>Weight verification</h3>
    <div className="audit-row">
      <label>Target<select value={target} onChange={e => setTarget(e.target.value)}>
        {targets.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select></label>
      {target === 'INDIVIDUAL' && <label>Item<select value={number} onChange={e => setNumber(e.target.value)}>
        <option value="">Select item</option>
        {items.map(i => <option key={i.item_number} value={i.item_number}>{i.item_number} · {i.jewellery_type}</option>)}
      </select></label>}
    </div>
    <dl className="audit-facts">
      <div><dt>Recorded weight</dt><dd>{grams(ref)}</dd></div>
      <div><dt>Current weight</dt><dd>{grams(reading && Number(reading.weight_g).toFixed(reading.precision))}</dd></div>
      <div><dt>Difference</dt><dd>{grams(ref != null && reading ?
        (Number(reading.weight_g) - Number(ref)).toFixed(Math.max(reading.precision, 3)) : null)}</dd></div>
      <div><dt>Configured tolerance</dt><dd>{grams(policy?.tolerance_g)}</dd></div>
    </dl>
    {target === 'SEALED_PACKET' && <p>No comparable sealed packet reference is recorded.</p>}
    <div className="audit-row">
      <button className="button primary" disabled={!active || ref == null || !allowed || pending}
        onClick={() => audit.command('CAPTURE_WEIGHT', { audit_loan_id: link.id, target,
          ...(target === 'INDIVIDUAL' ? { item_number: Number(number) } : {}) })}>Capture measurement</button>
      <button className="button secondary" disabled={!active}
        onClick={() => audit.command('CHECK_SCALE_STATUS')}>Check scale status</button>
    </div>
    {measurement && <p>{labels(measurement.status)}{measurement.result?.error && ' · ' + measurement.result.error}
      {measurement.result?.verification_result && <> · {labels(measurement.result.verification_result)} ·
        {' '}{grams(measurement.result.weight_g)} · Difference {grams(measurement.result.delta_g)} · {labels(measurement.result.stability)}</>}
    </p>}
    {active && measurement?.status === 'COMPLETED' && (confirmed ? <p>Auditor confirmation recorded.</p> :
      <div className="audit-row">
        <button className="button secondary" onClick={() => audit.command('CONFIRM_WEIGHT', {
          audit_loan_id: link.id, evidence_action_id: measurement.action_id,
          visual_result: measurement.result.verification_result === 'MATCH' ? 'MATCH' : 'MISMATCH',
        })}>Confirm measurement</button>
        <button className="button secondary" onClick={() => audit.command('CONFIRM_WEIGHT', {
          audit_loan_id: link.id, evidence_action_id: measurement.action_id, visual_result: 'UNCERTAIN',
        })}>Mark uncertain</button>
      </div>)}
  </section>
}

function DecisionForm({ label, disabled, onComplete }) {
  const [decision, setDecision] = useState('REVIEW_REQUIRED')
  const [notes, setNotes] = useState('')
  return <form className="audit-card" onSubmit={e => { e.preventDefault(); onComplete(decision, notes.trim() || undefined) }}>
    <h3>{label}</h3>
    <label>Decision<select value={decision} onChange={e => setDecision(e.target.value)}>
      {decisions.map(item => <option key={item} value={item}>{labels(item)}</option>)}
    </select></label>
    <label>Auditor remarks<textarea value={notes} maxLength={1000} onChange={e => setNotes(e.target.value)} /></label>
    <button className="button primary" disabled={disabled}>{label}</button>
  </form>
}

function Checklist({ audit, link }) {
  const [count, setCount] = useState('')
  const [notes, setNotes] = useState('')
  const [visual, setVisual] = useState('UNCERTAIN')
  const [photo, setPhoto] = useState('')
  const active = audit.canAct && link.status === 'IN_PROGRESS'
  const evidence = audit.detail.evidence.filter(e => e.audit_loan_id === link.id
    && ['CAPTURE_EVIDENCE', 'CAPTURE_JEWELLERY_IMAGE'].includes(e.action_type))
  const run = (type, params) => audit.command(type, { audit_loan_id: link.id, ...params })
  return <>
    <WeightCheck audit={audit} link={link} />
    <form className="audit-card" onSubmit={e => { e.preventDefault(); run('VERIFY_COUNT', { count: Number(count) }) }}>
      <h3>Jewellery count</h3>
      <div className="audit-row"><label>Observed count<input type="number" min="0" max="999" required
        value={count} onChange={e => setCount(e.target.value)} /></label>
        <button className="button secondary" disabled={!active || count === ''}>Verify count</button></div>
      {audit.detail.actions.filter(a => a.action_type === 'VERIFY_COUNT' && a.audit_loan_id === link.id).slice(-1).map(a =>
        <p key={a.action_id}>Observed {a.result.count} · Declared {a.result.declared ?? recorded} ·
          Recorded {a.result.recorded ?? recorded} · {labels(a.result.verification_result)}</p>)}
    </form>
    <section className="audit-card">
      <h3>Hallmark and HUID</h3>
      <div className="audit-row">
        <label>Visual result<select value={visual} onChange={e => setVisual(e.target.value)}>
          {visualChoices.map(v => <option key={v} value={v}>{labels(v)}</option>)}
        </select></label>
        <label>Evidence<select value={photo} onChange={e => setPhoto(e.target.value)}>
          <option value="">No image selected</option>
          {evidence.map(e => <option key={e.id} value={e.action_id}>{labels(e.action_type)} · {date(e.captured_at)}</option>)}
        </select></label>
      </div>
      <label>Observations<textarea value={notes} maxLength={1000} onChange={e => setNotes(e.target.value)} /></label>
      <div className="audit-row">
        <button className="button secondary" disabled={!active} onClick={() => run('VERIFY_HALLMARK', {
          visual_result: visual, evidence_action_id: photo || undefined, notes: notes.trim() || undefined,
        })}>Record visual verification</button>
        {['OBSERVATION', 'DISCREPANCY'].map(type => <button key={type} className="button secondary"
          disabled={!active || !notes.trim()} onClick={() => run(type, { notes })}>{type === 'OBSERVATION'
            ? 'Add observation' : 'Mark discrepancy'}</button>)}
      </div>
    </section>
    <DecisionForm label="Complete loan verification" disabled={!active}
      onComplete={(decision, notes) => run('COMPLETE_LOAN', { decision, notes })} />
  </>
}

function Gallery({ detail, loanId }) {
  const images = (detail?.evidence || []).filter(image => !loanId || !image.audit_loan_id || image.audit_loan_id === loanId)
  return <div className="audit-gallery">{images.length ? images.map(image =>
    <figure key={image.id}><a href={image.url} target="_blank" rel="noreferrer">
      <img loading="lazy" src={image.url} alt={labels(image.action_type)} /></a>
      <figcaption>{labels(image.action_type)}<small>{date(image.captured_at)}</small></figcaption></figure>) : <p>{recorded}</p>}</div>
}

function Timeline({ detail, loanId }) {
  const actions = (detail?.actions || []).filter(action => !loanId || !action.audit_loan_id || action.audit_loan_id === loanId)
  return <ol className="audit-timeline">{actions.length ? actions.slice().reverse().map(action => <li key={action.action_id}>
    <strong>{labels(action.action_type)}</strong><small>{labels(action.status)} · {date(action.updated_at)}</small>
    {action.result?.verification_result && <span>{labels(action.result.verification_result)}</span>}
    {action.result?.visual_result && <span>{labels(action.result.visual_result)}</span>}
    {action.result?.notes && <span>{action.result.notes}</span>}
    {action.result?.error && <span>{action.result.error}</span>}
    <details><summary>Command details</summary><code>{action.action_id}</code>
      {action.result?.scale?.status && <p>{labels(action.result.scale.status)}</p>}
      <ul>{(detail.activity || []).filter(e => e.metadata.action_id === action.action_id).map(e =>
        <li key={e.event_id}>{labels(e.metadata.status || e.event_type.split('.').at(-1))} · {date(e.timestamp)}</li>)}</ul>
    </details>
  </li>) : <li>{recorded}</li>}</ol>
}

export function AuditPanel({ audit, selected, select }) {
  const [tab, setTab] = useState(tabs[0])
  const [identify, showIdentify] = useState(false)
  const [finishing, setFinishing] = useState(false)
  const [notes, setNotes] = useState('')
  const link = audit.detail?.loans.find(loan => loan.id === selected)
  const incomplete = audit.audit?.status === 'IN_PROGRESS'
  return <section className="audit-panel" aria-labelledby="call-audit-title">
    <div className="audit-panel-title"><ClipboardCheck size={22} /><div><h2 id="call-audit-title">EMBSYS Remote Audit</h2>
      <span>{audit.audit ? labels(audit.audit.status) : 'Live call'}</span></div></div>
    {audit.error && <p role="alert" className="audit-error">{audit.error}</p>}
    {!audit.audit ? <button className="button primary" disabled={!audit.active || audit.busy} onClick={audit.start}>Start Audit</button> :
      <><div className="audit-row"><small title={audit.audit.id}>Audit {audit.audit.id.slice(0, 8)}</small>
        <a href={'/api/v1/audits/' + audit.audit.id + '/report.pdf'} target="_blank" rel="noreferrer">View report</a></div>
      {audit.detail?.loans.length > 0 && <div className="audit-row">
        <label>Selected loan<select value={selected || ''} onChange={e => { select(e.target.value || null); setTab(tabs[0]); showIdentify(false) }}>
          <option value="">Choose loan</option>
          {audit.detail.loans.map(loan => <option key={loan.id} value={loan.id}>{loan.source.loan_id} · {labels(loan.status)}</option>)}
        </select></label>
        <button className="button secondary" disabled={!incomplete} onClick={() => showIdentify(!identify)}>
          {identify ? 'Close loan search' : 'Switch or add loan'}</button>
      </div>}
      {(identify || (!link && !audit.detail?.loans.length)) && incomplete && <Identify audit={audit} select={id => {
        select(id); setTab(tabs[0]); showIdentify(false)
      }} />}
      {link && <><div className="audit-tabs" role="tablist" aria-label="Loan audit tabs">{tabs.map(item =>
        <button type="button" role="tab" aria-selected={tab === item} key={item} onClick={() => setTab(item)}>{item}</button>)}</div>
        <div key={link.id + tab} role="tabpanel">
          {tab === 'Loan Overview' && <LoanOverview link={link} audit={audit} />}
          {tab === 'Jewellery' && <Jewellery link={link} audit={audit} />}
          {tab === 'Audit Checklist' && <Checklist link={link} audit={audit} />}
          {tab === 'Evidence' && <Gallery detail={audit.detail} loanId={link.id} />}
          {tab === 'Activity' && <Timeline detail={audit.detail} loanId={link.id} />}
        </div></>}
      {!link && incomplete && <details className="audit-drawer"><summary>Auditor observations</summary>
        <label>Notes<textarea value={notes} maxLength={1000} onChange={e => setNotes(e.target.value)} /></label>
        <div className="audit-row">{['OBSERVATION', 'DISCREPANCY'].map(type => <button key={type} className="button secondary"
          disabled={!audit.canAct || !notes.trim()} onClick={async () => {
            if (await audit.command(type, { notes })) setNotes('')
          }}>{type === 'OBSERVATION' ? 'Add observation' : 'Mark discrepancy'}</button>)}</div>
      </details>}
      {incomplete && (finishing ? <DecisionForm label="Complete audit session" disabled={!audit.canAct}
        onComplete={(decision, notes) => audit.command('COMPLETE_AUDIT', { decision, notes })} /> :
        <button className="button secondary" disabled={!audit.canAct} onClick={() => setFinishing(true)}>Complete audit session</button>)}
      <details className="audit-drawer"><summary>Evidence gallery</summary><Gallery detail={audit.detail} /></details>
      <details className="audit-drawer"><summary>Audit activity</summary><Timeline detail={audit.detail} /></details></>}
  </section>
}
