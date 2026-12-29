const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const vm = require('node:vm')

const source = fs.readFileSync(
  path.join(__dirname, '../../static/js/chat_engine.js'),
  'utf8'
)

function makeApp(
  fetchImpl = async () => {
    throw new Error('offline')
  }
) {
  const components = {}
  const context = {
    crypto: require('node:crypto'),
    FormData,
    URL,
    navigator: { onLine: true },
    WebSocket: class {
      static OPEN = 1
      readyState = 1
      sent = []
      constructor(url) {
        this.url = url.href
      }
      send(value) {
        this.sent.push(value)
      }
      receive(type, fields = {}) {
        this.onmessage({ data: JSON.stringify({ type, ...fields }) })
      }
      close() {
        this.readyState = 3
        this.onclose?.()
      }
    },
    URLSearchParams,
    console: { ...console, error() {} },
    fetch: fetchImpl,
    setTimeout,
    clearTimeout,
    window: {
      location: { href: 'https://portal.test/chat/' },
      history: {
        replaceState(state) {
          this.state = state
        },
      },
    },
    document: {
      body: {},
      activeElement: null,
      hasFocus() {
        return true
      },
      addEventListener(_name, callback) {
        callback()
      },
      querySelector() {
        return null
      },
      getElementById() {
        return null
      },
    },
    Alpine: {
      data(name, factory) {
        components[name] = factory
      },
      $data() {
        return {}
      },
    },
  }
  vm.runInNewContext(source, context)
  const app = components.chatApp()
  app.base = '/api/agents/assistant/'
  app.threads = []
  app.$nextTick = (callback) => callback()
  app.$refs = {}
  app.loadThreads = async () => {}
  const updateThinking = app.updateThinking.bind(app)
  app.updateThinking = () => {}
  app.scrollToBottom = () => {}
  app.setThreadStatus = () => {}
  app.csrfToken = () => ''
  app.clearAttachments = () => {
    app.attachments = []
    app.hasAttachments = false
  }
  return { app, context, updateThinking }
}

function newStream(app) {
  return app.beginStream('thread-id')
}

const turn = {
  turn_id: 'acb8abff-cb48-4502-a481-e50a13527dde',
  thread_id: '2aefd939-ee3e-4a52-87cf-fc069a1c3407',
  sequence: 1,
  intent: 'message',
  status: 'queued',
}
const saved = {
  id: turn.thread_id,
  items: [
    { kind: 'user', content: 'Help' },
    { kind: 'assistant', content: 'Saved answer' },
  ],
}
const json = (data) => ({ ok: true, json: async () => data })
const settle = () => new Promise((resolve) => setImmediate(resolve))

test('each message sends the current browser timezone', async () => {
  const sent = []
  const { app, context } = makeApp(async (_url, options) => {
    sent.push(options.body.get('client_timezone'))
    throw new Error('offline')
  })
  let timeZone = 'America/New_York'
  context.Intl = {
    DateTimeFormat: () => ({ resolvedOptions: () => ({ timeZone }) }),
  }

  await app.sendMessage('First message', null)
  timeZone = 'Europe/Paris'
  await app.sendMessage('Next message', 'thread-id')

  assert.deepEqual(sent, ['America/New_York', 'Europe/Paris'])
})

test('invalid timezone warns once at submission even if the stream detached', async () => {
  for (const detached of [false, true]) {
    const { app, context } = makeApp(async (url) => {
      if (url.endsWith('turns/'))
        return json({ ...turn, client_timezone_invalid: true })
      return json(saved)
    })
    const reports = []
    context.window.lpLogger = (options) => reports.push({ ...options })
    const sending = app.sendMessage('Help', null)
    const stream = app.activeStream
    if (detached) app.messages = []
    await settle()
    stream.socket.receive('content_delta', { content: 'Saved answer' })
    assert.equal(stream.messages.at(-1).content, 'Saved answer')
    stream.socket.receive('done')
    await sending
    assert.deepEqual(reports, [
      { type: 'warning', msg: 'Client timezone unavailable; using UTC' },
    ])
    assert.equal(stream.messages.at(-1).content, 'Saved answer')
    assert.equal(app.messages.length, detached ? 0 : 2)
  }
})

test('judging shows checking only on the attached stream and clears on progress or termination', () => {
  for (const type of [
    'heartbeat',
    'content_delta',
    'tool_call',
    'done',
    'error',
  ]) {
    const { app, updateThinking } = makeApp()
    app.updateThinking = updateThinking
    const stream = newStream(app)
    app.handleEvent(stream, { type: 'judging' })
    assert.equal(app.thinkingVisible, true)
    assert.equal(app.checkingVisible, true)

    app.messages = []
    app.updateThinking()
    assert.equal(app.checkingVisible, false)
    app.messages = stream.messages
    app.updateThinking()
    assert.equal(app.checkingVisible, true)

    app.handleEvent(stream, {
      type,
      content: 'Answer',
      id: 'tool',
      name: 'LoadTopicFlow',
    })
    assert.equal(app.checkingVisible, false)
    app.handleEvent(stream, { type: 'done' })
    assert.equal(app.thinkingVisible, false)
  }
})

test('heartbeats keep a socket alive without scrolling and silence falls back to saved messages', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const { app, updateThinking } = makeApp(async (url) => {
    if (url.endsWith('turns/')) return json(turn)
    if (url.endsWith(turn.turn_id + '/')) return json({ status: 'completed' })
    return json(saved)
  })
  app.updateThinking = updateThinking
  const sending = app.sendMessage('Help', null)
  await settle()
  const { socket } = app.activeStream
  socket.receive('judging')
  assert.equal(app.checkingVisible, true)
  app.scrollToBottom = () => assert.fail('heartbeat scrolled the view')
  for (let i = 0; i < 8; i++) {
    t.mock.timers.tick(10000)
    socket.receive('heartbeat')
    assert.equal(app.checkingVisible, false)
    assert.equal(app.messages.length, 1)
  }
  app.scrollToBottom = () => {}
  socket.receive('tool_call', { id: 'lookup', name: 'Lookup' })
  t.mock.timers.tick(59000)
  assert.equal(socket.readyState, 1)
  t.mock.timers.tick(1000)
  await sending
  assert.equal(socket.readyState, 3)
  assert.equal(app.messages.at(-1).content, 'Saved answer')
  assert.equal(app.streaming, false)
})

test('a background rewrite clears checking before reattaching and reviewing again', () => {
  const { app, updateThinking } = makeApp()
  app.updateThinking = updateThinking
  const stream = newStream(app)
  app.handleEvent(stream, { type: 'judging' })
  app.messages = []
  app.updateThinking()
  app.updateThinking = () =>
    assert.fail('background heartbeat updated the view')
  app.handleEvent(stream, { type: 'heartbeat' })
  app.messages = stream.messages
  app.updateThinking = updateThinking
  app.updateThinking()
  assert.equal(app.checkingVisible, false)
  app.handleEvent(stream, { type: 'judging' })
  assert.equal(app.checkingVisible, true)
  app.handleEvent(stream, { type: 'done' })
})

test('review warnings survive streaming, reload and copying without changing answer text', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  for (const warning of [false, true]) {
    const content = 'Answer [source:court/example]'
    const item = { kind: 'assistant', content }
    if (warning) item.review_warning = warning
    const { app, context } = makeApp(async () => ({
      ok: true,
      json: async () => ({ id: 'thread-id', items: [item] }),
    }))
    app.reviewWarningText = 'Current translated warning'
    let copied
    context.navigator = {
      clipboard: {
        writeText(text) {
          copied = text
        },
      },
    }
    const stream = newStream(app)
    app.handleEvent(stream, { type: 'content_delta', ...item })
    app.handleEvent(stream, { type: 'done' })
    assert.equal(app.messages[0].content, content)
    assert.equal(app.messages[0].reviewWarning, warning)
    app.activeStream = null
    app.streaming = false
    app.threadId = null
    app.sendMessage = async () => {}
    await app.openThread('thread-id')
    assert.equal(app.messages[0].content, content)
    assert.equal(app.messages[0].reviewWarning, warning)
    app.copyMessage({
      currentTarget: { dataset: { messageId: app.messages[0].id } },
    })
    assert.equal(
      copied,
      warning ? app.reviewWarningText + '\n\nAnswer' : 'Answer'
    )
  }
})

test('initial navigation selects the right conversation or explicit question', async (t) => {
  const id = '123e4567-e89b-12d3-a456-426614174000'
  const cases = [
    ['saved thread', '?thread=' + id, id, [['', id, 'open']]],
    ['question', '?q=Help', null, [['Help', null]]],
    [
      'question over thread',
      '?thread=' + id + '&q=Help',
      null,
      [['Help', null]],
    ],
    ['new chat', '', null, [['', null, 'open']]],
    ...['../../media/x', 'threads/../..?', 'not-a-uuid'].map((value) => [
      'invalid thread: ' + value,
      '?thread=' + encodeURIComponent(value),
      null,
      [],
    ]),
  ]
  for (const [name, search, threadId, expectedTurns] of cases) {
    await t.test(name, async () => {
      const fetched = []
      const { app, context } = makeApp(async (url) => {
        fetched.push(url)
        return { ok: true, json: async () => ({ id, items: [] }) }
      })
      context.window.location = { pathname: '/chat/', search, hash: '' }
      let replaced
      context.window.history = {
        replaceState(_state, _title, url) {
          replaced = url
        },
      }
      const turns = []
      app.sendMessage = async (...args) => turns.push(args)
      app.openInitialConversation()
      await new Promise((resolve) => setImmediate(resolve))
      assert.deepEqual(
        fetched,
        threadId ? ['/api/agents/assistant/threads/' + id + '/'] : []
      )
      assert.equal(app.threadId, threadId)
      assert.deepEqual(turns, expectedTurns)
      assert.equal(replaced, '/chat/')
    })
  }
})

test('sending is blocked until the opened thread has loaded', async () => {
  const id = '123e4567-e89b-12d3-a456-426614174000'
  let resolveFetch
  const { app } = makeApp(
    () =>
      new Promise((resolve) => {
        resolveFetch = () =>
          resolve({ ok: true, json: async () => ({ id, items: [] }) })
      })
  )
  const sent = []
  app.sendMessage = async (message, threadId) => {
    sent.push([message, threadId])
  }

  const opened = app.openThread(id)
  app.updateInput({ target: { value: 'hello', style: {} } })
  assert.equal(app.loadingThread, true)
  assert.equal(app.sendDisabled, true)
  app.send()
  assert.deepEqual(sent, [])
  assert.equal(app.input, 'hello')

  resolveFetch()
  await opened
  assert.equal(app.loadingThread, false)
  assert.equal(app.sendDisabled, false)
  app.send()
  assert.deepEqual(sent, [
    ['', id],
    ['hello', id],
  ])
})

test('a failed thread load still releases the send guard', async () => {
  const { app } = makeApp(async () => ({ ok: false, status: 500 }))
  const turns = []
  app.sendMessage = async (...args) => turns.push(args)
  await app.openThread('123e4567-e89b-12d3-a456-426614174000')
  assert.equal(turns.length, 0)
  assert.match(app.messages.at(-1).html, /Unable to load this conversation/)
  assert.equal(app.loadingThread, false)
  app.updateInput({ target: { value: 'hello', style: {} } })
  assert.equal(app.sendDisabled, false)
})

test('rejoining a live reply cancels a queued opening without fetching history', async () => {
  const { app } = makeApp()
  const stream = newStream(app)
  app.threadId = 'other'
  app.messages = []
  app.pendingOpening = { navigationId: app.navigationId, threadId: 'other' }
  const turns = []
  app.sendMessage = async (...args) => turns.push(args)
  await app.openThread(stream.threadId)
  assert.equal(app.messages, stream.messages)
  assert.equal(app.pendingOpening, null)
  assert.equal(turns.length, 0)
})

test('init reads the guide flow from the page', async () => {
  const { app } = makeApp()
  app.$root = {
    dataset: { agentBase: app.base, guideFlow: 'pets/standard' },
  }
  app.openInitialConversation = () => {}
  await app.init()
  assert.equal(app.guideFlow, 'pets/standard')
})

test('a guide flow rides on new chats until one is accepted, never on an existing chat', async () => {
  const posted = []
  const { app } = makeApp(async (_url, options) => {
    if (!options.body) return json({ ...turn, status: 'completed', items: [] })
    posted.push(options.body.get('topic_flow'))
    if (posted.length < 3) throw new Error('offline')
    return json({ ...turn, intent: 'open', status: 'completed' })
  })
  app.guideFlow = 'pets/standard'
  await app.sendMessage('Help', turn.thread_id)
  await app.sendMessage('', null, 'open')
  await app.sendMessage('', null, 'open')
  await app.sendMessage('', null, 'open')
  assert.deepEqual(posted, [null, 'pets/standard', 'pets/standard', null])
  assert.equal(app.guideFlow, '')
})

test('opening an existing conversation on load drops the guide flow', async () => {
  const id = '123e4567-e89b-12d3-a456-426614174000'
  const { app, context } = makeApp(async () => json({ id, items: [] }))
  context.window.location = {
    pathname: '/chat/',
    search: '?thread=' + id,
    hash: '',
  }
  context.window.history = { replaceState() {} }
  app.sendMessage = async () => {}
  app.guideFlow = 'pets/standard'
  app.openInitialConversation()
  await settle()
  assert.equal(app.guideFlow, '')
})

test('a conversation that fails to load on open keeps the guide flow', async () => {
  const id = '123e4567-e89b-12d3-a456-426614174000'
  const { app, context } = makeApp(async () => {
    throw new Error('offline')
  })
  context.window.location = {
    pathname: '/chat/',
    search: '?thread=' + id,
    hash: '',
  }
  context.window.history = { replaceState() {} }
  app.guideFlow = 'pets/standard'
  app.openInitialConversation()
  await settle()
  assert.equal(app.guideFlow, 'pets/standard')
})

test('opening a conversation sends one automatic turn and keeps drafts', async () => {
  const { app } = makeApp(async () => ({
    ok: true,
    json: async () => ({ id: 'saved', items: [] }),
  }))
  const turns = []
  app.sendMessage = async (...args) => turns.push(args)
  await app.openThread('saved')
  app.input = 'A draft'
  await app.openThread('saved')
  assert.equal(turns.length, 1)
  assert.deepEqual(turns[0], ['', 'saved', 'open'])
  assert.equal(app.input, 'A draft')
})

test('new chat opens automatically but a running reply queues only the latest visit', async () => {
  const { app } = makeApp(async (url) => ({
    ok: true,
    json: async () => ({
      id: url.includes('/first/') ? 'first' : 'last',
      items: [],
    }),
  }))
  const turns = []
  app.sendMessage = async (...args) => turns.push(args)
  newStream(app)
  app.threadId = 'thread-id'
  app.newChat()
  await app.openThread('first')
  await app.openThread('last')
  assert.equal(turns.length, 0)
  app.streaming = false
  app.activeStream = null
  app.startPendingOpening()
  assert.deepEqual(turns, [['', 'last', 'open']])
  app.newChat()
  assert.deepEqual(turns.at(-1), ['', null, 'open'])
})

test('late history cannot replace a newer selection or start its opening', async () => {
  let finishFirst
  const { app } = makeApp((url) => {
    const id = url.includes('/first/') ? 'first' : 'last'
    const response = { ok: true, json: async () => ({ id, items: [] }) }
    return id === 'first'
      ? new Promise((resolve) => {
          finishFirst = () => resolve(response)
        })
      : Promise.resolve(response)
  })
  const turns = []
  app.sendMessage = async (...args) => turns.push(args)
  const first = app.openThread('first')
  await app.openThread('last')
  finishFirst()
  await first
  assert.equal(app.threadId, 'last')
  assert.deepEqual(turns, [['', 'last', 'open']])
})

test('automatic streaming posts no user text or attachments and preserves composer', async () => {
  let posted
  const { app } = makeApp(async (_url, options) => {
    if (options.method === 'GET')
      return json({
        id: turn.thread_id,
        items: [{ kind: 'assistant', content: 'Welcome.' }],
      })
    posted = options.body
    return json({ ...turn, intent: 'open', client_timezone_invalid: true })
  })
  app.input = 'My draft'
  app.attachments = [{ id: 'attachment' }]
  app.hasAttachments = true
  const opening = app.sendMessage('', null, 'open')
  await settle()
  app.activeStream.socket.receive('content_delta', { content: 'Welcome.' })
  app.activeStream.socket.receive('done')
  await opening
  assert.equal(posted.get('intent'), 'open')
  assert.equal(posted.has('message'), false)
  assert.equal(posted.has('attachment_ids'), false)
  assert.equal(app.messages.length, 1)
  assert.equal(app.messages[0].role, 'assistant')
  assert.equal(app.input, 'My draft')
  assert.equal(app.attachments[0].id, 'attachment')
})

test('network drop uses the fallback card renderer', async () => {
  const { app, context } = makeApp(async () => {
    throw new Error('connection dropped')
  })
  const reports = []
  context.window.lpLogger = (options) => reports.push(options)

  await app.sendMessage('Help', null)

  const fallback = app.messages.at(-1)
  assert.match(fallback.html, /Browse the help topics/)
  assert.match(fallback.html, /href="\/"/)
  assert.equal(
    app.messages.filter((item) => item.html.includes('Browse the help topics'))
      .length,
    1
  )
  assert.equal(app.streaming, false)
  assert.equal(reports.length, 1)
  assert.equal(reports[0].msg, 'Chat stream failed')
})

test('external and protocol-relative fallback URLs become home links', () => {
  const { app } = makeApp()
  for (const fallbackUrl of [
    'https://evil.example',
    '//evil.example',
    '/\\evil.example',
  ]) {
    const stream = newStream(app)
    app.handleEvent(stream, {
      type: 'error',
      message: 'Safe copy',
      fallback_url: fallbackUrl,
      fallback_label: 'Continue',
    })
    assert.match(app.messages.at(-1).html, /href="\/"/)
  }
})

test('a stream drop preserves partial text and renders one incomplete fallback', () => {
  const { app } = makeApp()
  const stream = newStream(app)
  app.handleEvent(stream, { type: 'content_delta', content: 'Partial answer' })
  app.handleEvent(stream, {
    type: 'error',
    message: 'Safe error copy',
    fallback_url: '/t/franklin-county-oh/eviction/tenant/',
    fallback_label: 'Continue the eviction guide',
  })
  app.failStream(stream, { message: 'duplicate' })

  assert.equal(app.messages[0].content, 'Partial answer')
  assert.equal(app.messages[1].content, 'This response may be incomplete.')
  assert.match(app.messages[2].html, /Continue the eviction guide/)
  assert.equal(
    app.messages.filter((item) =>
      item.html.includes('Continue the eviction guide')
    ).length,
    1
  )
})

test('a lost receipt retries the same submission only for an established session', async () => {
  for (const ready of [true, false]) {
    const ids = []
    const { app, context } = makeApp(async (url, options) => {
      if (options.method === 'GET') return json(saved)
      ids.push(options.body.get('submission_id'))
      if (ids.length === 1) throw new Error('lost receipt')
      return json(turn)
    })
    app.sessionReady = ready
    const sending = app.sendMessage('Help', null)
    await settle()
    assert.match(ids[0], /^[a-f0-9-]{36}$/)
    assert.equal(ids.length, ready ? 2 : 1)
    if (ready) {
      assert.equal(ids[0], ids[1])
      const { socket } = app.activeStream
      assert.equal(socket.url, 'wss://portal.test/ws/chat/' + turn.turn_id)
      assert.equal(context.window.history.state.chatTurn, turn.turn_id)
      socket.receive('content_delta', { content: 'Saved ' })
      socket.receive('content_delta', { content: 'answer' })
      assert.equal(app.messages.at(-1).content, 'Saved answer')
      socket.receive('done')
      assert.equal(socket.readyState, 3)
    }
    await sending
    if (ready) {
      assert.equal(app.messages.at(-1).content, 'Saved answer')
      assert.equal(context.window.history.state.chatTurn, null)
    }
    assert.equal(app.streaming, false)
  }
})

for (const status of [403, 409]) {
  test(`a retry rejected with ${status} asks the user to check their chats before resending`, async () => {
    let attempts = 0
    const { app } = makeApp(async () => {
      attempts++
      if (attempts === 1) throw new Error('lost receipt')
      return { ok: false, status }
    })
    app.sessionReady = true
    await app.sendMessage('Help', null)

    assert.equal(attempts, 2)
    assert.match(
      app.messages.at(-1).content,
      /check your chats before sending/i
    )
    assert.equal(app.composerDisabled, false)
  })
}

test('a new chat rejected with 409 asks for a reload without following an unknown thread', async () => {
  const requests = []
  const { app } = makeApp(async (url) => {
    requests.push(url)
    return { ok: false, status: 409 }
  })
  await app.sendMessage('', null, 'open')

  assert.deepEqual(requests, [app.base + 'turns/'])
  assert.match(app.messages.at(-1).content, /open this chat.*reload/i)
  assert.equal(app.composerDisabled, false)
})

const followUp = {
  ...turn,
  turn_id: '36aa7981-350c-4c58-a51c-65f9d15cf147',
  sequence: 2,
}
const queuedHistory = {
  ...saved,
  items: [...saved.items, { kind: 'user', content: 'Another question' }],
  outstanding_turns: [followUp],
}

for (const status of ['queued', 'completed']) {
  test(`a streamed reply catches up with another tab's ${status} turn`, async () => {
    const requests = []
    const { app, context } = makeApp(async (url) => {
      requests.push(url)
      if (url.endsWith('turns/')) return json(turn)
      if (status === 'queued' && requests.length === 2)
        return json(queuedHistory)
      if (url.endsWith(followUp.turn_id + '/'))
        return json({ status: 'completed' })
      return json({
        ...saved,
        items: [
          ...queuedHistory.items,
          { kind: 'assistant', content: 'Another answer' },
        ],
      })
    })

    const sending = app.sendMessage('Help', turn.thread_id)
    await settle()
    const { socket } = app.activeStream
    socket.receive('content_delta', { content: 'Saved answer' })
    socket.receive('done')
    await sending

    const history = app.base + 'threads/' + turn.thread_id + '/'
    const expected = [app.base + 'turns/', history]
    if (status === 'queued')
      expected.push(app.base + 'turns/' + followUp.turn_id + '/', history)
    assert.deepEqual(requests, expected)
    assert.deepEqual(
      Array.from(app.messages, (m) => m.content),
      ['Help', 'Saved answer', 'Another question', 'Another answer']
    )
    assert.equal(context.window.history.state.chatTurn, null)
    assert.equal(app.composerDisabled, false)
  })
}

test('a late refresh leaves the newly selected conversation alone', async () => {
  let refresh
  const requests = []
  const { app } = makeApp(async (url) => {
    requests.push(url)
    if (url.endsWith('turns/')) return json(turn)
    if (url.endsWith('/other/'))
      return json({ id: 'other', items: [{ kind: 'user', content: 'Other' }] })
    if (url.endsWith(turn.thread_id + '/'))
      return new Promise((resolve) => {
        refresh = () => resolve(json(queuedHistory))
      })
    throw new Error('Unexpected request')
  })
  const sending = app.sendMessage('Help', turn.thread_id)
  await settle()
  app.activeStream.socket.receive('done')
  await settle()
  await app.openThread('other', {})
  refresh()
  await sending
  assert.deepEqual(requests, [
    app.base + 'turns/',
    app.base + 'threads/' + turn.thread_id + '/',
    app.base + 'threads/other/',
  ])
  assert.equal(app.threadId, 'other')
  assert.deepEqual(
    Array.from(app.messages, (m) => m.content),
    ['Other']
  )
  assert.equal(app.composerDisabled, false)
})

test('a failed refresh after done keeps the complete reply and offers a reload', async () => {
  const { app } = makeApp(async (url) => {
    if (url.endsWith('turns/')) return json(turn)
    throw new Error('history unavailable')
  })
  const sending = app.sendMessage('Help', null)
  await settle()
  const { socket } = app.activeStream
  socket.receive('content_delta', { content: 'Complete answer' })
  socket.receive('done')
  await sending
  assert.equal(app.messages.length, 3)
  assert.equal(app.messages[1].content, 'Complete answer')
  assert.match(app.messages[2].content, /refresh.*reload/i)
  assert.equal(app.composerDisabled, false)
})

test('a dropped socket follows status and replaces partial text with saved history', async () => {
  const requests = []
  const { app } = makeApp(async (url, options) => {
    requests.push([url, options.method])
    if (requests.length === 1) return json(turn)
    if (requests.length === 2) return json({ status: 'completed' })
    return json(saved)
  })
  const sending = app.sendMessage('Help', null)
  await settle()
  const { socket } = app.activeStream
  socket.receive('content_delta', { content: 'Partial' })
  socket.close()
  await sending
  assert.deepEqual(requests, [
    [app.base + 'turns/', 'POST'],
    [app.base + 'turns/' + turn.turn_id + '/', 'GET'],
    [app.base + 'threads/' + turn.thread_id + '/', 'GET'],
  ])
  assert.deepEqual(
    Array.from(app.messages, (m) => m.content),
    ['Help', 'Saved answer']
  )
  assert.equal(app.activeStream, null)
  assert.equal(app.composerDisabled, false)
  app.input = 'Follow-up'
  app.refreshSendState()
  assert.equal(app.sendDisabled, false)
})

test('status failure keeps the turn for reload and preserves partial text', async () => {
  const { app, context } = makeApp(async (url) => {
    if (url.endsWith('turns/')) return json(turn)
    throw new Error('no status')
  })
  const sending = app.sendMessage('Help', null)
  await settle()
  const { socket } = app.activeStream
  socket.receive('content_delta', { content: 'Partial' })
  socket.close()
  await sending
  assert.equal(app.messages[1].content, 'Partial')
  assert.match(app.messages.at(-1).html, /Reload this page/)
  assert.equal(context.window.history.state.chatTurn, turn.turn_id)
})

test('Stop before submission, on the socket and while polling targets just this turn', async () => {
  for (const phase of ['pending', 'connected', 'polling']) {
    const stops = []
    const { app } = makeApp(async (url, options) => {
      if (url.endsWith('turns/')) return json(turn)
      if (url.endsWith('stop/')) {
        stops.push([
          url,
          options.method,
          options.body.get('csrfmiddlewaretoken'),
        ])
        return json({ status: 'stopped' })
      }
      if (url.endsWith(turn.turn_id + '/')) return json({ status: 'running' })
      return json({ ...saved, items: saved.items.slice(0, 1) })
    })
    app.csrfToken = () => 'token'
    const sending = app.sendMessage('Help', null)
    if (phase !== 'pending') await settle()
    const { socket } = app.activeStream
    if (phase === 'polling') {
      socket.close()
      await settle()
      assert.equal(app.waitingForReply, true)
    }
    app.stop()
    app.stop()
    assert.equal(app.stoppingReply, true)
    if (phase === 'connected') {
      assert.deepEqual(socket.sent, ['stop'])
      socket.receive('stopped')
      socket.receive('done')
    }
    await sending
    assert.deepEqual(
      stops,
      phase === 'connected'
        ? []
        : [[app.base + 'turns/' + turn.turn_id + '/stop/', 'POST', 'token']]
    )
    assert.equal(app.messages.length, 1)
    assert.equal(app.streaming, false)
  }
})

test('reload and an opening conflict follow existing work without a second greeting', async () => {
  for (const mode of ['reload', 'conflict', 'interrupted']) {
    let submissions = 0
    let reads = 0
    const { app } = makeApp(async (url, options) => {
      if (options.method === 'POST') {
        submissions++
        return { ok: false, status: 409 }
      }
      if (url.endsWith(turn.turn_id + '/'))
        return json({
          ...turn,
          status: mode === 'interrupted' ? 'interrupted' : 'completed',
        })
      reads++
      return json(
        reads === 1
          ? {
              ...saved,
              items: [],
              outstanding_turns: mode === 'interrupted' ? [] : [turn],
            }
          : saved
      )
    })
    if (mode === 'conflict') await app.sendMessage('', turn.thread_id, 'open')
    else await app.openThread(turn.thread_id, { chatTurn: turn.turn_id })
    await settle()
    assert.equal(submissions, mode === 'conflict' ? 1 : 0)
    assert.equal(app.streaming, false)
    assert.equal(app.messages[1].content, 'Saved answer')
    if (mode === 'interrupted')
      assert.match(app.messages.at(-1).html, /Browse the help topics/)
  }
})

test('stream failure clears pending tool spinners and preserves completed cards', () => {
  const { app } = makeApp()
  const stream = newStream(app)
  app.handleEvent(stream, {
    type: 'tool_call',
    id: 'completed-call',
    name: 'completed tool',
    args: {},
    render_mode: 'custom',
  })
  app.handleEvent(stream, {
    type: 'tool_response',
    id: 'completed-call',
    render_mode: 'custom',
    render_html: '<p>Completed</p>',
  })
  app.handleEvent(stream, {
    type: 'tool_call',
    id: 'pending-call',
    name: 'pending tool',
    args: {},
    render_mode: 'custom',
  })

  app.failStream(stream)

  assert.equal(app.messages[0].status, 'done')
  assert.equal(app.messages[1].status, 'failed')
  assert.equal(app.messages[1].pending, false)
  assert.equal(app.messages[1].showCallCustom, false)
  assert.equal(
    app.messages.filter((item) => item.html.includes('Browse the help topics'))
      .length,
    1
  )
})

for (const scenario of [
  'normal completion',
  'judged completion',
  'request failure',
  'another control focused',
  'thread switched',
  'attachment dialog open',
  'delete confirmation open',
  'another stream started',
  'page inactive',
]) {
  test(`composer focus after ${scenario}`, async () => {
    const { app, context } = makeApp(async (url) => {
      if (scenario === 'request failure') throw new Error('offline')
      return json(url.endsWith('turns/') ? turn : saved)
    })
    const callbacks = []
    let focused = false
    app.$nextTick = (callback) => callbacks.push(callback)
    app.$refs.input = {
      disabled: true,
      focus(options) {
        assert.equal(this.disabled, false)
        assert.equal(options.preventScroll, true)
        focused = true
      },
    }
    context.document.activeElement = context.document.body

    const sending = app.sendMessage('Help', null)
    if (scenario !== 'request failure') {
      await settle()
      const { socket } = app.activeStream
      if (scenario === 'judged completion') socket.receive('judging')
      socket.receive('content_delta', { content: 'Answer' })
      socket.receive('done')
    }
    await sending
    assert.equal(app.streaming, false)
    assert.equal(focused, false)
    // Alpine re-enables the input before nextTick callbacks run.
    app.$refs.input.disabled = false
    if (scenario === 'another control focused')
      context.document.activeElement = {}
    if (scenario === 'thread switched') app.messages = []
    if (scenario === 'attachment dialog open') app.attachOpen = true
    if (scenario === 'delete confirmation open') app.confirmingDelete = true
    if (scenario === 'another stream started') app.streaming = true
    if (scenario === 'page inactive') context.document.hasFocus = () => false
    callbacks.forEach((callback) => callback())

    assert.equal(
      focused,
      ['normal completion', 'judged completion', 'request failure'].includes(
        scenario
      )
    )
  })
}

// The briefcase refresh runs with no DOM in Node, so the parser and the
// mounted panel are stand-ins that only honor the selector the app uses.
function mountBriefcase(app, context) {
  context.DOMParser = class {
    parseFromString(html) {
      return {
        querySelector(selector) {
          if (selector !== '[data-briefcase-facts]') return null
          if (!html.includes('data-briefcase-facts')) return null
          return { html, cloneNode: () => ({ html }) }
        },
      }
    }
  }
  const panel = { html: 'initial', replaced: [] }
  panel.replaceWith = (node) => panel.replaced.push(node.html)
  app.$root = {
    dataset: {
      agentBase: '/api/agents/assistant/',
      briefcaseUrl: '/chat/briefcase/',
      citationChips: 'false',
      reviewWarning: 'Warning',
    },
    querySelectorAll: (selector) =>
      selector === '[data-briefcase-facts]' ? [panel] : [],
  }
  app.openInitialConversation = () => {}
  app.init()
  return panel
}

test('briefcase_changed swaps in the fetched fragment, even for a detached stream', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const requested = []
  const { app, context } = makeApp(async (url) => {
    requested.push(url)
    return {
      ok: true,
      text: async () => '<div data-briefcase-facts>County: Cass</div>',
    }
  })
  const panel = mountBriefcase(app, context)
  const stream = newStream(app)
  app.messages = []
  app.threadId = 'viewed-thread'

  app.handleEvent(stream, { type: 'briefcase_changed' })
  for (let index = 0; index < 10; index++) await Promise.resolve()

  assert.deepEqual(requested, ['/chat/briefcase/?thread_id=viewed-thread'])
  assert.deepEqual(panel.replaced, [
    '<div data-briefcase-facts>County: Cass</div>',
  ])
})

test('a fragment without the briefcase hook leaves the panel alone', async () => {
  const { app, context } = makeApp(async () => ({
    ok: true,
    text: async () => '<p>Not the panel</p>',
  }))
  const panel = mountBriefcase(app, context)

  await app.refreshBriefcase()

  assert.deepEqual(panel.replaced, [])
})

test('only the latest briefcase fetch swaps the panel', async () => {
  const pending = []
  const { app, context } = makeApp(
    () =>
      new Promise((resolve) => {
        pending.push((html) => resolve({ ok: true, text: async () => html }))
      })
  )
  const panel = mountBriefcase(app, context)

  // Two refreshes in flight; the earlier request resolves last.
  app.threadId = 'first-thread'
  const first = app.refreshBriefcase()
  app.threadId = 'second-thread'
  const second = app.refreshBriefcase()
  pending[1]('<div data-briefcase-facts>Burleigh</div>')
  await second
  pending[0]('<div data-briefcase-facts>Cass</div>')
  await first

  assert.deepEqual(panel.replaced, ['<div data-briefcase-facts>Burleigh</div>'])
})

// An after-reply card streams in before the reply that explains it. The chat
// keeps it below that reply as the text arrives (#1091).
test('a streamed after-reply card stays below the reply', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const { app } = makeApp()
  const stream = newStream(app)
  stream.messages.push({ isUser: true, content: 'here is my ticket' })

  app.handleEvent(stream, {
    type: 'tool_call',
    id: 'review',
    name: 'ReviewFacts',
    after_reply: true,
  })
  app.handleEvent(stream, { type: 'tool_response', id: 'review' })
  app.handleEvent(stream, { type: 'tool_call', id: 'lookup', name: 'Lookup' })
  app.handleEvent(stream, { type: 'tool_response', id: 'lookup' })
  app.handleEvent(stream, { type: 'content_delta', content: 'Your court ' })
  app.handleEvent(stream, { type: 'content_delta', content: 'date is May 4.' })

  assert.deepEqual(
    Array.from(stream.messages, (m) => m.toolId || m.content),
    ['here is my ticket', 'lookup', 'Your court date is May 4.', 'review']
  )
})

test('streaming text above an after-reply card hides the thinking row', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const { app, updateThinking } = makeApp()
  app.updateThinking = updateThinking
  const stream = newStream(app)
  app.messages = stream.messages
  stream.messages.push({ isUser: true, content: 'here is my ticket' })

  app.handleEvent(stream, {
    type: 'tool_call',
    id: 'review',
    name: 'ReviewFacts',
    after_reply: true,
  })
  assert.equal(app.thinkingVisible, false, 'card spinner is showing')
  app.handleEvent(stream, { type: 'tool_response', id: 'review' })
  assert.equal(app.thinkingVisible, true, 'waiting on the reply')
  app.handleEvent(stream, { type: 'content_delta', content: 'Your court' })
  assert.equal(app.thinkingVisible, false, 'the reply is streaming')
})

// A tool that starts after the review card goes in above that card, so the
// card is no longer last. Its spinner still stands in for the thinking row.
test('a tool running above an after-reply card hides the thinking row', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const { app, updateThinking } = makeApp()
  app.updateThinking = updateThinking
  const stream = newStream(app)
  app.messages = stream.messages
  stream.messages.push({ isUser: true, content: 'here is my ticket' })

  app.handleEvent(stream, {
    type: 'tool_call',
    id: 'review',
    name: 'ReviewFacts',
    after_reply: true,
  })
  app.handleEvent(stream, { type: 'tool_response', id: 'review' })
  app.handleEvent(stream, {
    type: 'tool_call',
    id: 'query',
    name: 'QueryDocument',
  })
  assert.equal(app.thinkingVisible, false, 'the query spinner is showing')
})

test('toolbar actions wait for the first question', async () => {
  const { app } = makeApp()
  app.sendMessage = app.sendMessage.bind(app)
  app.newChat()
  assert.equal(app.hasQuestion, false)
  assert.equal(app.noQuestion, true)
  app.streaming = false
  app.activeStream = null
  await app.sendMessage('', null, 'open')
  assert.equal(app.hasQuestion, false)
  app.streaming = false
  app.activeStream = null
  await app.sendMessage('How much does it cost?', null)
  assert.equal(app.hasQuestion, true)
  assert.equal(app.noQuestion, false)
  app.streaming = false
  app.activeStream = null
  app.newChat()
  assert.equal(app.hasQuestion, false)
})

test('an opened thread shows its actions only once it holds a question', async () => {
  for (const [items, expected] of [
    [[{ kind: 'assistant', content: 'Hello.' }], false],
    [
      [
        { kind: 'assistant', content: 'Hello.' },
        { kind: 'user', content: 'How much?' },
      ],
      true,
    ],
  ]) {
    const { app } = makeApp(async () => ({
      ok: true,
      json: async () => ({ id: 'saved', items }),
    }))
    app.sendMessage = async () => {}
    await app.openThread('saved')
    assert.equal(app.hasQuestion, expected)
    assert.equal(app.noQuestion, !expected)
  }
})

test('a suggested prompt fills the box and enables Send without sending', () => {
  const posts = []
  const { app } = makeApp(async (url) => {
    posts.push(url)
    throw new Error('offline')
  })
  let focused = false
  let resized = false
  app.$refs.input = {
    style: {},
    scrollHeight: 40,
    focus() {
      focused = true
    },
  }
  const resize = app.autoResize.bind(app)
  app.autoResize = (el) => {
    resized = el === app.$refs.input
    resize(el)
  }

  app.usePrompt({
    currentTarget: { dataset: { prompt: 'Do I have to publish a notice?' } },
  })

  assert.equal(app.input, 'Do I have to publish a notice?')
  assert.equal(app.sendDisabled, false)
  assert.equal(focused, true)
  assert.equal(resized, true)
  assert.equal(app.messages.length, 0)
  assert.deepEqual(posts, [])
})

test('suggested prompts stay hidden while a thread loads', async () => {
  let release
  const { app } = makeApp(
    () =>
      new Promise((resolve) => {
        release = () =>
          resolve({
            ok: true,
            json: async () => ({
              id: 'saved',
              items: [{ kind: 'assistant', content: 'Hello.' }],
            }),
          })
      })
  )
  app.sendMessage = async () => {}
  assert.equal(app.showPrompts, true)
  const opening = app.openThread('saved')
  assert.equal(app.showPrompts, false)
  release()
  await opening
  assert.equal(app.showPrompts, true)
})

function refusal(code) {
  return async () => ({
    ok: false,
    status: 403,
    json: async () => ({
      error: 'Agree to the Terms of Use to continue.',
      code,
    }),
  })
}

test('a terms refusal reloads the page instead of showing an error', async () => {
  const { app, context } = makeApp(refusal('terms_required'))
  let reloads = 0
  context.window.location = { reload: () => reloads++ }
  const reports = []
  context.window.lpLogger = (options) => reports.push(options)

  await app.sendMessage('Help', null)

  assert.equal(reloads, 1)
  assert.equal(
    app.messages.some((item) => item.html.includes('Browse the help topics')),
    false
  )
  assert.equal(reports.length, 0)
  assert.equal(app.streaming, false)
})

test('another 403 still shows the fallback without reloading', async () => {
  const { app, context } = makeApp(refusal('forbidden'))
  let reloads = 0
  context.window.location = { reload: () => reloads++ }

  await app.sendMessage('Help', null)

  assert.equal(reloads, 0)
  assert.match(app.messages.at(-1).html, /Browse the help topics/)
})

function stepLocation() {
  const page = { reloads: 0, urls: [] }
  page.location = {
    pathname: '/chat/',
    search: '',
    hash: '',
    reload: () => page.reloads++,
    assign: (url) => page.urls.push(url),
  }
  return page
}

test('a terms refusal in a conversation comes back to it after the step', async () => {
  const { app, context } = makeApp(refusal('terms_required'))
  const page = stepLocation()
  context.window.location = page.location

  await app.sendMessage('Help', 'thread-1')

  assert.deepEqual(page.urls, ['/chat/?thread=thread-1'])
  assert.equal(page.reloads, 0)
})

test('a terms refusal on opening a conversation goes to the step', async () => {
  const id = '123e4567-e89b-12d3-a456-426614174000'
  const { app, context } = makeApp(refusal('terms_required'))
  const page = stepLocation()
  context.window.location = page.location

  await app.openThread(id)

  assert.deepEqual(page.urls, [`/chat/?thread=${id}`])
  assert.equal(
    app.messages.some((item) =>
      item.html.includes('Unable to load this conversation')
    ),
    false
  )
})

test('a late terms refusal from a conversation left behind is ignored', async () => {
  const first = '123e4567-e89b-12d3-a456-426614174000'
  const second = '123e4567-e89b-12d3-a456-426614174001'
  const refused = refusal('terms_required')
  const held = []
  const { app, context } = makeApp(
    (url) =>
      new Promise((resolve) => {
        held.push({ url, release: async () => resolve(await refused()) })
      })
  )
  const page = stepLocation()
  context.window.location = page.location

  const openingFirst = app.openThread(first)
  const openingSecond = app.openThread(second)
  await held.find((h) => h.url.includes(first)).release()
  await openingFirst
  await held.find((h) => h.url.includes(second)).release()
  await openingSecond

  assert.deepEqual(page.urls, [`/chat/?thread=${second}`])
})
