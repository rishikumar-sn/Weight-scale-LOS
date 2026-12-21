import React, { useEffect, useRef, useState } from 'react'
import { ArrowDownToLine, Building2, Plus, Search } from 'lucide-react'

export function BranchOptions({ branches }) {
  const groups = new Map()
  for (const branch of branches) {
    const group = branch.district_group || 'Other LOS branches'
    if (!groups.has(group)) groups.set(group, [])
    groups.get(group).push(branch)
  }
  return [...groups].map(([group, items]) => <optgroup key={group} label={group}>
    {items.map(item => <option key={item.code} value={item.code}>{item.code} · {item.name}</option>)}
  </optgroup>)
}

function downloadFile(filename, content, type) {
  const url = URL.createObjectURL(new Blob([content], { type }))
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  document.body.append(link)
  link.click()
  link.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

function csvText(record) {
  function cell(value) {
    const text = String(value ?? '')
    const safe = /^[\s]*[=+@-]|^['\t\r\n]/.test(text) ? "'" + text : text
    return '"' + safe.replaceAll('"', '""') + '"'
  }
  return [Object.keys(record), Object.values(record)].map(row => row.map(cell).join(',')).join('\r\n') + '\r\n'
}

function downloadCsv(filename, record) {
  downloadFile(filename, '\uFEFF' + csvText(record), 'text/csv;charset=utf-8')
}

function profileJson(record) {
  const { url, station_id, branch_code, timezone, token } = record
  return JSON.stringify({ url, station_id, branch_code, timezone, token }, null, 2) + '\n'
}

function PairingFiles({ record, preview = false }) {
  const [format, setFormat] = useState('')
  const filename = 'station-' + record.station_id
  return <>
    <div className="button-row">
      <button type="button" className="button secondary" onClick={() => downloadCsv(filename + '.csv', record)}><ArrowDownToLine size={17} /> Download CSV</button>
      <button type="button" className="button secondary" onClick={() => downloadFile(filename + '.json', profileJson(record), 'application/json')}><ArrowDownToLine size={17} /> Download JSON</button>
      {preview && <>
        <button type="button" className="button secondary" aria-pressed={format === 'csv'} onClick={() => setFormat(format === 'csv' ? '' : 'csv')}>View CSV</button>
        <button type="button" className="button secondary" aria-pressed={format === 'json'} onClick={() => setFormat(format === 'json' ? '' : 'json')}>View JSON</button>
      </>}
    </div>
    {format && <pre className="pairing-preview" aria-label={format.toUpperCase() + ' preview'}>
      {format === 'csv' ? csvText(record) : profileJson(record)}
    </pre>}
  </>
}

export function MachineEnrollment({ branches, api, Notice, onError, onSaved }) {
  const [record, setRecord] = useState(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  async function submit(event) {
    event.preventDefault()
    const form = event.currentTarget
    setError('')
    setSaving(true)
    try {
      const data = await api('/admin/machines', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(Object.fromEntries(new FormData(form))),
      })
      setRecord(data)
      form.reset()
      onSaved()
    } catch (err) {
      onError(err)
      setError(err.message)
    } finally {
      setSaving(false)
    }
  }
  return <details className="card admin-enrollment">
    <summary><Plus size={19} /> Add machine</summary>
    <form className="fields admin-form" onSubmit={submit}>
      <label>Branch<select aria-label="Machine branch" name="branch_code" required defaultValue="">
        <option value="" disabled>Choose a branch</option><BranchOptions branches={branches} />
      </select></label>
      <label>Machine name<input name="name" maxLength={160} required placeholder="Jewellery counter 2" /></label>
      <label>Station ID<input name="station_id" pattern={'[A-Za-z0-9][A-Za-z0-9_\\-]{0,79}'} maxLength={80} required placeholder="EI-BM4281-02" /></label>
      <label>Serial number<input name="serial_number" maxLength={120} required placeholder="From the machine label" /></label>
      <label className="admin-wide">LOS address reachable by the machine
        <input name="url" type="url" maxLength={512} required defaultValue={window.location.origin} />
      </label>
      <div className="admin-wide"><Notice>{error}</Notice>
        <button className="button primary" disabled={saving || Boolean(record)}>{saving ? 'Registering…' : 'Register machine'}</button>
      </div>
    </form>
    {record && <div className="admin-download" role="status">
      <strong>{record.station_id} registered for {record.branch_code}</strong>
      <p>Transfer the pairing file privately. You can download it again from the Stations tab.</p>
      <PairingFiles record={record} />
      <button className="button secondary" onClick={() => setRecord(null)}>Done</button>
    </div>}
  </details>
}

export function MachineSettings({ action, station, branches, api, Notice, onError, onSaved, onClose }) {
  const dialog = useRef(null)
  const [record, setRecord] = useState(null)
  const [recover, setRecover] = useState(false)
  const [replace, setReplace] = useState(false)
  const [loading, setLoading] = useState(action === 'pairing')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const path = '/admin/machines/' + encodeURIComponent(station.id)

  useEffect(() => { dialog.current.showModal() }, [])
  useEffect(() => {
    if (action !== 'pairing') return
    let active = true
    api(path + '/pairing').then(data => { if (active) setRecord(data) }).catch(err => {
      if (active) {
        onError(err)
        setError(err.message)
        setRecover(err.status === 409)
      }
    }).finally(() => { if (active) setLoading(false) })
    return () => { active = false }
  }, [action, api, onError, path])

  async function submit(event) {
    event.preventDefault()
    const fields = Object.fromEntries(new FormData(event.currentTarget))
    setError('')
    setSaving(true)
    try {
      const data = await api(path + '/' + action, {
        method: action === 'pairing' ? 'PUT' : 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(action === 'pairing' && replace ? { ...fields, replace } : fields),
      })
      setRecord(data)
      if (action === 'branch') onSaved()
    } catch (err) {
      onError(err)
      setError(err.message)
    } finally {
      setSaving(false)
    }
  }

  return <dialog ref={dialog} className="machine-dialog card" onClose={onClose} aria-labelledby="machine-dialog-title">
    <div className="card-toolbar">
      <h2 id="machine-dialog-title">{action === 'pairing' ? 'Pairing files' : 'Reassign station'}</h2>
      <button type="button" className="button secondary" onClick={() => dialog.current.close()}>Close</button>
    </div>
    <div className="machine-dialog-body">
      <p><strong>{station.name}</strong> · {station.id}</p>
      {loading && <p role="status">Loading pairing details…</p>}
      <Notice>{error}</Notice>
      {action === 'pairing' && record && <>
        <p>Branch {record.branch_code}. Transfer these files privately.</p>
        {replace && <p role="status">Replacement token issued. Import the new pairing file on the machine before it reconnects.</p>}
        <PairingFiles record={record} preview />
      </>}
      {action === 'pairing' && recover && !record && <form className="fields" onSubmit={submit}>
        <label>LOS address reachable by the machine
          <input name="url" type="url" maxLength={512} required defaultValue={window.location.origin} />
        </label>
        {replace ? <p>Issuing a replacement revokes the current token. Import the new pairing file to reconnect the machine.</p>
          : <label>Token from the existing pairing file
            <input name="token" type="password" autoComplete="off" maxLength={256} required />
          </label>}
        <div className="button-row">
          <button className="button primary" disabled={saving}>{saving ? 'Saving…' : replace ? 'Issue replacement token' : 'Save existing token'}</button>
          <button type="button" className="button secondary" disabled={saving} onClick={() => { setReplace(!replace); setError('') }}>
            {replace ? 'Use existing token' : 'I don’t have the token'}
          </button>
        </div>
      </form>}
      {action === 'branch' && (record ? <p role="status">Station reassigned to {record.branch_name} ({record.branch_code}). Download the updated pairing file from the station’s new branch and import it on the machine.</p>
        : <form className="fields" onSubmit={submit}>
          <p>Current branch {station.branch_name} ({station.branch_code}).</p>
          <label>Destination branch<select name="branch_code" defaultValue="" required>
            <option value="" disabled>Choose a branch</option>
            <BranchOptions branches={branches.filter(branch => branch.code !== station.branch_code)} />
          </select></label>
          <button className="button primary" disabled={saving}>{saving ? 'Reassigning…' : 'Reassign station'}</button>
        </form>)}
    </div>
  </dialog>
}

export function BranchDirectory({ branches, api, Header, Notice, onError }) {
  const [accounts, setAccounts] = useState([])
  const [query, setQuery] = useState('')
  const [branchCode, setBranchCode] = useState('')
  const [record, setRecord] = useState(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [listError, setListError] = useState('')
  useEffect(() => {
    let active = true
    api('/admin/branch-accounts').then(data => {
      if (active) setAccounts(current => {
        const byUsername = new Map([...data, ...current].map(account => [account.username, account]))
        return [...byUsername.values()]
      })
    }).catch(err => {
      if (active) { onError(err); setListError(err.message) }
    })
    return () => { active = false }
  }, [api, onError])
  async function submit(event) {
    event.preventDefault()
    const form = event.currentTarget
    const fields = Object.fromEntries(new FormData(form))
    setSaving(true)
    setError('')
    try {
      const data = await api('/admin/branch-accounts', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...fields, password: fields.password || null }),
      })
      setRecord(data)
      setAccounts(current => [...current, { branch_code: data.branch_code, username: data.username }])
      form.reset()
      setBranchCode('')
    } catch (err) {
      onError(err)
      setError(err.message)
    } finally {
      setSaving(false)
    }
  }
  const matches = branches.filter(branch => [branch.code, branch.name, branch.district_group]
    .some(value => value?.toLowerCase().includes(query.trim().toLowerCase())))
  const accountsByBranch = new Map()
  for (const account of accounts) {
    const usernames = accountsByBranch.get(account.branch_code) || []
    usernames.push(account.username)
    accountsByBranch.set(account.branch_code, usernames)
  }
  return <>
    <Header title="Branches and logins" subtitle="Browse the Tamil Nadu branch directory and issue branch administrator credentials." />
    <section className="card admin-enrollment" id="branch-account">
      <div className="card-toolbar"><h2><Plus size={19} /> Create branch login</h2></div>
      <form className="fields admin-form" onSubmit={submit}>
        <label>Assigned branch<select name="branch_code" value={branchCode} onChange={event => setBranchCode(event.target.value)} required>
          <option value="" disabled>Choose a branch</option><BranchOptions branches={branches} />
        </select></label>
        <label>Username<input name="username" autoComplete="off" minLength={3} maxLength={80} required placeholder="bm4281.admin" /></label>
        <label>Password <span className="muted">(optional)</span>
          <input name="password" type="password" autoComplete="new-password" minLength={12} maxLength={256} placeholder="Leave blank to generate one" />
        </label>
        <div className="admin-wide"><Notice>{error}</Notice>
          <button className="button primary" disabled={saving || Boolean(record)}>{saving ? 'Creating…' : 'Create login'}</button>
        </div>
      </form>
      {record && <div className="admin-download" role="status">
        <strong>{record.username} created for {record.branch_code}</strong>
        <p>Download the credentials before leaving this page. Share the file privately with the assigned branch.</p>
        <div className="button-row">
          <button className="button primary" onClick={() => downloadCsv('login-' + record.username + '.csv', record)}><ArrowDownToLine size={17} /> Download credentials CSV</button>
          <button className="button secondary" onClick={() => setRecord(null)}>Done</button>
        </div>
      </div>}
    </section>
    <section className="card">
      <div className="card-toolbar">
        <h2><Building2 size={19} /> Branch directory <small className="muted">{matches.length} of {branches.length}</small></h2>
        <label className="search"><Search size={17} /><input type="search" aria-label="Search branches" placeholder="Name, code or district group"
          value={query} onChange={event => setQuery(event.target.value)} /></label>
      </div>
      <p className="admin-source muted">Tamil Nadu directory source: July and October 2023. Coverage is partial and current codes are unverified.</p>
      <Notice>{listError}</Notice>
      <div className="table-wrap"><table>
        <thead><tr><th>Branch code</th><th>Branch name</th><th>District group</th><th>Logins</th><th><span className="sr-only">Select branch</span></th></tr></thead>
        <tbody>{matches.map(branch => <tr key={branch.code}>
          <td><strong>{branch.code}</strong></td><td>{branch.name}</td><td>{branch.district_group || '—'}</td>
          <td>{accountsByBranch.get(branch.code)?.join(', ') || '—'}</td>
          <td><a href="#branches" onClick={event => {
            event.preventDefault()
            setBranchCode(branch.code)
            document.querySelector('#branch-account select').focus()
          }}>Select branch</a></td>
        </tr>)}</tbody>
      </table></div>
      {!matches.length && <div className="empty">No matching branches.</div>}
    </section>
  </>
}
