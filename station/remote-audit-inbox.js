/** Mount inside the existing authenticated operator call screen.
 * list and acknowledge call the local machine backend, never LOS directly.
 */
export function mountAuditInbox(container, { list, acknowledge, interval = 1000 }) {
  const messages = new Map()
  const heading = document.createElement('h2')
  heading.textContent = 'Remote audit instructions'
  const log = document.createElement('ol')
  log.setAttribute('aria-live', 'polite')
  const notice = document.createElement('p')
  notice.setAttribute('role', 'status')
  container.append(heading, notice, log)
  let stopped = false
  let timer
  async function refresh() {
    try {
      const current = await list()
      if (stopped) return
      notice.textContent = ''
      for (const message of current) {
        let row = messages.get(message.id)
        if (!row) {
          const item = document.createElement('li')
          const text = document.createElement('p')
          const status = document.createElement('span')
          const button = document.createElement('button')
          text.lang = message.language
          text.textContent = message.content
          button.type = 'button'
          button.textContent = 'Acknowledge'
          button.addEventListener('click', async () => {
            button.disabled = true
            try {
              await acknowledge(message.id, 'ACKNOWLEDGED')
              status.textContent = 'Acknowledged'
              button.hidden = true
            } catch {
              if (!stopped) { notice.textContent = 'Acknowledgement unavailable. Try again.'; button.disabled = false }
            }
          })
          item.append(text, status, button)
          log.append(item)
          row = { status, button }
          messages.set(message.id, row)
        }
        const updated = message.status === 'SENT' && container.isConnected && !container.hidden
          ? await acknowledge(message.id, 'DELIVERED') : message
        if (stopped) return
        row.status.textContent = updated.status === 'ACKNOWLEDGED' ? 'Acknowledged' :
          updated.status === 'DELIVERED' ? 'Delivered' : 'Waiting for delivery'
        row.button.hidden = updated.status === 'ACKNOWLEDGED'
        row.button.disabled = updated.status !== 'DELIVERED'
      }
    } catch {
      if (!stopped) notice.textContent = 'Instructions unavailable. Reconnecting…'
    } finally {
      if (!stopped) timer = setTimeout(refresh, interval)
    }
  }
  refresh()
  return () => {
    stopped = true
    clearTimeout(timer)
    heading.remove(); notice.remove(); log.remove()
  }
}
