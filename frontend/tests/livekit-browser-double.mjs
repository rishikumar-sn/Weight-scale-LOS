export const ConnectionState = { Connected: 'connected', Disconnected: 'disconnected', Connecting: 'connecting' }
export const RoomEvent = Object.fromEntries([
  'TrackSubscribed', 'TrackUnsubscribed', 'ParticipantDisconnected', 'AudioPlaybackStatusChanged',
  'ConnectionStateChanged', 'Disconnected', 'MediaDevicesError',
].map(event => [event, event]))
export const Track = { Source: { Camera: 'camera', Microphone: 'microphone' } }

const audio = { attach() {}, detach() {} }
const camera = {
  attach() {}, detach() {},
  async getRTCStatsReport() {
    return new Map([['video', { type: 'inbound-rtp', kind: 'video', frameHeight: 720, framesPerSecond: 18 }]])
  },
}

export class Room {
  state = ConnectionState.Disconnected
  canPlaybackAudio = false
  handlers = new Map()
  localParticipant = {
    audioLevel: .3,
    setMicrophoneEnabled: async () => {
      await navigator.mediaDevices.getUserMedia({ audio: true })
      return { async mute() {}, async unmute() {} }
    },
  }

  on(event, callback) { this.handlers.set(event, callback) }
  getParticipantByIdentity(identity) {
    const isCamera = identity.endsWith(':camera')
    return {
      connectionQuality: 'good',
      getTrackPublication(source) {
        if (source === Track.Source.Camera && isCamera) return { videoTrack: camera }
        if (source === Track.Source.Microphone && !isCamera) return { audioTrack: audio }
      },
    }
  }
  async connect() {
    this.state = ConnectionState.Connected
    this.handlers.get(RoomEvent.ConnectionStateChanged)?.(this.state)
  }
  async startAudio() {
    this.canPlaybackAudio = true
    this.handlers.get(RoomEvent.AudioPlaybackStatusChanged)?.()
  }
  async disconnect() { this.state = ConnectionState.Disconnected }
}
