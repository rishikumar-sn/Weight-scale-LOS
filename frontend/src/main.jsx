import React, { lazy, Suspense, useEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import {
  Video, ArrowDownToLine, ArrowLeft, ArrowRight, Building2, Camera, Check, ChevronRight, CircleAlert,
  ClipboardCheck, ClipboardList, FileText, Gem, ImagePlus, LogOut, Plus, Radio, Search, X,
} from 'lucide-react'
import { BranchDirectory, BranchOptions, MachineEnrollment, MachineSettings } from './Administration.jsx'
import { Inspection, InspectionDetail } from './Inspection.jsx'
import { CallBell, CallDirectory, CallOverlays, useCalls } from './LiveCalling.jsx'
import logo from './embsys_logo.svg'
import './styles.css'
import './remote-audit.css'
import { AuditHistory, AuditSettings } from './AuditAdministration.jsx'

const CallMedia = lazy(() => import('./CallMedia.jsx'))

const labels = {
  draft: 'Draft', active: 'Active', closed: 'Closed', queued: 'Queued',
  acknowledged: 'In capture', completed: 'Captured', cancelled: 'Cancelled', station_reset: 'Station reset',
  station_reset_confirmed: 'Staff confirmed station idle',
}
const captureLabels = {
  capture_jewellery: 'Jewellery capture', pledge: 'Pledge tare', release: 'Release tare',
}

class ApiError extends Error {
  constructor(status, message) {
    super(message)
    this.status = status
  }
}

async function api(path, options) {
  const response = await fetch('/api/v1' + path, options)
  if (response.status === 204) return null
  const data = await response.json()
  if (!response.ok) {
    const detail = Array.isArray(data.detail) ? data.detail.map(error => error.msg).join('. ') : data.detail?.message || data.detail
    throw new ApiError(response.status, detail || 'The request could not be completed.')
  }
  return data
}

function date(value, timezone, seconds = false) {
  if (!value) return '—'
  return new Intl.DateTimeFormat('en-IN', {
    timeZone: timezone, dateStyle: 'medium', timeStyle: seconds ? 'long' : 'short',
  }).format(new Date(value))
}

function elapsedTime(seconds) {
  const total = Math.abs(seconds)
  const hours = Math.floor(total / 3600)
  const minutes = Math.floor(total % 3600 / 60)
  return `${seconds < 0 ? '−' : ''}${hours} h ${minutes} m ${total % 60} s`
}

function Badge({ state, children }) {
  return <span className={'badge ' + (state || '')}><i />{children || labels[state]}</span>
}

function Notice({ children }) {
  return children ? <div className="notice" role="alert"><CircleAlert size={17} />{children}</div> : null
}

function Brand() {
  return <div className="brand"><img src={logo} alt="EMBSYS" /><b>LOS</b></div>
}

function SignIn({ onSignIn }) {
  const [error, setError] = useState('')
  const [working, setWorking] = useState(false)
  async function submit(event) {
    event.preventDefault()
    const fields = new FormData(event.currentTarget)
    setWorking(true)
    setError('')
    try {
      const { staff } = await api('/auth/login', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(Object.fromEntries(fields)),
      })
      onSignIn(staff)
    } catch (err) {
      setError(err.message)
    } finally {
      setWorking(false)
    }
  }
  return <div className="signin">
    <div className="signin-brand"><Brand /></div>
    <main className="signin-card">
      <h1>Staff sign-in</h1>
      <p className="muted">Sign in with your branch or super administrator account.</p>
      <form onSubmit={submit} className="fields">
        <label>Username<input name="username" autoComplete="username" required autoFocus /></label>
        <label>Password<input name="password" type="password" autoComplete="current-password" required /></label>
        <Notice>{error}</Notice>
        <button className="button primary" disabled={working}>{working ? 'Signing in…' : 'Sign in'}<ArrowRight size={17} /></button>
      </form>
    </main>
  </div>
}

function Header({ title, subtitle, action }) {
  return <header className="page-heading"><div><h1>{title}</h1><p>{subtitle}</p></div>{action}</header>
}

function Register({ onError, closure = false, readOnly = false, branches = [] }) {
  const [query, setQuery] = useState('')
  const [branch, setBranch] = useState('')
  const [activeOnly, setActiveOnly] = useState(false)
  const [cursor, setCursor] = useState([])
  const [data, setData] = useState(null)
  const [counts, setCounts] = useState(null)
  const [error, setError] = useState('')
  const before = cursor.at(-1)
  useEffect(() => {
    let active = true
    let request = 0
    async function load() {
      const sequence = ++request
      const params = new URLSearchParams({ q: query })
      if (closure) params.set('status', 'active')
      if (branch) params.set('branch_code', branch)
      if (activeOnly) params.set('active_only', 'true')
      if (before) params.set('before', before)
      try {
        const result = await api('/loans?' + params)
        if (active && sequence === request) {
          setData(result)
          if (result.counts) setCounts(result.counts)
          setError('')
        }
      } catch (err) {
        if (active && sequence === request) {
          onError(err)
          setError(err.message)
        }
      }
    }
    const settle = setTimeout(load, 200)
    const refresh = setInterval(load, 6000)
    return () => { active = false; clearTimeout(settle); clearInterval(refresh) }
  }, [query, before, onError, closure, branch, activeOnly])
  const loanRoute = closure ? '#closure/' : '#loan/'
  function clearResults() {
    setCursor([])
    setData(null)
    setError('')
  }
  return <>
    <Header title={closure ? 'Loan Closure' : 'Loan register'}
      subtitle={closure ? 'Find an active loan by its Loan ID or pledge packet number.' : 'Find loans and review capture evidence.'}
      action={!closure && !readOnly && <a className="button primary" href="#new"><Plus size={18} /> New loan</a>} />
    {!closure && <dl className="register-counts" aria-label="Loan totals">
      <div className="card"><dt>Active loans</dt><dd>{counts?.active.toLocaleString('en-IN') ?? '—'}</dd></div>
      <div className="card"><dt>Total loans</dt><dd>{counts?.registered.toLocaleString('en-IN') ?? '—'}</dd></div>
    </dl>}
    <section className="card register-card">
      <div className="card-toolbar">
        <h2><ClipboardList size={19} /> {closure ? 'Active loans' : 'Loans'}</h2>
        <label className="search"><Search size={17} /><input type="search" aria-label="Search loans"
          placeholder={closure ? 'Loan ID or pledge packet number' : 'Search by Loan ID, customer or branch'}
          maxLength={closure ? 160 : 120} value={query}
          onChange={event => { setQuery(event.target.value); clearResults() }} /></label>
      </div>
      {!closure && <div className="fields register-filters">
        {readOnly && <label>Branch<select value={branch} onChange={event => {
          setBranch(event.target.value); setCounts(null); clearResults()
        }}>
          <option value="">All branches</option><BranchOptions branches={branches} />
        </select></label>}
        <label>Loan status<select value={activeOnly ? 'active' : ''} onChange={event => {
          setActiveOnly(event.target.value === 'active'); clearResults()
        }}>
          <option value="">All statuses</option><option value="active">Active</option>
        </select></label>
      </div>}
      <Notice>{error}</Notice>
      <div className="table-wrap">
        <table><thead><tr><th>Loan ID</th><th>Customer</th><th>Branch</th>{!closure && <th>Pieces</th>}<th>Loan status</th>
          <th>{closure ? 'Pledge packet number' : 'Jewellery'}</th><th>Created</th><th><span className="sr-only">Open</span></th></tr></thead>
          <tbody>{data?.loans.map(loan => <tr key={loan.loan_id}>
            <td><a href={loanRoute + loan.loan_id} className="loan-id">{loan.loan_id}</a></td>
            <td className="customer">{loan.customer_name}</td>
            <td>{loan.branch_name} <small className="branch-code">{loan.branch_code}</small></td>
            {!closure && <td>{loan.declared_piece_count}</td>}
            <td><Badge state={loan.status} /></td>
            {closure ? <td>{loan.pledge_packet_number || '—'}</td> :
              <td>{loan.job_status ? <Badge state={loan.job_status} /> : <span className="muted">Pending</span>}
                {loan.synthetic && <small className="table-demo">Synthetic</small>}</td>}
            <td className="muted">{date(loan.created_at, loan.timezone)}</td>
            <td><a className="icon-button" aria-label={'Open loan ' + loan.loan_id} href={loanRoute + loan.loan_id}><ChevronRight size={18} /></a></td>
          </tr>)}</tbody>
        </table>
      </div>
      {!data?.loans.length && !error && <div className="empty"><ClipboardList size={28} /><strong>{!data ? 'Loading loans…' : query ? 'No matching loans' : closure || activeOnly ? 'No active loans' : 'No loans yet'}</strong>
        {data && !query && !closure && !readOnly && !activeOnly && <a href="#new">Create your first loan <ArrowRight size={15} /></a>}
      </div>}
      {(cursor.length > 0 || data?.next_before) && <footer className="pagination">
        <button className="button secondary" disabled={!cursor.length} onClick={() => setCursor(cursor.slice(0, -1))}>Previous</button>
        <span>Page {cursor.length + 1}</span>
        <button className="button secondary" disabled={!data?.next_before} onClick={() => setCursor([...cursor, data.next_before])}>Next</button>
      </footer>}
    </section>
  </>
}

const photoTypes = '.jpg,.jpeg,.png,.webp,.avif,.heic,.heif,.bmp,.gif,.tif,.tiff'
const maxPhotoBytes = 12 * 1024 * 1024

function PhotoField({ file, setFile }) {
  const [preview, setPreview] = useState('')
  const [previewUnavailable, setPreviewUnavailable] = useState(false)
  const [camera, setCamera] = useState(null)
  const [cameraReady, setCameraReady] = useState(false)
  const [error, setError] = useState('')
  const [opening, setOpening] = useState(false)
  const video = useRef(null)
  const picker = useRef(null)
  const mounted = useRef(false)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  useEffect(() => {
    setPreviewUnavailable(false)
    if (!file) { setPreview(''); return }
    const url = URL.createObjectURL(file)
    setPreview(url)
    return () => URL.revokeObjectURL(url)
  }, [file])
  useEffect(() => {
    setCameraReady(false)
    if (!camera) return
    video.current.srcObject = camera
    return () => camera.getTracks().forEach(track => track.stop())
  }, [camera])

  async function startCamera() {
    setError('')
    if (!window.isSecureContext) {
      setError('Open LOS over HTTPS to use this device’s camera.')
      return
    }
    if (!navigator.mediaDevices?.getUserMedia) {
      setError('Camera access is unavailable in this browser.')
      return
    }
    setOpening(true)
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: 'user' } }, audio: false })
      if (mounted.current) setCamera(stream)
      else stream.getTracks().forEach(track => track.stop())
    } catch (err) {
      if (mounted.current) {
        if (err.name === 'NotFoundError') {
          setError('No camera detected.')
        } else if (err.name === 'NotAllowedError') {
          setError('Allow camera access in your browser settings and try again.')
        } else {
          setError('Could not open the camera. Check that it is connected and available, then try again.')
        }
      }
    } finally {
      if (mounted.current) setOpening(false)
    }
  }
  function takePhoto() {
    const source = video.current
    if (!source?.videoWidth) return
    const canvas = document.createElement('canvas')
    const scale = Math.min(1, 2048 / Math.max(source.videoWidth, source.videoHeight))
    canvas.width = Math.round(source.videoWidth * scale)
    canvas.height = Math.round(source.videoHeight * scale)
    canvas.getContext('2d').drawImage(source, 0, 0)
    canvas.toBlob(blob => {
      if (!mounted.current || video.current !== source) return
      if (blob) setFile(new File([blob], 'customer.jpg', { type: 'image/jpeg' }))
      else setError('Could not save the camera photo. Try again.')
      if (blob) setCamera(null)
    }, 'image/jpeg', 0.9)
  }
  function choose(event) {
    const next = event.target.files[0]
    event.target.value = ''
    if (!next) return
    if (!next.size || next.size > maxPhotoBytes) {
      setError('Choose a non-empty photo up to 12 MB.')
      return
    }
    setError('')
    setFile(next)
    setCamera(null)
  }
  return <div className="photo-field">
    <div className="field-title">Customer face photo <small>Optional</small></div>
    <div className="upload-box">
      {preview && !previewUnavailable
        ? <img className="preview" src={preview} alt="Selected customer photo" onError={() => setPreviewUnavailable(true)} />
        : <div className="upload-icon"><ImagePlus size={22} /></div>}
      <div><strong>{file ? file.name : 'Attach a photo'}</strong>
        <p>JPG, JPEG, PNG, WebP, AVIF, HEIC/HEIF, BMP, GIF or TIFF · up to 12 MB</p>
        {previewUnavailable && <p>The photo will display after you create the draft.</p>}
      </div>
      <div className="upload-actions">
        <input ref={picker} type="file" accept={photoTypes} hidden onChange={choose} />
        <button type="button" className="button secondary" onClick={() => picker.current.click()}>Choose file</button>
        <button type="button" className="button secondary" disabled={Boolean(camera) || opening}
          onClick={startCamera}><Camera size={16} /> {opening ? 'Opening…' : 'Use camera'}</button>
        {file && <button type="button" className="icon-button" aria-label="Remove photo" onClick={() => setFile(null)}><X size={18} /></button>}
      </div>
    </div>
    {camera && <div className="camera-preview">
      <video ref={video} aria-label="Customer camera preview" autoPlay playsInline muted onLoadedData={() => setCameraReady(true)} />
      <div className="button-row"><button type="button" className="button primary" onClick={takePhoto} disabled={!cameraReady}>Take photo</button>
        <button type="button" className="button secondary" onClick={() => setCamera(null)}>Cancel camera</button></div>
    </div>}
    <Notice>{error}</Notice>
  </div>
}

function NewLoan({ branches, openLoan, onError }) {
  const [file, setFile] = useState(null)
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  async function create(event) {
    event.preventDefault()
    const fields = new FormData(event.currentTarget)
    if (file) fields.set('customer_photo', file)
    setSaving(true)
    setError('')
    try {
      const loan = await api('/loans', { method: 'POST', body: fields })
      openLoan(loan.loan_id)
    } catch (err) {
      onError(err)
      setError(err.message)
    } finally {
      setSaving(false)
    }
  }
  return <>
    <Header title="New loan" subtitle="Create a draft before sending jewellery capture to the station." />
    <section className="card form-card">
      <div className="card-toolbar"><h2><ClipboardList size={19} /> Loan details</h2></div>
      <form className="fields" onSubmit={create}>
        <label>Branch<select name="branch_code" required defaultValue={branches.length === 1 ? branches[0].code : ''}>
          <option value="" disabled>Select a branch</option>
          {branches.map(branch => <option key={branch.code} value={branch.code}>{branch.name} ({branch.code})</option>)}
        </select></label>
        <label>Customer name<input name="customer_name" required maxLength={120} autoComplete="off" placeholder="Enter customer name" /></label>
        <label>Declared jewellery count<input className="count-input" name="declared_piece_count" type="text" inputMode="numeric"
          required pattern="(?!0+$)[0-9]{1,3}" title="Enter a positive count using up to three digits."
          onChange={event => { event.currentTarget.value = event.currentTarget.value.replace(/[^0-9]/g, '') }} /></label>
        <PhotoField file={file} setFile={setFile} />
        <Notice>{error || (!branches.length && 'Your account has no assigned branches.')}</Notice>
        <div className="form-end">
          <a className="button secondary" href="#register">Cancel</a>
          <button className="button primary" disabled={saving || !branches.length}>
            {saving ? 'Creating…' : 'Create draft'}<ArrowRight size={17} />
          </button>
        </div>
      </form>
    </section>
  </>
}

function JobPanel({ capture, timezone, station, start, cancel, confirmIdle, sending, chooseStation, operation = 'capture_jewellery', readOnly = false }) {
  const status = capture.job?.status
  const tare = operation !== 'capture_jewellery'
  const pendingReset = capture.job?.reset_pending
  const canStart = !status || status === 'cancelled'
  const canCancel = ['queued', 'acknowledged'].includes(status)
  const Icon = tare ? ClipboardList : Gem
  const captureLabel = tare ? `Capture ${operation === 'release' ? 'Release' : 'Pledge'} Tare` : 'Capture Jewellery'
  const statusText = {
    completed: 'Evidence received',
    acknowledged: tare ? 'Waiting for a verified packet capture' : 'Station is capturing jewellery',
    queued: 'Waiting for station acknowledgement',
    cancelled: pendingReset ? 'Waiting for the station to return to idle' : 'Request cancelled',
  }
  return <section className="card capture-card">
    <div className="card-toolbar"><h2><Icon size={19} /> {captureLabels[operation]}</h2>{status && <Badge state={status}>{tare && status === 'completed' ? 'Verified' : undefined}</Badge>}</div>
    <div className="capture-body">
      <div className="capture-icon"><Icon size={24} /></div>
      <div className="capture-info">
        <strong>{statusText[status] || (readOnly ? 'Capture pending' : 'Ready to request capture')}</strong>
        {!readOnly && operation === 'release' && status === 'acknowledged' && <p>For a rejected capture, correct the evidence at the station and retry this job.</p>}
        {!readOnly && pendingReset && <p>Exit the cancelled capture at the machine. Confirm idle once the normal screen is visible.</p>}
        <p>{(canStart && !pendingReset ? station?.id : capture.job?.station_id || station?.id) || (chooseStation ? 'Choose the station for this capture.' : 'Station unavailable.')}
          {station && <> · {station.online ? 'Online' : 'Offline'}{canStart && station.loan_id && !pendingReset ? ' · Busy' : ''}</>}</p>
      </div>
      {!readOnly && canStart && <button className="button primary" onClick={start} disabled={sending || !station || pendingReset}>
        <Camera size={17} />{sending ? 'Sending…' : captureLabel}</button>}
      {!readOnly && canCancel && <button className="button secondary cancel-request" onClick={() => cancel(capture.job)} disabled={sending}>
        <X size={17} />{status === 'queued' ? 'Cancel request' : 'Revoke request'}</button>}
      {!readOnly && pendingReset && <button className="button secondary" onClick={() => confirmIdle(capture.job)} disabled={sending}>
        <Check size={17} />Confirm station idle</button>}
    </div>
    {capture.history.length > 0 && <ol className="timeline">
      {capture.history.map(event => <li key={event.id}><span className="timeline-dot">
        {event.status === 'cancelled' ? <X size={13} /> : <Check size={13} />}</span>
        <div><strong>{labels[event.status]}</strong><span>{event.operator_name || event.station_id}</span></div>
        <time dateTime={event.occurred_at}>{date(event.occurred_at, timezone)}</time></li>)}
    </ol>}
    {tare && capture.result && <TareEvidence result={capture.result} timezone={timezone} operation={operation} />}
  </section>
}

function TareEvidence({ result, timezone, operation }) {
  const verification = {
    MATCH: 'Matched',
    BARCODE_ONLY: 'Barcode recognized',
    OCR_ONLY: 'Printed packet number recognized',
    QR_ONLY: 'QR code recognized',
  }[result.verification_result]
  return <div className="pledge-evidence">
    <div>
      <a href={result.photo_url} target="_blank" rel="noreferrer">
        <img src={result.photo_url} alt={operation === 'release' ? 'Verified release packet' : 'Verified pledge packet'} loading="lazy" />
      </a>
    </div>
    <div>
      <dl className="pledge-details">
        <div><dt>Packet weight</dt><dd>{Number(result.weight_g).toFixed(3)} g</dd></div>
        <div><dt>Captured</dt><dd><time dateTime={result.captured_at}>{date(result.captured_at, timezone, true)}</time></dd></div>
        <div><dt>Packet number</dt><dd>{result.packet_id}</dd></div>
        {result.barcode && <div><dt>Barcode</dt><dd>{result.barcode}</dd></div>}
        {result.printed_packet_number && <div><dt>Printed packet number</dt><dd>{result.printed_packet_number}</dd></div>}
        {result.qr_code && <div><dt>QR code</dt><dd>{result.qr_code}</dd></div>}
        <div><dt>Verification</dt><dd><Badge state="completed">{verification}</Badge></dd></div>
      </dl>
    </div>
  </div>
}

function LoanTiming({ timing, timezone }) {
  const { pledge_captured_at: pledge, release_captured_at: release, elapsed_seconds: elapsed } = timing
  return <section className="card">
    <div className="card-toolbar"><h2>Loan timing</h2></div>
    <dl className="summary loan-timing">
      <div><dt>Pledge captured</dt><dd><time dateTime={pledge}>{date(pledge, timezone, true)}</time></dd></div>
      <div><dt>Release captured</dt><dd>{release ? <time dateTime={release}>{date(release, timezone, true)}</time> : 'Pending'}</dd></div>
      <div><dt>Elapsed from pledge to release</dt><dd>{elapsed == null ? 'Pending release' : elapsedTime(elapsed)}</dd></div>
    </dl>
  </section>
}

function Evidence({ result, timezone }) {
  const groups = [...result.group_photos].sort((first, second) => Date.parse(second.captured_at) - Date.parse(first.captured_at))
  const weighedGroups = groups.filter(group => group.combined_weight_g != null)
  const latestWeighedGroup = weighedGroups[0]
  return <section className="card evidence-card">
    <div className="card-toolbar">
      <h2><Gem size={19} /> Jewellery evidence</h2>
      <a className="button secondary" href={result.station_pdf_url} download><ArrowDownToLine size={17} /> Original jewellery PDF</a>
    </div>
    {result.synthetic && <div className="synthetic-banner">Synthetic evidence · Station simulator</div>}
    <div className="evidence-weight">
      <span>{weighedGroups.length > 1 ? 'Total weight from latest weighed group photo' : 'Total weight from group photo'}</span>
      <strong>{latestWeighedGroup ? `${Number(latestWeighedGroup.combined_weight_g).toFixed(3)} g` : 'Not reported'}</strong>
    </div>
    <div className="group-block"><h3>{groups.length > 1 ? 'Group photos' : 'Group photo'}</h3><div className="group-grid">
      {groups.map((group, index) => <figure key={group.photo_url}>
        <a href={group.photo_url} target="_blank" rel="noreferrer"><img src={group.photo_url} alt={'Jewellery group photo ' + (index + 1)} loading="lazy" /></a>
        <figcaption>{date(group.captured_at, timezone)}{group.combined_weight_g != null && <> · {Number(group.combined_weight_g).toFixed(3)} g combined</>}</figcaption>
      </figure>)}
    </div></div>
    <div className="table-wrap"><table className="jewel-register" aria-label="Individual jewel register">
      <thead><tr><th scope="col">Item</th><th scope="col">Image</th><th scope="col">Jewellery type</th><th scope="col">Weight</th><th scope="col">Captured</th></tr></thead>
      <tbody>{result.items.map(item => <tr key={item.item_number}>
        <th scope="row">J{item.item_number}</th>
        <td className="jewel-image"><a className="thumbnail-link" href={item.photo_url} target="_blank" rel="noreferrer" aria-label={'Open item photo for J' + item.item_number}>
          <img src={item.photo_url + '?preview=true'} alt={'Jewellery item J' + item.item_number} loading="lazy" />
        </a></td>
        <td className="jewel-type">{item.jewellery_type}</td>
        <td className="jewel-weight">{Number(item.weight_g).toFixed(3)} g</td>
        <td className="jewel-captured"><time dateTime={item.captured_at}>{date(item.captured_at, timezone)}</time></td>
      </tr>)}</tbody>
    </table></div>
  </section>
}

function LoanVideo({ video }) {
  const [playbackError, setPlaybackError] = useState(false)
  return <div className="loan-video">
    <video aria-label="Loan capture video" controls playsInline preload="metadata"
      src={video.media_url + '&revision=' + video.report_revision}
      onError={() => setPlaybackError(true)} onLoadedMetadata={() => setPlaybackError(false)} />
    <Notice>{playbackError && 'The recording could not be played in this browser. You can download it below.'}</Notice>
    <a className="button secondary" href={video.download_url} download><ArrowDownToLine size={17} /> Download video</a>
  </div>
}

function Detail({ id, stations, onError, closureView, readOnly }) {
  const [loan, setLoan] = useState(null)
  const [selectedStationId, setSelectedStationId] = useState(null)
  const [error, setError] = useState('')
  const [actionError, setActionError] = useState('')
  const [sending, setSending] = useState(false)
  const requestNumber = useRef(0)
  useEffect(() => {
    let active = true
    async function refresh() {
      const sequence = ++requestNumber.current
      try {
        const data = await api('/loans/' + id)
        if (active && sequence === requestNumber.current) { setLoan(data); setError('') }
      } catch (err) {
        if (active && sequence === requestNumber.current) { onError(err); setError(err.message) }
      }
    }
    refresh()
    const interval = setInterval(refresh, 3000)
    return () => { active = false; clearInterval(interval) }
  }, [id, onError])
  async function submit(operation, body) {
    setSending(true)
    setActionError('')
    try {
      await api('/loans/' + id + '/' + operation, {
        method: 'POST',
        ...(body && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
      })
      const sequence = ++requestNumber.current
      const data = await api('/loans/' + id)
      if (sequence === requestNumber.current) setLoan(data)
    } catch (err) {
      onError(err)
      setActionError(err.message)
    } finally {
      setSending(false)
    }
  }
  function closeLoan() {
    if (window.confirm(`Close loan ${id} for pledge packet ${loan.pledge.result.packet_id}?`)) {
      submit('close', { confirmed: true })
    }
  }
  function cancelCapture(job) {
    const action = job.status === 'queued' ? 'Cancel' : 'Revoke'
    if (window.confirm(`${action} ${captureLabels[job.operation].toLowerCase()} for loan ${id} (${loan.customer_name})?`)) {
      submit(`jobs/${job.job_id}/cancel`)
    }
  }
  function confirmStationIdle(job) {
    if (window.confirm(`Has station ${job.station_id} exited the cancelled ${captureLabels[job.operation].toLowerCase()} for loan ${id} and returned to its normal idle screen?`)) {
      submit(`jobs/${job.job_id}/confirm-station-idle`, { confirmed: true })
    }
  }
  const reportUrl = '/api/v1/loans/' + id + '/report.pdf'
  const branchStations = stations.filter(row => row.branch_code === loan?.branch_code)
  const canRequestJewellery = loan?.status === 'draft' &&
    (!loan.job || (loan.job.status === 'cancelled' && !loan.job.reset_pending))
  const selectedStation = branchStations.length === 1 ? branchStations[0] :
    branchStations.find(row => row.id === (selectedStationId ?? loan?.job?.station_id))
  const stationFor = job => stations.find(row => row.id === job?.station_id)
  const pledgeStation = loan?.pledge?.job
  const canRetryPledge = pledgeStation?.status === 'cancelled' && !pledgeStation.reset_pending
  const canClose = loan?.status === 'active' && loan.release?.job.status === 'completed' && loan.release.result
  return <>
    <a className="back" href={closureView ? '#closure' : '#register'}><ArrowLeft size={17} /> {closureView ? 'Loan Closure' : 'Loan register'}</a>
    <Header title={'Loan ' + id} subtitle={loan ? loan.customer_name : 'Loan details'}
      action={loan && <Badge state={loan.status} />} />
    <Notice>{error || actionError}</Notice>
    {loan ? <>
      <section className="card">
        <div className="summary">
          <div><span>Branch</span><strong>{loan.branch_name} ({loan.branch_code})</strong></div>
          <div><span>Declared jewellery</span><strong>{loan.declared_piece_count} {loan.declared_piece_count === 1 ? 'piece' : 'pieces'}</strong></div>
          <div><span>Created</span><strong>{date(loan.created_at, loan.timezone)}</strong></div>
          {loan.customer_photo_url && <a className="thumbnail-link" href={loan.customer_photo_url} target="_blank" rel="noreferrer">
            <img src={loan.customer_photo_url} alt="Customer face photo" /></a>}
        </div>
        <div className="report-actions button-row">
          <a className="button secondary" href={reportUrl} target="_blank" rel="noreferrer"><FileText size={17} /> View LOS report</a>
          <a className="button secondary" href={reportUrl + '?download=true'} download><ArrowDownToLine size={17} /> Download LOS report</a>
          {loan.station_report && <a className="button secondary" href={loan.station_report.station_pdf_url} download><ArrowDownToLine size={17} /> Latest station PDF</a>}
        </div>
      </section>
      <section className="card" aria-labelledby="loan-video-heading">
        <div className="card-toolbar">
          <h2 id="loan-video-heading">Loan capture video</h2>
          <div role="status"><Badge state={loan.loan_video ? 'ok' : 'waiting'}>
            {loan.loan_video ? 'Video received' : 'Video pending'}
          </Badge></div>
        </div>
        {loan.loan_video && <LoanVideo key={loan.loan_video.job_id + ':' + loan.loan_video.report_revision} video={loan.loan_video} />}
      </section>
      {loan.tare_timing?.pledge_captured_at && <LoanTiming timing={loan.tare_timing} timezone={loan.timezone} />}
      {!readOnly && canRequestJewellery && branchStations.length > 1 && <section className="card fields">
        <label>
          <span>Jewellery capture station</span>
          <select value={selectedStation?.id || ''} onChange={event => setSelectedStationId(event.target.value)} disabled={sending}>
            <option value="">Choose a station</option>
            {branchStations.map(row => <option key={row.id} value={row.id}>
              {row.id} · {row.name} · {row.online ? 'Online' : 'Offline'}{row.job_id ? ' · Busy' : ''}
            </option>)}
          </select>
        </label>
      </section>}
      {(loan.job || (!readOnly && loan.status === 'draft')) && <JobPanel readOnly={readOnly} capture={loan} timezone={loan.timezone}
        station={canRequestJewellery ? selectedStation : stationFor(loan.job)}
        chooseStation={!readOnly && branchStations.length > 1}
        start={() => submit('capture-jewellery', { station_id: selectedStation.id })}
        cancel={cancelCapture} confirmIdle={confirmStationIdle} sending={sending} />}
      {(loan.pledge || (!readOnly && loan.status === 'draft' && loan.job?.status === 'completed' && loan.result)) &&
        <JobPanel readOnly={readOnly} capture={loan.pledge || { history: [] }} timezone={loan.timezone}
          station={stationFor(!pledgeStation || canRetryPledge ? loan.job : pledgeStation)}
          start={() => submit('capture-pledge-tare')} cancel={cancelCapture} confirmIdle={confirmStationIdle} sending={sending} operation="pledge" />}
      {(loan.release || (!readOnly && loan.status === 'active' && loan.pledge?.result)) &&
        <JobPanel readOnly={readOnly} capture={loan.release || { history: [] }} timezone={loan.timezone}
          station={stationFor(loan.release?.job || loan.pledge?.job)}
          start={() => submit('capture-release-tare')} cancel={cancelCapture} confirmIdle={confirmStationIdle} sending={sending} operation="release" />}
      {((!readOnly && loan.status === 'active') || loan.closure) && <section className="card">
        <div className="card-toolbar">
          <h2><Check size={19} /> Loan closure</h2>
          {!readOnly && loan.status === 'active' && <button className="button primary" onClick={closeLoan}
            disabled={sending || !canClose}>Close Loan</button>}
        </div>
        <div className="capture-body">
          {loan.closure ? <span>Closed by {loan.closure.closed_by_name} on {date(loan.closure.closed_at, loan.timezone)}.</span>
            : <span>{loan.release?.result ? 'Release verified. Confirm closure in LOS.' : 'Verified release tare is required before closing this loan.'}</span>}
        </div>
      </section>}
      {loan.result && <Evidence result={loan.result} timezone={loan.timezone} />}
    </> : !error && <p className="muted">Loading loan…</p>}
  </>
}

function Stations({ stations, branches, isSuperAdmin, onSaved }) {
  const [branch, setBranch] = useState('')
  const [settings, setSettings] = useState(null)
  const visible = branch ? stations.filter(station => station.branch_code === branch) : stations
  return <>
    <Header title="Stations" subtitle="Check station connectivity and current capture assignments." />
    {isSuperAdmin && <MachineEnrollment branches={branches} api={api} Notice={Notice} onError={resetSession} onSaved={onSaved} />}
    <section className="card">
      <div className="card-toolbar"><h2><Radio size={19} /> Registered stations</h2></div>
      {isSuperAdmin && <div className="fields register-filters">
        <label>Branch<select value={branch} onChange={event => setBranch(event.target.value)}>
          <option value="">All branches</option><BranchOptions branches={branches} />
        </select></label>
      </div>}
      <div className="table-wrap"><table>
        <thead><tr><th>Station</th><th>Serial number</th><th>Branch</th><th>Connection</th><th>Current assignment</th><th>Last check-in</th>
          {isSuperAdmin && <th>Manage</th>}
        </tr></thead>
        <tbody>{visible.map(station => <tr key={station.id}>
          <td><strong>{station.name}</strong><small className="station-id">{station.id}{isSuperAdmin && <> · <a href={'#inspection/' + encodeURIComponent(station.id)}>Inspect</a></>}</small></td>
          <td>{station.serial_number || '—'}</td>
          <td>{station.branch_name} <small className="branch-code">{station.branch_code}</small></td>
          <td><Badge state={station.enabled && station.online ? 'online' : 'offline'}>{!station.enabled ? 'Disabled' : station.online ? 'Online' : 'Offline'}</Badge></td>
          <td>{station.loan_id ? <><a className="loan-id" href={'#loan/' + station.loan_id}>{station.loan_id}</a> <Badge state={station.job_status}>{station.reset_pending ? 'Reset pending' : undefined}</Badge>
            <small className="station-id">{captureLabels[station.job_operation]}</small></> : <span className="muted">Idle</span>}</td>
          <td>{date(station.last_seen_at, station.timezone)}</td>
          {isSuperAdmin && <td><div className="button-row">
            <button className="button secondary" onClick={() => setSettings({ action: 'pairing', station })}>Pairing files</button>
            <button className="button secondary" onClick={() => setSettings({ action: 'branch', station })}>Reassign</button>
          </div></td>}
        </tr>)}</tbody>
      </table></div>
      {!visible.length && <div className="empty">No stations are registered for this selection.</div>}
    </section>
    {settings && <MachineSettings {...settings} branches={branches} api={api} Notice={Notice}
      onError={resetSession} onSaved={onSaved} onClose={() => setSettings(null)} />}
  </>
}

const branchNavigation = [
  ['register', ClipboardList, 'Loan register'], ['new', Plus, 'New loan'],
  ['closure', Check, 'Loan Closure'], ['stations', Radio, 'Stations'],
]
const adminNavigation = [
  ['register', ClipboardList, 'Loan register'], ['branches', Building2, 'Branches and logins'],
  ['stations', Radio, 'Stations'], ['inspection', ClipboardCheck, 'Inspection'],
]
const readRoute = () => window.location.hash.slice(1) || 'register'
const resetSession = err => { if (err.status === 401) window.dispatchEvent(new Event('session-expired')) }

function Workspace({ user, onSignOut }) {
  const [route, setRoute] = useState(readRoute)
  const [branches, setBranches] = useState(null)
  const [stations, setStations] = useState([])
  const [error, setError] = useState('')
  const [refresh, setRefresh] = useState(0)
  const isSuperAdmin = user.role === 'super_admin'
  const callManager = useCalls(api, resetSession)
  const navigation = [...(isSuperAdmin ? adminNavigation : branchNavigation)]
  if (callManager.enabled) navigation.push(['calls', Video, 'Live Video Calling'])
  if (callManager.remoteAudit) {
    navigation.push(['audit-history', ClipboardCheck, 'Remote Audit History'])
    if (isSuperAdmin) navigation.push(['audit-settings', ClipboardList, 'Remote Audit Settings'])
  }
  const isCallHistory = route === 'call-history' && callManager.enabled
  useEffect(() => {
    const listener = () => { setRoute(readRoute()); window.scrollTo(0, 0) }
    window.addEventListener('hashchange', listener)
    return () => window.removeEventListener('hashchange', listener)
  }, [])
  useEffect(() => {
    let active = true
    async function load() {
      try {
        const [branchList, stationList] = await Promise.all([api('/branches'), api('/stations')])
        if (active) { setBranches(branchList); setStations(stationList); setError('') }
      } catch (err) {
        if (active) { resetSession(err); setError(err.message) }
      }
    }
    load()
    const interval = setInterval(load, 5000)
    return () => { active = false; clearInterval(interval) }
  }, [refresh])
  async function signOut() {
    try {
      await api('/auth/logout', { method: 'POST' })
      onSignOut()
    } catch (err) {
      resetSession(err)
      setError(err.message)
    }
  }
  const match = /^(loan|closure)\/(\d{8}|[A-Za-z0-9_-]{1,32}-\d{2}-\d{6})$/.exec(route)
  const detailRoute = match && (match[1] === 'loan' || !isSuperAdmin) ? match : null
  const inspectionRoute = isSuperAdmin && /^inspection\/([^/]+)$/.exec(route)
  const inspectionProps = { api, onError: resetSession, Header, Notice, Badge, date, elapsedTime }
  const selected = inspectionRoute ? 'inspection' : detailRoute ? (detailRoute[1] === 'closure' ? 'closure' : 'register') : isCallHistory ? 'calls' : route
  const current = navigation.find(([key]) => key === selected)?.[2] || 'Loan register'
  const userInitials = user.name.split(/\s+/).slice(0, 2).map(word => word[0]).join('')
  const openLoan = id => { window.location.hash = 'loan/' + id }
  return <div className="workspace">
    <aside className="sidebar">
      <a href="#register" aria-label="EMBSYS LOS home"><Brand /></a>
      <nav aria-label="Workspace">{navigation.map(([key, Icon, label]) => <a key={key} href={'#' + key}
        className={selected === key ? 'current' : ''} aria-current={selected === key ? 'page' : undefined}><Icon size={19} />{label}</a>)}</nav>
      <div className="account"><span className="avatar">{userInitials}</span><div><strong>{user.name}</strong><span>{user.username}</span></div>
        <button className="icon-button" onClick={signOut} title="Sign out" aria-label="Sign out"><LogOut size={18} /></button></div>
    </aside>
    <div className="app-body">
      <div className="topbar"><span>{current}</span><div className="topbar-branch">
        {isSuperAdmin && <span className="topbar-code">All branches</span>}
        {!isSuperAdmin && branches?.length === 1 && <><span className="topbar-branch-name">{branches[0].name}</span><span className="topbar-code">{branches[0].code}</span></>}<CallBell manager={callManager} /></div></div>
      <main className="content">
        <Notice>{error}</Notice>
        {selected === 'calls' && callManager.enabled && <CallDirectory key={route} manager={callManager}
          history={isCallHistory} api={api} branches={branches || []} />}
        {route === 'audit-history' && callManager.remoteAudit && <AuditHistory api={api} user={user} />}
        {route === 'audit-settings' && callManager.remoteAudit && isSuperAdmin && <AuditSettings api={api} />}
        {selected === 'new' && !isSuperAdmin && (branches ? <NewLoan branches={branches} openLoan={openLoan} onError={resetSession} /> : <p>Loading branches…</p>)}
        {selected === 'stations' && (branches ? <Stations stations={stations} branches={branches} isSuperAdmin={isSuperAdmin}
          onSaved={() => setRefresh(value => value + 1)} /> : <p>Loading stations…</p>)}
        {selected === 'branches' && isSuperAdmin && (branches ? <BranchDirectory branches={branches} api={api} Header={Header}
          Notice={Notice} onError={resetSession} /> : <p>Loading branches…</p>)}
        {route === 'inspection' && isSuperAdmin && (branches ? <Inspection branches={branches} {...inspectionProps} /> : <p>Loading branches…</p>)}
        {inspectionRoute && <InspectionDetail key={route} stationKey={inspectionRoute[1]} {...inspectionProps} />}
        {detailRoute && <Detail key={route} id={detailRoute[2]} closureView={selected === 'closure'} stations={stations}
          onError={resetSession} readOnly={isSuperAdmin} />}
        {route === 'closure' && !isSuperAdmin && <Register key="closure" onError={resetSession} closure />}
        {!detailRoute && !inspectionRoute && !isCallHistory && (route === 'register' || !navigation.some(([key]) => key === route)) &&
          <Register key="register" onError={resetSession} readOnly={isSuperAdmin} branches={branches || []} />}
      </main>
    </div>
    <CallOverlays manager={callManager} MediaScreen={WorkspaceCallMedia} />
  </div>
}

function WorkspaceCallMedia(props) {
  return <Suspense fallback={<div className="initial" role="status">Opening call controls…</div>}>
    <CallMedia {...props} api={api} />
  </Suspense>
}

function App() {
  const [user, setUser] = useState(undefined)
  useEffect(() => {
    let active = true
    api('/auth/me').then(staff => { if (active) setUser(staff) }).catch(() => { if (active) setUser(null) })
    const expire = () => setUser(null)
    window.addEventListener('session-expired', expire)
    return () => { active = false; window.removeEventListener('session-expired', expire) }
  }, [])
  if (user === undefined) return <div className="initial"><Brand /><p>Opening workspace…</p></div>
  if (!user) return <SignIn onSignIn={setUser} />
  return <Workspace user={user} onSignOut={() => setUser(null)} />
}

createRoot(document.getElementById('root')).render(<App />)
