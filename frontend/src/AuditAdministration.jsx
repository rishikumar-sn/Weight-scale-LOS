import React, { useEffect, useState } from 'react'
import { callJSON } from './LiveCalling.jsx'

const languages = [['en', 'English'], ['ta', 'Tamil'], ['hi', 'Hindi']]
const blank = () => ({ category: '', enabled: true, translations: { en: '', ta: '', hi: '' } })
const policies = [
  ['INDIVIDUAL', 'Individual jewellery'], ['COMBINED', 'Combined jewellery'],
  ['EMPTY_PACKET', 'Empty packet tare'], ['SEALED_PACKET', 'Sealed packet'],
]
const date = value => value ? new Date(value).toLocaleString() : 'Not Recorded'
const label = value => value.toLowerCase().replaceAll('_', ' ').replace(/^./, c => c.toUpperCase())
const put = body => ({ ...callJSON(body), method: 'PUT' })

export function AuditSettings({ api }) {
  const [templates, setTemplates] = useState([])
  const [rules, setRules] = useState([])
  const [templateId, setTemplateId] = useState('')
  const [template, setTemplate] = useState(blank)
  const [target, setTarget] = useState('INDIVIDUAL')
  const [precision, setPrecision] = useState('3')
  const [tolerance, setTolerance] = useState('')
  const [samples, setSamples] = useState('0')
  const [spread, setSpread] = useState('0')
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')
  async function refresh() {
    const [chat, weight] = await Promise.all([api('/quick-chat-templates?all_templates=true'), api('/audit-weight-policies')])
    setTemplates(chat); setRules(weight)
  }
  useEffect(() => { refresh().catch(e => setError(e.message)) }, [api])
  useEffect(() => {
    const rule = rules.find(r => r.target === target && r.precision === Number(precision))
    setTolerance(rule?.tolerance_g ?? '')
    setSamples(String(rule?.fallback_samples ?? 0))
    setSpread(String(rule?.fallback_spread_g ?? 0))
  }, [rules, target, precision])

  async function saveTemplate(event) {
    event.preventDefault()
    setError(''); setNotice('')
    try {
      const saved = await api('/quick-chat-templates' + (templateId ? '/' + templateId : ''),
        templateId ? put(template) : callJSON(template))
      setTemplateId(saved.id)
      await refresh()
      setNotice('Template saved.')
    } catch (e) { setError(e.message) }
  }
  async function savePolicy(event) {
    event.preventDefault()
    setError(''); setNotice('')
    try {
      await api('/audit-weight-policies/' + target + '/' + precision, put({
        tolerance_g: tolerance, fallback_samples: Number(samples), fallback_spread_g: spread,
      }))
      await refresh()
      setNotice('Weight policy saved.')
    } catch (e) { setError(e.message) }
  }
  return <div className="audit-admin">
    <h1>Remote audit settings</h1>
    {error && <p className="audit-error" role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    <section><h2>Quick chat templates</h2>
      <label>Template<select value={templateId} onChange={e => {
        const selected = templates.find(t => t.id === e.target.value)
        setTemplateId(e.target.value)
        setTemplate(selected ? { category: selected.category, translations: selected.translations, enabled: selected.enabled } : blank())
      }}><option value="">New template</option>
        {templates.map(t => <option key={t.id} value={t.id}>{t.category} · {t.translations.en}{t.enabled ? '' : ' (Disabled)'}</option>)}
      </select></label>
      <form className="audit-card" onSubmit={saveTemplate}>
        <label>Category<input required maxLength={80} value={template.category}
          onChange={e => setTemplate({ ...template, category: e.target.value })} /></label>
        {languages.map(([code, name]) => <label key={code}>{name}<textarea required maxLength={1000}
          value={template.translations[code]} onChange={e => setTemplate({ ...template,
            translations: { ...template.translations, [code]: e.target.value } })} /></label>)}
        <label>Availability<select value={String(template.enabled)} onChange={e =>
          setTemplate({ ...template, enabled: e.target.value === 'true' })}>
          <option value="true">Enabled</option><option value="false">Disabled</option>
        </select></label>
        <button className="button primary">Save template</button>
      </form>
    </section>
    <section><h2>Weight verification policies</h2>
      <form className="audit-card" onSubmit={savePolicy}>
        <div className="audit-row">
          <label>Target<select value={target} onChange={e => setTarget(e.target.value)}>
            {policies.map(([value, text]) => <option key={value} value={value}>{text}</option>)}
          </select></label>
          <label>Scale decimal places<select value={precision} onChange={e => setPrecision(e.target.value)}>
            {[0, 1, 2, 3, 4, 5, 6].map(value => <option key={value}>{value}</option>)}
          </select></label>
        </div>
        <label>Tolerance (g)<input type="number" min="0" step="0.000001" required value={tolerance}
          onChange={e => setTolerance(e.target.value)} /></label>
        <label>Fallback sample count<select value={samples} onChange={e => setSamples(e.target.value)}>
          <option value="0">Hardware stability required</option>
          {Array.from({ length: 18 }, (_, index) => index + 3).map(i => <option key={i} value={i}>{i}</option>)}
        </select></label>
        <label>Maximum fallback spread (g)<input type="number" min="0" step="0.000001" required
          value={spread} onChange={e => setSpread(e.target.value)} /></label>
        <button className="button primary">Save weight policy</button>
      </form>
    </section>
  </div>
}

export function AuditHistory({ api, user }) {
  const [records, setRecords] = useState([])
  const [selected, select] = useState('')
  const [detail, setDetail] = useState(null)
  const [notes, setNotes] = useState('')
  const [error, setError] = useState('')
  const [request, setRequest] = useState(null)
  useEffect(() => { api('/audits').then(setRecords).catch(e => setError(e.message)) }, [api])
  useEffect(() => {
    setDetail(null)
    if (!selected) return
    let live = true
    api('/audits/' + selected).then(data => { if (live) setDetail(data) }).catch(e => { if (live) setError(e.message) })
    return () => { live = false }
  }, [api, selected])
  async function amend(e) {
    e.preventDefault()
    const text = notes.trim()
    const requestId = request?.text === text && request.auditId === selected ? request.id : crypto.randomUUID()
    setRequest({ text, auditId: selected, id: requestId })
    setError('')
    try {
      await api('/audits/' + selected + '/amendments', callJSON({ notes: text, request_id: requestId }))
      setNotes(''); setRequest(null)
      setDetail(await api('/audits/' + selected))
    } catch (e) {
      if (e.status) setRequest(null)
      setError(e.message)
    }
  }
  return <div className="audit-admin">
    <h1>Remote audit history</h1>
    {error && <p className="audit-error" role="alert">{error}</p>}
    <section><label>Audit<select value={selected} onChange={e => { select(e.target.value); setNotes(''); setError('') }}>
      <option value="">{records.length ? 'Select an audit' : 'No audits available'}</option>
      {records.map(a => <option key={a.id} value={a.id}>{date(a.started_at)} · {a.machine_name} · {label(a.status)}</option>)}
    </select></label></section>
    {detail && <section>
      <h2>{detail.call.machine_name} · {label(detail.audit.status)}</h2>
      <p>Audit ID {selected} · {detail.call.branch_name} · {detail.call.auditor_name}</p>
      <p>{detail.loans.map(loan => loan.source.loan_id + ' · ' + label(loan.status)).join(' | ') || 'No loans selected'}</p>
      <div className="audit-row">
        <a href={'/api/v1/audits/' + selected + '/report.pdf'} target="_blank" rel="noreferrer">View latest report</a>
        <a href={'/api/v1/audits/' + selected + '/report.pdf?download=true'}>Download latest report</a>
      </div>
      {detail.versions.map(version => <a key={version.version} href={'/api/v1/audits/' + selected + '/report.pdf?version=' + version.version}
        target="_blank" rel="noreferrer">Version {version.version} · {date(version.created_at)}</a>)}
      {detail.audit.status !== 'IN_PROGRESS' && user.id === detail.audit.auditor_id && <form className="audit-card" onSubmit={amend}>
        <label>Amended observations<textarea required value={notes} maxLength={1000} onChange={e => setNotes(e.target.value)} /></label>
        <button className="button primary" disabled={!notes.trim()}>Create amended report</button>
      </form>}
    </section>}
  </div>
}
