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
  browser = await chromium.launch()
  for (const [width, height] of [[1366, 768], [1920, 1080], [390, 844]]) {
    const page = await browser.newPage({ viewport: { width, height } })
    const errors = []
    page.on('pageerror', error => errors.push(error))
    const callId = crypto.randomUUID()
    const auditId = crypto.randomUUID()
    const linkId = crypto.randomUUID()
    const call = {
      call_id: callId, station_id: 'AUDIT-001', branch_id: 'A', machine_name: 'Audit Station',
      branch_name: 'Branch A', accepted_user_name: 'Auditor A', remote_audit_version: 1,
      status: 'ACTIVE', state_version: 3, can_end: true, media_mode: 'backend_camera',
      connected_at: new Date(Date.now() - 12000).toISOString(), heartbeat_seconds: 5,
    }
    let socket
    let audit = null
    let disconnected = false
    let stale = false
    let links = []
    let actions = []
    let messages = []
    const loans = [{ loan_id: '10000001', branch_code: 'A', status: 'active' }]
    const loanSource = {
      loan_id: '10000001', status: 'active', branch_name: 'Branch A', declared_piece_count: 1,
      result: { items: [{ item_number: 1, jewellery_type: 'Ring', weight_g: 42.56 }], group_photos: [] },
      pledge: { result: { packet_id: 'PACK-1', weight_g: 42.56 } }, release: null,
    }
    function send(type, payload, eventId = crypto.randomUUID()) {
      socket?.send(JSON.stringify({ event_id: eventId, type, call_id: callId, payload }))
    }
    function live() {
      const date = new Date().toISOString()
      return disconnected || stale ? {
        valid: false, status: disconnected ? 'CALL_DISCONNECTED' : 'STALE', server_time: date, reading: null,
      } : {
        valid: true, status: 'CONNECTED', server_time: date, last_received_at: date, stale_seconds: 3,
        reading: { weight_g: '42.550', precision: 3, stable: true, mode: 'GROSS', reading_at: date },
      }
    }
    await page.routeWebSocket('**/api/v1/calls/events', ws => {
      socket = ws
      send('connection.ready', {})
    })
    await page.route('**/api/v1/**', async route => {
      const path = new URL(route.request().url()).pathname.replace('/api/v1', '')
      const method = route.request().method()
      const body = route.request().postDataJSON()
      const callBase = '/calls/' + callId
      const stamped = () => ({ ...call, server_time: new Date().toISOString() })
      let data
      if (path === '/auth/me') data = { name: 'Auditor A', username: 'audit', role: 'branch_admin', id: 1 }
      else if (path === '/calls/config') data = { enabled: true, remote_audit_enabled: true, weight_hz: 5 }
      else if (path === '/calls/current' || path === callBase) data = stamped()
      else if (path === '/calls/notifications') data = { unread: 0, items: [] }
      else if (path === '/branches' || path === '/stations' || path === '/calls/recipients') data = []
      else if (path === '/loans') data = { loans: [], next_before: null }
      else if (path === '/loans/10000001') data = { customer_name: 'Fixture customer' }
      else if (path === '/audits') data = []
      else if (path === '/audit-weight-policies') data = [{ target: 'EMPTY_PACKET', precision: 3, tolerance_g: '0.010' }]
      else if (path === '/quick-chat-templates') data = [{
        id: 'wait', category: 'General', translations: { en: 'Please wait.', ta: 'காத்திருக்கவும்.', hi: 'प्रतीक्षा करें।' },
      }, {
        id: 'packet', category: 'Packet verification', translations: { en: 'Show the packet.', ta: 'பொட்டலத்தைக் காட்டவும்.', hi: 'पैकेट दिखाएँ।' },
      }]
      else if (path === callBase + '/weight/latest') data = live()
      else if (path === callBase + '/messages') {
        if (method === 'POST') {
          assert.ok(body.request_id)
          const content = body.template_id === 'wait' ? 'காத்திருக்கவும்.' : body.content
          data = { ...body, content, id: crypto.randomUUID(), status: 'SENT', sent_at: new Date().toISOString() }
          messages = [...messages, data]
        } else data = messages
      } else if (path === callBase + '/audits') {
        if (method === 'POST') audit = { id: auditId, status: 'IN_PROGRESS' }
        data = audit
      } else if (path === '/audits/' + auditId) data = { audit, actions, loans: links, evidence: [], activity: [] }
      else if (path === callBase + '/audit-loans') {
        data = { id: linkId, status: 'IN_PROGRESS', source: loanSource }
        links = [data]
      } else if (path === callBase + '/audit-actions' && method === 'POST') {
        assert.ok(body.request_id)
        data = { ...body, action_id: crypto.randomUUID(), status: 'COMPLETED', parameters: {},
          ...((body.action_type === 'SCAN_PACKET') ? {
            result: { verification_result: 'MATCH', packet_id: 'PACK-1', lookup_status: 'LOAN_FOUND', matches: loans },
          } : {}),
        }
        actions = [...actions, data]
      } else return route.fulfill({ status: 404, json: { detail: 'Unknown fixture path ' + path } })
      return route.fulfill({ status: 200, body: JSON.stringify(data), contentType: 'application/json' })
    })

    await page.goto('http://127.0.0.1:' + server.httpServer.address().port + '/#calls')
    const tabs = page.getByRole('tablist', { name: 'Call panels' })
    await tabs.waitFor({ timeout: 5000 }).catch(async error => {
      throw new Error([error.message, ...errors.map(e => e.stack), await page.locator('body').innerText()].join('\n'))
    })
    const auditTab = tabs.getByRole('tab', { name: 'Audit', exact: true })
    const chatTab = tabs.getByRole('tab', { name: 'Chat', exact: true })
    const sidebar = page.getByRole('complementary', { name: 'Call side panel' })
    const videoFrame = page.locator('.call-testbed')
    await page.getByText('42.550', { exact: false }).first().waitFor()
    const body = await page.locator('.remote-audit-body').boundingBox()
    const panel = await sidebar.boundingBox()
    const video = await videoFrame.boundingBox()
    const controls = await page.locator('.call-controls').boundingBox()
    const narrow = width <= 760
    if (!narrow) {
      assert.ok(panel.width / body.width >= .33 && panel.width / body.width <= .37)
      assert.ok(video.height > 300)
    }
    assert.equal(await auditTab.getAttribute('aria-selected'), String(narrow))
    assert.equal(await chatTab.getAttribute('aria-selected'), String(!narrow))
    const speaker = page.getByRole('button', { name: 'Mute speaker' })
    assert.equal(await speaker.innerText(), '')
    await speaker.hover()
    await page.locator('.call-control-hint').filter({ hasText: /^Mute speaker$/ }).waitFor()
    await speaker.click()
    await page.getByRole('button', { name: 'Unmute speaker' }).waitFor()
    assert.ok(controls.y + controls.height <= height)
    assert.equal(await page.locator('video').evaluate(el => getComputedStyle(el).objectFit), 'contain')

    await page.getByRole('button', { name: 'Full video' }).click()
    await page.waitForFunction(() => document.fullscreenElement?.classList.contains('call-testbed'))
    await page.evaluate(() => document.exitFullscreen())
    await page.getByRole('button', { name: 'Full workspace' }).click()
    await page.waitForFunction(() => document.fullscreenElement?.classList.contains('call-screen'))
    await page.evaluate(() => document.exitFullscreen())
    await auditTab.click()
    await page.getByRole('heading', { name: 'EMBSYS Remote Audit' }).waitFor()
    await page.getByRole('heading', { name: 'Call chat' }).waitFor({ state: 'hidden' })
    await page.getByRole('button', { name: 'Start Audit' }).click()
    await page.getByRole('button', { name: 'Scan Packet' }).click()
    await page.getByRole('button', { name: 'Confirm loan' }).click()
    await page.getByRole('tab', { name: 'Audit Checklist' }).click()
    await page.getByLabel('Target').selectOption('EMPTY_PACKET')
    assert.equal(await page.getByRole('button', { name: 'Capture measurement' }).isEnabled(), true)
    await page.getByRole('button', { name: 'Hide side panel' }).click()
    await sidebar.waitFor({ state: 'hidden' })
    const enlargedVideo = await videoFrame.boundingBox()
    assert.ok(narrow ? enlargedVideo.height > video.height : enlargedVideo.width > video.width)
    await page.getByRole('button', { name: 'Open audit' }).click()
    assert.equal(await page.getByRole('tab', { name: 'Audit Checklist' }).getAttribute('aria-selected'), 'true')
    assert.equal(await page.getByLabel('Target').inputValue(), 'EMPTY_PACKET')
    stale = true
    send('call.weight.updated', live())
    await page.getByText('Stale', { exact: true }).waitFor()
    assert.equal(await page.getByRole('button', { name: 'Capture measurement' }).isEnabled(), false)
    disconnected = true
    call.status = 'RECONNECTING'
    call.state_version++
    send('call.reconnecting', { call: { ...call, server_time: new Date().toISOString() } })
    await page.getByText('Call disconnected', { exact: true }).waitFor()
    assert.equal(await page.getByRole('button', { name: 'Snapshot' }).isEnabled(), false)
    disconnected = stale = false
    call.status = 'ACTIVE'
    call.state_version++
    send('call.active', { call: { ...call, server_time: new Date().toISOString() } })
    await page.getByRole('button', { name: 'Snapshot' }).click()
    assert.ok(actions.some(a => a.action_type === 'CAPTURE_EVIDENCE'))
    await auditTab.press('ArrowRight')
    assert.equal(await chatTab.getAttribute('aria-selected'), 'true')
    await page.getByRole('heading', { name: 'EMBSYS Remote Audit' }).waitFor({ state: 'hidden' })
    await page.getByRole('button', { name: 'Please wait.' }).waitFor()
    await page.getByRole('button', { name: 'Show the packet.' }).waitFor()
    const composer = page.getByRole('textbox', { name: 'Message to the machine operator' })
    await composer.fill('Please hold the item steady.')
    await auditTab.click()
    await composer.waitFor({ state: 'hidden' })
    assert.equal(await page.getByLabel('Target').inputValue(), 'EMPTY_PACKET')
    await chatTab.click()
    assert.equal(await composer.inputValue(), 'Please hold the item steady.')
    await page.getByRole('button', { name: 'Hide chat' }).click()
    await sidebar.waitFor({ state: 'hidden' })
    await page.getByRole('button', { name: 'Open chat' }).click()
    assert.equal(await composer.inputValue(), 'Please hold the item steady.')
    await composer.press('Enter')
    await page.getByRole('log').getByText('Please hold the item steady.').waitFor()
    assert.equal(await composer.inputValue(), '')
    assert.equal(messages[0].content, 'Please hold the item steady.')
    await page.getByLabel('Machine display language').waitFor({ state: 'hidden' })
    await page.getByRole('button', { name: 'Chat settings' }).click()
    await page.getByLabel('Machine display language').selectOption('ta')
    await page.getByLabel('Reply category').selectOption('General')
    await page.getByRole('button', { name: 'Chat settings' }).click()
    await page.getByRole('button', { name: 'காத்திருக்கவும்.' }).click()
    await page.getByRole('log').getByText('காத்திருக்கவும்.').waitFor()
    assert.equal(messages[1].language, 'ta')
    assert.equal(messages[1].template_id, 'wait')
    await page.getByRole('log').getByText('Sent ·', { exact: false }).last().waitFor()
    assert.deepEqual(errors, [])
    await page.close()
    console.log(`Passed remote audit workspace at ${width}×${height}.`)
  }
} finally {
  await browser?.close()
  await server.close()
}
