import React, { useEffect, useRef, useState } from 'react'
import { ConnectionState, Room, RoomEvent, Track } from 'livekit-client'
import { Camera, ClipboardCheck, Maximize, Maximize2, MessageSquare, Mic, MicOff, Minimize, PhoneOff, Settings, Volume2, VolumeX, X } from 'lucide-react'
import { callJSON } from './LiveCalling.jsx'
import { AuditPanel, CallChat, WeightIndicator, useRemoteAudit } from './RemoteAudit.jsx'

function tracks(room, call) {
  const station = 'station:' + call.station_id
  const operator = room.getParticipantByIdentity(station + ':ui')
  const camera = call.media_mode === 'backend_camera' ? room.getParticipantByIdentity(station + ':camera') : operator
  const video = camera?.getTrackPublication(Track.Source.Camera)
  const audio = operator?.getTrackPublication(Track.Source.Microphone)
  return { video: video?.videoTrack, audio: audio?.audioTrack,
    videoSid: video?.trackSid, audioSid: audio?.trackSid, camera }
}

function CallControl({ label, children, danger, ...props }) {
  return <span className="call-control">
    <button type="button" className={'button call-control-button ' + (danger ? 'danger' : 'secondary')}
      aria-label={label} {...props}>{children}</button>
    <span className="call-control-hint" aria-hidden="true">{label}</span>
  </span>
}

export default function CallMedia({ call, manager, api }) {
  const dialog = useRef(null)
  const shell = useRef(null)
  const frame = useRef(null)
  const testbed = useRef(null)
  const audioElement = useRef(null)
  const auditTab = useRef(null)
  const chatTab = useRef(null)
  const auditControl = useRef(null)
  const chatControl = useRef(null)
  const roomRef = useRef(null)
  const settings = useRef({ microphone: '', speaker: '', muted: false, silent: false })
  const callRef = useRef(call)
  callRef.current = call
  const [joining, setJoining] = useState(false)
  const [muted, setMuted] = useState(false)
  const [silent, setSilent] = useState(false)
  const [settingsOpen, showSettings] = useState(false)
  const [fullscreen, setFullscreen] = useState(false)
  const [activePanel, setActivePanel] = useState(() => window.matchMedia('(max-width: 760px)').matches ? 'audit' : 'chat')
  const [selectedLoan, selectLoan] = useState(null)
  const [inputs, setInputs] = useState([])
  const [outputs, setOutputs] = useState([])
  const [deviceIds, setDeviceIds] = useState({ microphone: '', speaker: '' })
  const [permission, setPermission] = useState('Microphone permission has not been requested')
  const [state, setState] = useState('Connecting')
  const audit = useRemoteAudit(call, manager, api, state === 'Reconnecting')
  const [issue, setIssue] = useState('')
  const [audioBlocked, setAudioBlocked] = useState(false)
  const [quality, setQuality] = useState('Waiting for video')
  const [level, setLevel] = useState(0)
  const [elapsed, setElapsed] = useState(0)
  const [hasVideo, setHasVideo] = useState(false)
  const callId = call.call_id
  const ending = call.status === 'ENDING'
  const callError = issue || manager.error || (activePanel !== 'audit' ? audit.error : '')
  const outputSwitch = typeof HTMLMediaElement.prototype.setSinkId === 'function'

  useEffect(() => {
    dialog.current.showModal()
    const update = () => setFullscreen(document.fullscreenElement === shell.current)
    document.addEventListener('fullscreenchange', update)
    return () => document.removeEventListener('fullscreenchange', update)
  }, [])

  useEffect(() => {
    const tick = () => setElapsed(call.connected_at
      ? Math.max(0, Math.floor((Date.now() + (call.clockOffset || 0) - Date.parse(call.connected_at)) / 1000)) : 0)
    tick()
    const interval = setInterval(tick, 1000)
    return () => clearInterval(interval)
  }, [call.connected_at, call.clockOffset])

  useEffect(() => {
    if (!joining || ending) return
    if (!navigator.locks || !navigator.mediaDevices) {
      setIssue('Open LOS in a supported browser over HTTPS to use a microphone.')
      setJoining(false)
      return
    }
    let stopped = false
    let unlock
    let retry
    let reporting
    let meter
    let session
    let attachedVideo
    let attachedAudio
    let reconnecting = false
    const reportPath = '/calls/' + callId + '/media-status'
    const videoElement = frame.current
    const speakerElement = audioElement.current
    const report = async forcedState => {
      if (stopped || !session) return
      const remote = tracks(session, callRef.current)
      const roomState = session.state === ConnectionState.Connected ? 'connected'
        : session.state === ConnectionState.Disconnected ? 'disconnected'
          : session.state === ConnectionState.Connecting ? 'connecting' : 'reconnecting'
      try {
        await api(reportPath, callJSON({
          participant_role: 'los_ui', connection_state: forcedState || roomState,
          video_ready: Boolean(remote.video), audio_ready: Boolean(remote.audio),
          video_track_sid: remote.video ? remote.videoSid : undefined,
          audio_track_sid: remote.audio ? remote.audioSid : undefined,
        }))
      } catch (error) {
        if (error.status === 401) manager.fail(error)
      }
    }
    const refreshTracks = () => {
      if (stopped || !session) return
      const remote = tracks(session, callRef.current)
      if (remote.video !== attachedVideo) {
        attachedVideo?.detach(videoElement)
        attachedVideo = remote.video
        attachedVideo?.attach(videoElement)
        setHasVideo(Boolean(attachedVideo))
      }
      if (remote.audio !== attachedAudio) {
        attachedAudio?.detach(speakerElement)
        attachedAudio = remote.audio
        attachedAudio?.attach(speakerElement)
        speakerElement.muted = settings.current.silent
      }
      if (outputSwitch && settings.current.speaker) {
        speakerElement.setSinkId(settings.current.speaker).catch(() => setIssue('The selected speaker is unavailable.'))
      }
      setAudioBlocked(!session.canPlaybackAudio)
      report()
    }
    const enumerate = async () => {
      const devices = await navigator.mediaDevices.enumerateDevices()
      if (stopped) return
      setInputs(devices.filter(device => device.kind === 'audioinput'))
      setOutputs(devices.filter(device => device.kind === 'audiooutput'))
    }
    const connectRoom = async () => {
      if (stopped || reconnecting) return
      reconnecting = true
      try {
        let grant
        try {
          grant = await api('/calls/' + callId + '/media-token', callJSON({ participant_role: 'los_ui' }))
        } catch (error) {
          if (error.status === 503 || !error.status) { retry = setTimeout(connectRoom, 900); return }
          throw error
        }
        if (stopped) return
        if (!session) {
          session = new Room({ adaptiveStream: true, audioCaptureDefaults: {
            echoCancellation: true, noiseSuppression: true, autoGainControl: true,
          } })
          roomRef.current = session
          for (const name of [RoomEvent.TrackSubscribed, RoomEvent.TrackUnsubscribed,
            RoomEvent.ParticipantDisconnected, RoomEvent.AudioPlaybackStatusChanged]) session.on(name, refreshTracks)
          session.on(RoomEvent.ConnectionStateChanged, value => {
            if (stopped) return
            setState(value === ConnectionState.Connected ? 'Connected' : value.includes('reconnect') ? 'Reconnecting' : 'Connecting')
            report()
          })
          session.on(RoomEvent.Disconnected, () => {
            if (stopped) return
            refreshTracks()
            clearTimeout(retry)
            retry = setTimeout(connectRoom, 900)
          })
          session.on(RoomEvent.MediaDevicesError, () => {
            if (!stopped) {
              setIssue('The microphone stopped working. Choose a microphone in audio settings.')
              setPermission('Microphone unavailable')
            }
          })
        }
        await session.connect(grant.url, grant.token)
        if (stopped) { await session.disconnect(); return }
        try {
          const publication = await session.localParticipant.setMicrophoneEnabled(true, {
            deviceId: settings.current.microphone || undefined,
          })
          if (stopped) { await session.disconnect(); return }
          if (settings.current.muted) await publication?.mute()
          setPermission('Microphone permission granted')
          setIssue('')
          enumerate().catch(() => {})
        } catch (error) {
          if (stopped) return
          const denied = error.name === 'NotAllowedError' || error.name === 'PermissionDeniedError'
          setPermission(denied ? 'Microphone permission denied' : 'Microphone unavailable')
          setIssue(denied ? 'Allow microphone access in your browser and try again.' : 'Connect a microphone and try again.')
        }
        refreshTracks()
      } catch (error) {
        if (stopped) return
        setIssue(error.message || 'Unable to connect to the LiveKit room.')
        if (error.status === 401) manager.fail(error)
        if (!error.status) {
          clearTimeout(retry)
          retry = setTimeout(connectRoom, 1400)
        }
      } finally { reconnecting = false }
    }
    navigator.locks.request('embsys-live-call:' + callId, { ifAvailable: true }, async lock => {
      if (stopped) return
      if (!lock) {
        setIssue('This call is already open in another tab. Close that call view to join here.')
        setJoining(false)
        return
      }
      const lifetime = new Promise(resolve => { unlock = resolve })
      navigator.mediaDevices.addEventListener('devicechange', enumerate)
      connectRoom()
      reporting = setInterval(report, (callRef.current.heartbeat_seconds || 5) * 1000)
      meter = setInterval(async () => {
        if (!session || stopped) return
        setLevel(session.localParticipant.audioLevel || 0)
        const remote = tracks(session, callRef.current)
        if (!remote.video) { setQuality('Waiting for video'); return }
        const stats = await remote.video.getRTCStatsReport().catch(() => null)
        if (stopped) return
        const inbound = stats && [...stats.values()].find(row => row.type === 'inbound-rtp' && row.kind === 'video')
        const resolution = inbound?.frameHeight ? inbound.frameHeight + 'p' : ''
        const fps = inbound?.framesPerSecond ? Math.round(inbound.framesPerSecond) + ' fps' : ''
        const link = remote.camera?.connectionQuality
        setQuality([resolution, fps, link && link !== 'unknown' ? link : ''].filter(Boolean).join(' · ') || 'Receiving video')
      }, 1000)
      await lifetime
      navigator.mediaDevices.removeEventListener('devicechange', enumerate)
      clearTimeout(retry)
      clearInterval(reporting)
      clearInterval(meter)
      attachedAudio?.detach(speakerElement)
      attachedVideo?.detach(videoElement)
      await session?.disconnect()
    }).catch(() => { if (!stopped) setIssue('Unable to reserve this call in the current tab.') })
    return () => { stopped = true; unlock?.(); roomRef.current = null }
  }, [api, callId, ending, joining, manager.fail, outputSwitch])

  async function retryMicrophone() {
    const room = roomRef.current
    if (!room || room.state !== ConnectionState.Connected) return
    try {
      await room.localParticipant.setMicrophoneEnabled(true, { deviceId: settings.current.microphone || undefined })
      setMuted(false)
      settings.current.muted = false
      setPermission('Microphone permission granted')
      setIssue('')
    } catch (error) {
      setIssue(error.name === 'NotAllowedError' ? 'Microphone permission denied.' : 'Microphone unavailable.')
    }
  }

  async function toggleMicrophone() {
    const track = roomRef.current?.localParticipant.getTrackPublication(Track.Source.Microphone)
    if (!track) { await retryMicrophone(); return }
    try {
      if (muted) await track.unmute()
      else await track.mute()
      settings.current.muted = !muted
      setMuted(!muted)
    } catch { setIssue('Unable to change microphone mute.') }
  }

  async function switchDevice(kind, id) {
    try {
      if (kind === 'microphone') {
        settings.current.microphone = id
        if (id) await roomRef.current?.switchActiveDevice('audioinput', id)
        else await roomRef.current?.switchActiveDevice('audioinput', 'default')
      } else {
        settings.current.speaker = id
        await audioElement.current.setSinkId(id)
      }
      setDeviceIds(values => ({ ...values, [kind]: id }))
      setIssue('')
    } catch { setIssue('The selected audio device is unavailable.') }
  }

  async function fullscreenToggle(element = shell.current) {
    try {
      if (document.fullscreenElement) await document.exitFullscreen()
      else await element.requestFullscreen()
    } catch { setIssue('Full-screen mode is unavailable in this browser.') }
  }

  function showPanel(panel) {
    setActivePanel(panel)
    const tab = panel === 'audit' ? auditTab : chatTab
    requestAnimationFrame(() => tab.current?.focus({ preventScroll: true }))
  }

  function hidePanel() {
    const control = activePanel === 'audit' ? auditControl : chatControl
    setActivePanel(null)
    requestAnimationFrame(() => control.current?.focus({ preventScroll: true }))
  }

  function navigatePanels(event) {
    const next = {
      ArrowLeft: activePanel === 'audit' ? 'chat' : 'audit',
      ArrowRight: activePanel === 'audit' ? 'chat' : 'audit',
      Home: 'audit',
      End: 'chat',
    }[event.key]
    if (!next) return
    event.preventDefault()
    showPanel(next)
  }

  return <dialog ref={dialog} className="call-media-dialog" aria-label="Live video call"
    onCancel={event => event.preventDefault()}><section className={"call-screen" + (audit.supported ? " remote-audit-screen" : "")} ref={shell}>
    <header className="call-screen-header">
      <div><h1>{call.machine_name}</h1><span>{call.branch_name} · {call.station_id}
        {audit.supported && call.accepted_user_name && ' · Auditor ' + call.accepted_user_name}</span></div>
      <div className="call-media-info" role="status">
        <span>{ending ? 'Ending' : call.status === 'RECONNECTING' ? 'Reconnecting' : joining ? state : 'Ready to join'}</span>
        <span>{quality}</span><time>{String(Math.floor(elapsed / 60)).padStart(2, '0')}:{String(elapsed % 60).padStart(2, '0')}</time>
      </div>
    </header>
    <div className={audit.supported ? "remote-audit-body" : "ordinary-call-body"}
      data-panel-open={audit.supported && activePanel !== null}>
    <div className="audit-video-column">
    {audit.supported && <WeightIndicator audit={audit} />}
    <div className="call-testbed" ref={testbed}>
      <video ref={frame} autoPlay playsInline muted aria-label="Machine testbed video" />
      <audio ref={audioElement} autoPlay />
      {!hasVideo && <div className="call-media-overlay">
        {!joining && !ending ? <button className="button call-accept" onClick={() => { setIssue(''); setJoining(true) }}>
          <Mic size={18} /> Join and enable microphone
        </button> : <p>{ending ? 'Closing the call…' : 'Waiting for machine video…'}</p>}
      </div>}
    </div>
    </div>
    {audit.supported && <aside className="audit-sidebar" id="call-side-panel" aria-label="Call side panel" hidden={!activePanel}>
      <header className="call-panel-header">
        <div className="call-panel-tabs" role="tablist" aria-label="Call panels" onKeyDown={navigatePanels}>
          <button type="button" role="tab" id="call-audit-tab" ref={auditTab} aria-controls="call-audit-panel"
            aria-selected={activePanel === 'audit'} tabIndex={activePanel === 'audit' ? 0 : -1}
            onClick={() => showPanel('audit')}><ClipboardCheck size={17} /> Audit</button>
          <button type="button" role="tab" id="call-chat-tab" ref={chatTab} aria-controls="call-chat-panel"
            aria-selected={activePanel === 'chat'} tabIndex={activePanel === 'chat' ? 0 : -1}
            onClick={() => showPanel('chat')}><MessageSquare size={17} /> Chat</button>
        </div>
        <button type="button" className="button secondary call-panel-hide" aria-label="Hide side panel" onClick={hidePanel}>
          <X size={16} /> Hide
        </button>
      </header>
      <div className="call-panel-content" role="tabpanel" id="call-audit-panel" aria-labelledby="call-audit-tab" hidden={activePanel !== 'audit'}>
        <AuditPanel audit={audit} selected={selectedLoan} select={selectLoan} />
      </div>
      <div className="call-panel-content" role="tabpanel" id="call-chat-panel" aria-labelledby="call-chat-tab" hidden={activePanel !== 'chat'}>
        <CallChat audit={audit} open={activePanel === 'chat'} />
      </div>
    </aside>}
    </div>
    {callError && <div className="call-media-error" role="alert">{callError}</div>}
    {audioBlocked && <button className="button secondary call-audio-unlock" onClick={async () => {
      try { await roomRef.current?.startAudio(); await audioElement.current.play(); setAudioBlocked(false) }
      catch { setIssue('The browser could not start audio playback.') }
    }}>Enable audio</button>}
    {settingsOpen && <div className="call-audio-settings" id="call-audio-settings">
      <label>Microphone<select value={deviceIds.microphone} onChange={e => switchDevice('microphone', e.target.value)}>
        <option value="">System default</option>{inputs.filter(d => d.deviceId && d.deviceId !== 'default').map((d, i) =>
          <option key={d.deviceId} value={d.deviceId}>{d.label || 'Microphone ' + (i + 1)}</option>)}
      </select></label>
      <label>Speaker<select disabled={!outputSwitch} value={deviceIds.speaker} onChange={e => switchDevice('speaker', e.target.value)}>
        <option value="">System default</option>{outputs.filter(d => d.deviceId && d.deviceId !== 'default').map((d, i) =>
          <option key={d.deviceId} value={d.deviceId}>{d.label || 'Speaker ' + (i + 1)}</option>)}
      </select></label>
      <span>{permission}</span><label>Microphone level <meter min="0" max="1" value={level} /></label>
      {joining && <button className="button secondary" onClick={retryMicrophone}>Retry microphone</button>}
    </div>}
    <div className="call-controls" role="group" aria-label="Call controls">
      <CallControl label={muted ? 'Unmute microphone' : 'Mute microphone'} data-active={muted}
        disabled={!joining || ending} onClick={toggleMicrophone}>
        {muted ? <MicOff size={20} /> : <Mic size={20} />}
      </CallControl>
      <CallControl label={silent ? 'Unmute speaker' : 'Mute speaker'} data-active={silent} onClick={() => {
        settings.current.silent = !silent
        audioElement.current.muted = !silent
        setSilent(!silent)
      }}>{silent ? <VolumeX size={20} /> : <Volume2 size={20} />}</CallControl>
      <CallControl label="Audio settings" aria-expanded={settingsOpen} aria-controls="call-audio-settings"
        onClick={() => showSettings(!settingsOpen)}><Settings size={20} /></CallControl>
      <CallControl label={fullscreen ? 'Exit full screen' : audit.supported ? 'Full workspace' : 'Full screen'}
        onClick={() => fullscreenToggle()}>
        {fullscreen ? <Minimize size={20} /> : <Maximize size={20} />}
      </CallControl>
      {audit.supported && <>
        <CallControl label="Full video" onClick={() => fullscreenToggle(testbed.current)}>
          <Maximize2 size={20} />
        </CallControl>
        <CallControl label="Snapshot" disabled={!audit.canAct} onClick={() => {
          const selected = audit.detail?.loans.find(loan => loan.id === selectedLoan && loan.status === 'IN_PROGRESS')
          audit.command('CAPTURE_EVIDENCE', selected ? { audit_loan_id: selected.id } : {})
        }}><Camera size={20} /></CallControl>
        <CallControl ref={auditControl} label={activePanel === 'audit' ? 'Hide audit' : 'Open audit'}
          aria-expanded={activePanel === 'audit'} aria-controls="call-audit-panel"
          onClick={() => activePanel === 'audit' ? hidePanel() : showPanel('audit')}><ClipboardCheck size={20} /></CallControl>
        <CallControl ref={chatControl} label={activePanel === 'chat' ? 'Hide chat' : 'Open chat'}
          aria-expanded={activePanel === 'chat'} aria-controls="call-chat-panel"
          onClick={() => activePanel === 'chat' ? hidePanel() : showPanel('chat')}><MessageSquare size={20} /></CallControl>
      </>}
      <CallControl label="End call" danger disabled={ending || manager.busy || !call.can_end}
        onClick={() => manager.command('end', call)}><PhoneOff size={20} /></CallControl>
    </div>
  </section></dialog>
}
