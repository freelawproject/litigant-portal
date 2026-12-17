/**
 * Alpine.js CSP-safe components
 *
 * All components use Alpine.data() with named registrations.
 * Directive values are dot-paths only (no expressions, ternaries, or inline JS).
 */

// A page restored from the back/forward cache can show the last person's
// answers, so it hides and loads again from the server. It hides on the
// way out too, so the kept copy is never shown.
window.addEventListener('pagehide', (event) => {
  if (event.persisted) document.documentElement.hidden = true
})
window.addEventListener('pageshow', (event) => {
  if (!event.persisted) return
  document.documentElement.hidden = true
  window.location.reload()
})

document.addEventListener('alpine:init', () => {
  // ===========================================================================
  // Auto-dismiss (toast notifications)
  // ===========================================================================

  Alpine.data('autoDismiss', () => ({
    show: true,
    dismiss() {
      this.show = false
    },
  }))

  // ===========================================================================
  // Save status (#1006): the quiet "Saved" in the header. A live region
  // announces what changes after load, not what it loaded with, so the
  // server-rendered text is cleared and put back once the page has settled.
  // ===========================================================================

  Alpine.data('saveStatus', () => ({
    text: '',
    init() {
      const text = this.$el.dataset.text
      setTimeout(() => {
        this.text = text
      }, 100)
    },
  }))

  // ===========================================================================
  // Site menu (#988): a native <details>, so it opens and shuts without JS.
  // This adds the closes people expect from a menu, wired in the template:
  // a click outside it, and Escape.
  // ===========================================================================

  Alpine.data('siteMenu', () => ({
    close() {
      this.$root.open = false
    },
    // Escape: the focused link stops rendering once the menu shuts, so
    // focus goes back to the summary instead of the top of the page.
    dismiss() {
      this.close()
      this.$root.querySelector('summary').focus()
    },
  }))

  // ===========================================================================
  // User menu dropdown
  // ===========================================================================

  Alpine.data('userMenu', () => ({
    open: false,
    toggle() {
      this.open = !this.open
    },
    close() {
      this.open = false
    },
  }))

  // ===========================================================================
  // Reveal toggle
  // ===========================================================================

  Alpine.data('revealToggle', () => ({
    revealed: false,
    get masked() {
      return !this.revealed
    },
    toggle() {
      this.revealed = !this.revealed
    },
  }))

  // ===========================================================================
  // Site frame drawer (#988)
  // ===========================================================================

  // Below xl each site frame region is a native popover, opened by a header
  // button with no JS. This adds what the popover doesn't do on its own: it
  // moves focus into the drawer when it opens, closes it when focus leaves
  // (so Tab can't land on the page hidden behind it, WCAG 2.4.11), closes it
  // when a link inside is followed, and closes it when the window widens to
  // xl, where the region shows inline instead.
  Alpine.data('frameDrawer', () => ({
    init() {
      this.wideQuery = window.matchMedia('(width >= 80rem)')
      this.closeWhenWide = () => {
        if (this.wideQuery.matches) this.close()
      }
      this.wideQuery.addEventListener('change', this.closeWhenWide)
    },
    destroy() {
      this.wideQuery.removeEventListener('change', this.closeWhenWide)
    },
    isOpen() {
      return (
        typeof this.$root.hidePopover === 'function' &&
        this.$root.matches(':popover-open')
      )
    },
    close() {
      if (this.isOpen()) this.$root.hidePopover()
    },
    onToggle(event) {
      if (event.newState === 'open') this.$root.focus()
    },
    onFocusOut(event) {
      const next = event.relatedTarget
      if (!this.isOpen() || !next || this.$root.contains(next)) return
      // Chrome focuses this drawer's header button on mousedown, before the
      // click toggles the popover: closing here would let that click reopen
      // it. Leave the toggle to the button.
      if (next.getAttribute('popovertarget') === this.$root.id) return
      this.close()
    },
    // A followed link keeps focus inside the drawer, so focusout never fires
    // and the drawer would stay open over the page it just navigated.
    // popovertarget only works on buttons, so links need this.
    onClick(event) {
      const link = event.target.closest('a[href]')
      if (!link) return
      this.close()
      // Hiding returns focus to the button that opened the drawer. For an
      // in-page link, put it on the section instead, where the reader went.
      const href = link.getAttribute('href')
      const section = href.startsWith('#')
        ? document.getElementById(href.slice(1))
        : null
      if (!section) return
      if (!section.hasAttribute('tabindex'))
        section.setAttribute('tabindex', '-1')
      section.focus()
    },
  }))

  // ===========================================================================
  // Frame auto-height (Atomic Design samples)
  // ===========================================================================

  // Grows a same-origin iframe to its content, so a sample shows whole
  // instead of scrolling inside a box. The frame's min-height is the no-JS
  // size, so with JS it only ever grows. Height goes through el.style,
  // which our CSP allows. init covers a frame that loaded before Alpine.
  Alpine.data('frameAutoHeight', () => ({
    init() {
      if (this.$el.contentDocument?.readyState === 'complete') this.resize()
    },
    resize() {
      const doc = this.$el.contentDocument
      if (doc) this.$el.style.height = `${doc.documentElement.scrollHeight}px`
    },
  }))

  // ===========================================================================
  // Scroll a row to its selected item (Atomic Design levels, A11y switcher)
  // ===========================================================================

  // On a phone these rows scroll sideways, so a choice made further along
  // would load scrolled out of sight. Centres the selected item (a link
  // with aria-current="page", or the label of a checked input) within the
  // row by setting the row's own scrollLeft, so the page never scrolls.
  // Does nothing when the row doesn't overflow (md and up). Without JS the
  // row simply starts at the left.
  Alpine.data('scrollRowToSelected', () => ({
    init() {
      const row = this.$el
      if (row.scrollWidth <= row.clientWidth) return
      const selected = row.querySelector('[aria-current="page"], :checked')
      if (!selected) return
      const item = selected.closest('label') ?? selected
      const rowBox = row.getBoundingClientRect()
      const itemBox = item.getBoundingClientRect()
      row.scrollLeft +=
        itemBox.left - rowBox.left - (row.clientWidth - itemBox.width) / 2
    },
  }))

  // ===========================================================================
  // Session timeout: warn an anonymous visitor before their idle session
  // ends, then reload. The server keeps the time; this asks it (GET) and
  // reports activity (POST): the button, or clicks, keys, scrolling and
  // mouse movement, at most once per period. Another tab can move the time
  // forward, so the answer always comes from the server. The answer also
  // marks the session: a new marker means the page shows a session that is
  // gone.
  // ===========================================================================

  Alpine.data('sessionTimeout', () => ({
    // Declared here so init() does not write them on a parent component.
    url: '',
    csrfToken: '',
    warnAt: 0,
    secondsLeft: 0,
    hadSession: false,
    session: null,
    deadline: 0,
    timer: null,
    ticker: null,
    active: false,
    init() {
      const { url, csrfToken, timeout } = this.$el.dataset
      this.url = url
      this.csrfToken = csrfToken
      const total = Number(timeout)
      this.warnAt = total < 120 ? Math.floor(total / 2) : 60
      document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') this.check()
      })
      // Capture, so scrolling inside a panel counts too. With the modal
      // open, only its button counts.
      const mark = () => {
        if (!this.active && !this.$refs.dialog.open) this.active = true
      }
      for (const name of ['pointerdown', 'keydown', 'scroll', 'mousemove']) {
        document.addEventListener(name, mark, { capture: true, passive: true })
      }
      const period = Math.max(1, Math.min(30, Math.floor(total / 4)))
      setInterval(() => this.beat(), period * 1000)
      this.check()
    },
    get countdown() {
      const minutes = Math.floor(this.secondsLeft / 60)
      const seconds = String(this.secondsLeft % 60).padStart(2, '0')
      return `${minutes}:${seconds}`
    },
    check() {
      return this.request('GET')
    },
    // Timers stand still while a computer sleeps, and a closed lid sends
    // no visibilitychange. The clock does not stop: past the end, ask.
    beat() {
      if (this.deadline && Date.now() > this.deadline) return this.check()
      return this.report()
    },
    report() {
      if (!this.active) return
      this.active = false
      return this.request('POST')
    },
    // The button, and Escape (the dialog's cancel event).
    stillHere(event) {
      if (event) event.preventDefault()
      this.hide()
      return this.request('POST')
    },
    async request(method) {
      const options = { method, credentials: 'same-origin' }
      if (method === 'POST') {
        // Token in the form body: the X-CSRFToken header is stripped on QA.
        const body = new FormData()
        body.append('csrfmiddlewaretoken', this.csrfToken)
        options.body = body
      }
      let data
      try {
        const response = await fetch(this.url, options)
        if (!response.ok) throw new Error(`HTTP ${response.status}`)
        data = await response.json()
      } catch {
        this.schedule(10)
        return
      }
      if (this.session && data.session && data.session !== this.session) {
        this.end()
        return
      }
      this.session = data.session || this.session
      this.apply(data.seconds_left)
    },
    // null: nothing to time out. 0: the session has ended. Once this page
    // has seen a session, losing it means the page shows data that is gone.
    // Without one yet, ask again later: a fetch, such as the first chat
    // message, can create the session after the page loaded.
    apply(seconds) {
      clearTimeout(this.timer)
      if (seconds === 0 || (seconds === null && this.hadSession)) {
        this.end()
        return
      }
      if (seconds === null) {
        this.hide()
        this.schedule(this.warnAt)
        return
      }
      this.hadSession = true
      this.deadline = Date.now() + seconds * 1000
      if (seconds > this.warnAt) {
        this.hide()
        this.schedule(seconds - this.warnAt)
        return
      }
      // Activity not reported yet: report it instead of warning.
      if (this.active) {
        this.report()
        return
      }
      this.show()
    },
    schedule(seconds) {
      clearTimeout(this.timer)
      this.timer = setTimeout(() => this.check(), seconds * 1000)
    },
    show() {
      this.tick()
      if (!this.$refs.dialog.open) this.$refs.dialog.showModal()
      clearInterval(this.ticker)
      this.ticker = setInterval(() => this.tick(), 1000)
    },
    // The server ends the session only after the limit has passed, so the
    // last check waits two seconds past zero.
    tick() {
      this.secondsLeft = Math.max(
        0,
        Math.ceil((this.deadline - Date.now()) / 1000)
      )
      if (this.secondsLeft === 0) {
        clearInterval(this.ticker)
        this.schedule(2)
      }
    },
    hide() {
      clearInterval(this.ticker)
      if (this.$refs.dialog.open) this.$refs.dialog.close()
    },
    // The query is dropped: /chat/?q= re-sends its question on load.
    // replace() keeps the timed-out page out of the Back history.
    end() {
      this.hide()
      window.location.replace(window.location.pathname)
    },
  }))
})
