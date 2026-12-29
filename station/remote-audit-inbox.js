/** Mount inside the existing authenticated operator call screen.
 * list fetches messages from the local machine backend.
 */
export function mountAuditInbox(container, { list, interval = 1000 }) {
  const messages = new Set()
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
        if (messages.has(message.id)) continue
        const item = document.createElement('li')
        item.lang = message.language
        item.textContent = message.content
        log.append(item)
        messages.add(message.id)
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
