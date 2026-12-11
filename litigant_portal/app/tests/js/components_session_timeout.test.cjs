// Tests for the sessionTimeout Alpine component in static/js/components.js.
//
// Run with: node --test litigant_portal/app/tests/js/components_session_timeout.test.cjs
//
// The component only talks to /api/session/ and opens a native dialog, so a
// fake clock, fake timers, a fake fetch and a fake dialog are enough. The
// Python tests cover the server side; these cover when the modal shows, what
// the button and browser activity send, and where the page goes at the end.

const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const vm = require('node:vm')

const source = fs.readFileSync(
  path.join(__dirname, '../../static/js/components.js'),
  'utf8'
)

const URL = '/api/session/'

function flush() {
  return new Promise((resolve) => setImmediate(resolve))
}

// `answers` are the seconds_left values the server gives, in order. An
// object is a whole answer, for the tests that need the session marker.
function mount({ timeout = 300, answers = [], pathname = '/chat/' } = {}) {
  let now = 1_000_000
  let nextId = 1
  const timers = new Map()
  const requests = []
  const listeners = {}
  const listenerOptions = {}
  const replaced = []
  const queue = [...answers]

  const dialog = {
    open: false,
    showModal() {
      this.open = true
    },
    close() {
      this.open = false
    },
  }

  const context = {
    window: {
      addEventListener() {},
      location: {
        pathname,
        search: '?q=hello',
        replace(url) {
          replaced.push(url)
        },
      },
    },
    console: { error() {} },
    Date: { now: () => now },
    FormData: class {
      constructor() {
        this.fields = {}
      }
      append(name, value) {
        this.fields[name] = value
      }
    },
    setTimeout(fn, delay) {
      const id = nextId++
      timers.set(id, { fn, at: now + delay })
      return id
    },
    clearTimeout(id) {
      timers.delete(id)
    },
    setInterval(fn, delay) {
      const id = nextId++
      timers.set(id, { fn, at: now + delay, every: delay })
      return id
    },
    clearInterval(id) {
      timers.delete(id)
    },
    async fetch(url, options) {
      requests.push({ url, method: options.method, body: options.body })
      const next = queue.shift()
      const whole = typeof next === 'object' && next !== null
      return {
        ok: true,
        json: async () => (whole ? next : { seconds_left: next }),
      }
    },
    document: {
      visibilityState: 'visible',
      addEventListener(name, handler, options) {
        if (name === 'alpine:init') context.__init = handler
        listeners[name] = handler
        listenerOptions[name] = options
      },
    },
  }
  vm.createContext(context)
  vm.runInContext(source, context)

  const registered = {}
  context.Alpine = {
    data(name, factory) {
      registered[name] = factory
    },
  }
  context.__init()
  const component = registered.sessionTimeout()
  component.$el = {
    dataset: { url: URL, csrfToken: 'token', timeout: String(timeout) },
  }
  component.$refs = { dialog }

  // Move the clock forward, firing each timer that comes due in order.
  async function advance(seconds) {
    const end = now + seconds * 1000
    for (;;) {
      const due = [...timers.entries()]
        .filter(([, t]) => t.at <= end)
        .sort((a, b) => a[1].at - b[1].at)[0]
      if (!due) break
      const [id, timer] = due
      now = timer.at
      if (timer.every) timer.at += timer.every
      else timers.delete(id)
      timer.fn()
      await flush()
    }
    now = end
  }

  // The computer sleeps: the clock moves on, the timers stand still.
  function sleep(seconds) {
    now += seconds * 1000
    for (const timer of timers.values()) timer.at += seconds * 1000
  }

  return {
    component,
    dialog,
    requests,
    replaced,
    listeners,
    listenerOptions,
    advance,
    sleep,
    answer(...more) {
      queue.push(...more)
    },
  }
}

async function start(page) {
  page.component.init()
  await flush()
}

test('no modal while plenty of time is left', async () => {
  const page = mount({ answers: [250] })
  await start(page)

  assert.equal(page.dialog.open, false)
  assert.equal(page.requests.length, 1)
  assert.equal(page.requests[0].method, 'GET')
})

test('the modal shows one minute before the end, after asking the server', async () => {
  const page = mount({ answers: [250, 60] })
  await start(page)

  await page.advance(189)
  assert.equal(page.dialog.open, false)
  assert.equal(page.requests.length, 1)

  await page.advance(1)
  assert.equal(page.requests.length, 2)
  assert.equal(page.dialog.open, true)
  assert.equal(page.component.countdown, '1:00')

  await page.advance(1)
  assert.equal(page.component.countdown, '0:59')
})

test('a short timeout warns at half time', async () => {
  const page = mount({ timeout: 40, answers: [40, 20] })
  await start(page)

  await page.advance(19)
  assert.equal(page.dialog.open, false)

  await page.advance(1)
  assert.equal(page.dialog.open, true)
  assert.equal(page.component.countdown, '0:20')
})

test('a fresh answer from the server hides the modal', async () => {
  // Another tab was active, so the server has more time than this page.
  const page = mount({ answers: [60, 250] })
  await start(page)
  assert.equal(page.dialog.open, true)

  await page.component.check()

  assert.equal(page.dialog.open, false)
})

test('the button reports activity and closes the modal', async () => {
  const page = mount({ answers: [30, 300] })
  await start(page)
  assert.equal(page.dialog.open, true)

  await page.component.stillHere()

  assert.equal(page.dialog.open, false)
  const post = page.requests[1]
  assert.equal(post.method, 'POST')
  assert.equal(post.body.fields.csrfmiddlewaretoken, 'token')
  assert.equal(page.replaced.length, 0)
})

test('Escape does the same as the button', async () => {
  const page = mount({ answers: [30, 300] })
  await start(page)
  let prevented = false

  await page.component.stillHere({
    preventDefault() {
      prevented = true
    },
  })

  assert.ok(prevented)
  assert.equal(page.dialog.open, false)
  assert.equal(page.requests[1].method, 'POST')
})

test('at the end the page goes to the same path without the query', async () => {
  const page = mount({ answers: [3, 0] })
  await start(page)

  await page.advance(3)
  assert.equal(page.component.countdown, '0:00')
  assert.equal(page.replaced.length, 0)

  // The server ends the session only after the limit, so it asks again
  // a little later.
  await page.advance(2)
  assert.equal(page.requests.length, 2)
  assert.equal(page.replaced.length, 1)
  assert.equal(page.replaced[0], '/chat/')
})

test('a session lost while the page was open reloads the page', async () => {
  const page = mount({ answers: [250, null] })
  await start(page)

  await page.component.check()

  assert.equal(page.replaced[0], '/chat/')
})

test('a visitor with no session never sees the modal', async () => {
  const page = mount({ answers: Array(20).fill(null) })
  await start(page)

  await page.advance(600)

  assert.equal(page.dialog.open, false)
  assert.equal(page.replaced.length, 0)
  assert.ok(page.requests.every((request) => request.method === 'GET'))
})

test('a session made after the page loaded is found by a later check', async () => {
  // The chat creates the session with its first message, after load.
  const page = mount({ answers: [null, 290] })
  await start(page)

  await page.advance(59)
  assert.equal(page.requests.length, 1)

  await page.advance(1)
  assert.equal(page.requests.length, 2)
  assert.equal(page.component.hadSession, true)
  assert.equal(page.dialog.open, false)
})

test('the page asks the server when it becomes visible again', async () => {
  // The phone slept past the end: the timers did not run.
  const page = mount({ answers: [250, 0] })
  await start(page)

  page.listeners.visibilitychange()
  await flush()

  assert.equal(page.requests.length, 2)
  assert.equal(page.replaced[0], '/chat/')
})

test('after a sleep with no visibility event, the page asks the server', async () => {
  // A closed laptop lid: the timers stood still and nothing said so.
  const page = mount({ answers: [250, 0] })
  await start(page)

  page.sleep(600)
  await page.advance(30)

  assert.deepEqual(
    page.requests.map((request) => request.method),
    ['GET', 'GET']
  )
  assert.equal(page.replaced[0], '/chat/')
})

test('another session on the server reloads the page', async () => {
  // A request from this page ended the old session and started a new one.
  const page = mount({
    answers: [
      { seconds_left: 250, session: 'first' },
      { seconds_left: 300, session: 'second' },
    ],
  })
  await start(page)

  page.listeners.visibilitychange()
  await flush()

  assert.equal(page.replaced[0], '/chat/')
})

test('the same session on the server does not reload the page', async () => {
  const page = mount({
    answers: [
      { seconds_left: 250, session: 'first' },
      { seconds_left: 300, session: 'first' },
    ],
  })
  await start(page)

  page.listeners.visibilitychange()
  await flush()

  assert.deepEqual(page.replaced, [])
})

test('clicks, keys, scrolling and mouse movement all count, scrolling in panels too', async () => {
  const page = mount({ answers: [250] })
  await start(page)

  for (const name of ['pointerdown', 'keydown', 'scroll', 'mousemove']) {
    assert.equal(typeof page.listeners[name], 'function', name)
    assert.equal(page.listenerOptions[name].capture, true, name)
  }
})

test('activity sends one POST per period, however much there was', async () => {
  const page = mount({ answers: [250, 300] })
  await start(page)

  for (let i = 0; i < 50; i++) page.listeners.mousemove()
  page.listeners.scroll()
  await page.advance(30)
  await page.advance(90)

  const posts = page.requests.filter((request) => request.method === 'POST')
  assert.equal(posts.length, 1)
  assert.equal(posts[0].body.fields.csrfmiddlewaretoken, 'token')
})

test('no activity sends no POST', async () => {
  const page = mount({ answers: [250] })
  await start(page)

  await page.advance(150)

  assert.ok(page.requests.every((request) => request.method === 'GET'))
})

test('a short timeout reports activity every quarter of it', async () => {
  const page = mount({ timeout: 40, answers: [40, 40] })
  await start(page)

  page.listeners.keydown()
  await page.advance(9)
  assert.equal(page.requests.length, 1)

  await page.advance(1)
  assert.equal(page.requests[1].method, 'POST')
})

test('activity with the modal open sends nothing and leaves it open', async () => {
  const page = mount({ answers: [30] })
  await start(page)
  assert.equal(page.dialog.open, true)

  page.listeners.mousemove()
  page.listeners.scroll()
  await page.advance(30)

  assert.equal(page.dialog.open, true)
  assert.ok(page.requests.every((request) => request.method === 'GET'))
})

test('activity not reported yet is sent instead of opening the modal', async () => {
  // The period has not come round yet when the warning time arrives.
  const page = mount({ answers: [250, 60, 300] })
  await start(page)

  await page.advance(185)
  page.listeners.pointerdown()
  await page.advance(5)

  assert.equal(page.dialog.open, false)
  assert.equal(page.requests[2].method, 'POST')
})

// On /chat/ the component sits inside chatApp. Alpine writes a property the
// component did not declare on the parent, over the parent's own.
test('init sets no property the component did not declare', async () => {
  const page = mount({ answers: [250] })
  const declared = Object.keys(page.component)
  await start(page)

  assert.deepEqual(Object.keys(page.component), declared)
})
