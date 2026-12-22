import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { chromium } from 'playwright'
import { createServer } from 'vite'

const root = fileURLToPath(new URL('..', import.meta.url))
const mock = fileURLToPath(new URL('./livekit-browser-double.mjs', import.meta.url))
const server = await createServer({
  root, configFile: false, server: { host: '127.0.0.1', port: 0 },
  resolve: { alias: { 'livekit-client': mock } },
})
await server.listen()
let browser
try {
  browser = await chromium.launch({ headless: true })
  const context = await browser.newContext()
  const page = await context.newPage()
  const errors = []
  page.on('pageerror', error => errors.push(error))
  await page.addInitScript(() => {
    window.mediaRequests = []
    window.playRequests = []
    window.denyMicrophone = true
    const media = navigator.mediaDevices
    media.getUserMedia = async constraints => {
      window.mediaRequests.push(constraints)
      if (window.denyMicrophone) throw new DOMException('Denied', 'NotAllowedError')
    }
    HTMLMediaElement.prototype.play = function () {
      window.playRequests.push(this.src)
      if (this.src.includes('call-ring')) return Promise.reject(new DOMException('Autoplay blocked', 'NotAllowedError'))
      return Promise.resolve()
    }
  })
  const call = {
    call_id: 'ad78ec91-2c1a-4589-ad60-39ad9ab89e1a', station_id: 'MACHINE-A', branch_id: 'A',
    initiator_type: 'station', initiator_id: 'MACHINE-A', target_type: 'branch_admin', state_version: 1,
    machine_name: 'Weight Scale A', branch_name: 'Branch A', media_mode: 'backend_camera',
    caller_name: 'Weight Scale A', status: 'RINGING', can_answer: true, heartbeat_seconds: 5,
    expires_at: new Date(Date.now() + 30000).toISOString(), requested_at: new Date().toISOString(),
  }
  let current = null
  let reconnects = 0
  const sockets = new Set()
  const events = (eventType, data) => JSON.stringify({
    event_id: crypto.randomUUID(), type: eventType, call_id: data?.call_id,
    state_version: data?.state_version, payload: { call: data },
  })
  const send = (type, body) => { for (const socket of sockets) socket.send(events(type, body)) }
  await page.routeWebSocket('**/api/v1/calls/events', socket => {
    sockets.add(socket)
    reconnects += 1
    socket.onClose(() => sockets.delete(socket))
    socket.send(events('connection.ready', null))
  })
  await page.route('**/api/v1/**', async route => {
    const path = new URL(route.request().url()).pathname.replace('/api/v1', '')
    const stamped = data => data ? { ...data, server_time: new Date().toISOString() } : null
    let result
    if (path === '/auth/me') result = { id: 2, name: 'Branch Staff', username: 'branch', role: 'branch_admin' }
    else if (path === '/calls/config') result = { enabled: true }
    else if (path === '/branches') result = [{ code: 'A', name: 'Branch A' }]
    else if (path === '/stations') result = []
    else if (path === '/calls/recipients') result = [{
      station_id: 'MACHINE-A', branch_id: 'A', machine_name: 'Weight Scale A', branch_name: 'Branch A',
      online: true, callable: true, operation_state: 'AVAILABLE',
    }]
    else if (path === '/calls/notifications') result = { unread: current?.can_answer ? 1 : 0,
      items: current?.can_answer ? [{ id: 'incoming', type: 'incoming', call: stamped(current) }] : [] }
    else if (path === '/calls/current' || path === '/calls/' + call.call_id) result = stamped(current)
    else if (path.endsWith('/accept')) {
      current = { ...current, status: 'CONNECTING', can_end: true, can_answer: false, state_version: 2 }
      result = stamped(current)
    } else if (path.endsWith('/media-token')) {
      result = { token: 'synthetic', url: 'wss://ignored.invalid' }
    } else if (path.endsWith('/media-status')) result = stamped(current)
    else if (path.endsWith('/end')) {
      current = { ...current, status: 'ENDING', can_end: false, state_version: 3 }
      result = stamped(current)
    } else if (path === '/calls/history') result = []
    else if (path === '/loans') result = { loans: [], next_before: null }
    else return route.fulfill({ status: 404, json: { detail: 'Unknown fixture path' } })
    return route.fulfill({ status: 200, body: JSON.stringify(result), contentType: 'application/json' })
  })

  await page.goto('http://127.0.0.1:' + server.httpServer.address().port)
  await page.getByRole('link', { name: 'Live Video Calling' }).click()
  await page.getByRole('button', { name: 'Call', exact: true }).waitFor()
  await page.getByRole('link', { name: 'Loan register' }).click()
  current = call
  send('call.incoming', { ...call, server_time: new Date().toISOString() })
  await page.getByRole('heading', { name: 'Incoming video call' }).waitFor()
  await page.getByRole('button', { name: 'Enable call sounds' }).waitFor()
  assert.deepEqual(await page.evaluate(() => window.mediaRequests), [])
  await page.getByRole('button', { name: 'Accept', exact: true }).click()
  await page.getByRole('button', { name: 'Join and enable microphone' }).waitFor()
  assert.deepEqual(await page.evaluate(() => window.mediaRequests), [])
  await page.getByRole('button', { name: 'Join and enable microphone' }).click()
  await page.getByText('Allow microphone access in your browser and try again.').waitFor()
  assert.deepEqual(await page.evaluate(() => window.mediaRequests), [{ audio: true }])
  await page.getByRole('button', { name: 'Enable audio' }).click()
  await page.getByRole('button', { name: 'Enable audio' }).waitFor({ state: 'hidden' })
  await page.getByRole('button', { name: 'Audio settings' }).click()
  await page.getByText('Microphone permission denied').waitFor()
  await page.evaluate(() => { window.denyMicrophone = false })
  await page.getByRole('button', { name: 'Retry microphone' }).click()
  await page.getByText('Microphone permission granted').waitFor()
  assert.deepEqual(await page.evaluate(() => window.mediaRequests), [{ audio: true }, { audio: true }])
  for (const socket of sockets) socket.close()
  await page.waitForTimeout(1000)
  assert.ok(reconnects >= 2)
  await page.reload()
  await page.getByRole('button', { name: 'Join and enable microphone' }).waitFor()
  assert.deepEqual(await page.evaluate(() => window.mediaRequests), [])
  await page.getByRole('button', { name: 'End call' }).click()
  current = null
  send('call.completed', { ...call, status: 'COMPLETED', can_answer: false, state_version: 4,
    server_time: new Date().toISOString() })
  await page.getByRole('dialog', { name: 'Live video call' }).waitFor({ state: 'hidden' })
  assert.deepEqual(errors, [])
  console.log('Passed global incoming call, ringtone autoplay, microphone consent and denial, audio unlock, reconnect and reload.')
} finally {
  await browser?.close()
  await server.close()
}
