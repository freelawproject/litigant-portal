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
    AbortController,
    FormData,
    TextDecoder,
    URLSearchParams,
    console: { ...console, error() {} },
    fetch: fetchImpl,
    setTimeout,
    clearTimeout,
    window: {},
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
  const stream = {
    threadId: 'thread-id',
    messages: app.messages,
    openIndex: null,
    failureRendered: false,
    terminal: false,
    receivedFirstStreamEvent: false,
    inFlightToolIds: [],
    hadAssistantText: false,
    controller: new AbortController(),
  }
  app.activeStream = stream
  app.streaming = true
  return stream
}

function sse(type, fields = {}) {
  return new TextEncoder().encode(
    'data: ' + JSON.stringify({ type, ...fields }) + '\n\n'
  )
}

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

test('invalid timezone logs once and keeps attached or detached streams running', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  for (const detached of [false, true]) {
    const { app, context } = makeApp()
    const reports = []
    context.window.lpLogger = (options) => reports.push({ ...options })
    const stream = newStream(app)
    if (detached) app.messages = []

    app.handleEvent(stream, {
      type: 'thread',
      thread_id: 'thread-id',
      client_timezone_invalid: true,
    })
    assert.equal(stream.terminal, false)
    assert.equal(stream.controller.signal.aborted, false)
    assert.equal(stream.messages.length, 0)
    app.handleEvent(stream, {
      type: 'content_delta',
      content: 'Healthy answer',
    })
    app.handleEvent(stream, { type: 'done' })

    assert.deepEqual(reports, [
      { type: 'warning', msg: 'Client timezone unavailable; using UTC' },
    ])
    assert.equal(stream.messages.length, 1)
    assert.equal(stream.messages[0].content, 'Healthy answer')
    assert.equal(stream.failureRendered, false)
  }
})

test('timezone flag is silent unless true and the logger is optional', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  for (const invalid of [undefined, false, true]) {
    const { app, context } = makeApp()
    if (invalid !== true) {
      context.window.lpLogger = () => assert.fail('unexpected warning')
    }
    const stream = newStream(app)
    app.handleEvent(stream, {
      type: 'thread',
      thread_id: 'thread-id',
      client_timezone_invalid: invalid,
    })
    app.handleEvent(stream, {
      type: 'content_delta',
      content: 'Healthy answer',
    })
    app.handleEvent(stream, { type: 'done' })
    assert.equal(stream.messages.length, 1)
    assert.equal(stream.messages[0].content, 'Healthy answer')
    assert.equal(stream.controller.signal.aborted, false)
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
    assert.ok(stream.stallTimer)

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

test('judging followed by silence reaches the fallback', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const { app, updateThinking } = makeApp()
  app.updateThinking = updateThinking
  const stream = newStream(app)
  app.handleEvent(stream, { type: 'judging' })
  t.mock.timers.tick(59000)
  assert.equal(stream.failureRendered, false)
  t.mock.timers.tick(1000)
  assert.equal(stream.failureRendered, true)
  assert.equal(stream.controller.signal.aborted, true)
  assert.equal(app.checkingVisible, false)
  assert.match(app.messages.at(-1).html, /Browse the help topics/)
})

test('heartbeats keep buffered work alive without rendering or scrolling', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  for (const checking of [false, true]) {
    const { app, updateThinking } = makeApp()
    app.updateThinking = updateThinking
    const stream = newStream(app)
    app.handleEvent(stream, { type: checking ? 'judging' : 'heartbeat' })
    app.scrollToBottom = () => assert.fail('heartbeat scrolled the view')
    for (let index = 0; index < 8; index++) {
      t.mock.timers.tick(10000)
      app.handleEvent(stream, { type: 'heartbeat' })
      assert.equal(stream.failureRendered, false)
      assert.equal(app.checkingVisible, false)
      assert.equal(app.messages.length, 0)
    }
    t.mock.timers.tick(59000)
    assert.equal(stream.failureRendered, false)
    app.scrollToBottom = () => {}
    t.mock.timers.tick(1000)
    assert.equal(stream.failureRendered, true)
  }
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
    posted = options.body
    return {
      ok: true,
      body: new ReadableStream({
        start(controller) {
          controller.enqueue(sse('thread', { thread_id: 'opened' }))
          controller.enqueue(sse('content_delta', { content: 'Welcome.' }))
          controller.enqueue(sse('done'))
          controller.close()
        },
      }),
    }
  })
  app.input = 'My draft'
  app.attachments = [{ id: 'attachment' }]
  app.hasAttachments = true
  await app.sendMessage('', null, 'open')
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

test('initial-response timeout resolves a silent initial stream', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const { app } = makeApp(async (_url, options) => ({
    ok: true,
    body: {
      getReader: () => ({
        read: () =>
          new Promise((_resolve, reject) => {
            if (options.signal.aborted) return reject(new Error('aborted'))
            options.signal.addEventListener('abort', () =>
              reject(new Error('aborted'))
            )
          }),
      }),
    },
  }))
  const pending = app.sendMessage('Help', null)
  for (let index = 0; index < 10; index++) await Promise.resolve()
  t.mock.timers.tick(30000)
  await pending

  assert.match(app.messages.at(-1).html, /Browse the help topics/)
  assert.equal(
    app.messages.filter((item) => item.html.includes('Browse the help topics'))
      .length,
    1
  )
})

test('early lifecycle events clear the initial deadline and reset the stall watchdog', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  for (const type of ['thread', 'state']) {
    let reads = 0
    let resolveRead
    const { app } = makeApp(async (_url, options) => ({
      ok: true,
      body: {
        getReader: () => ({
          read: () => {
            if (reads++ === 0) {
              return Promise.resolve({
                value: sse(type, { thread_id: 'thread-id', state: {} }),
                done: false,
              })
            }
            return new Promise((resolve, reject) => {
              resolveRead = resolve
              options.signal.addEventListener('abort', () =>
                reject(new Error('aborted'))
              )
            })
          },
          cancel: async () => {},
          releaseLock: () => {},
        }),
      },
    }))
    const pending = app.sendMessage('Help', null)
    for (let index = 0; index < 10; index++) await Promise.resolve()
    t.mock.timers.tick(30000)
    assert.equal(app.activeStream.failureRendered, false)
    assert.equal(app.streaming, true)

    resolveRead({ value: sse('state', { state: {} }), done: false })
    for (let index = 0; index < 10; index++) await Promise.resolve()
    t.mock.timers.tick(59000)
    assert.equal(app.activeStream.failureRendered, false)
    t.mock.timers.tick(1000)
    await pending
    assert.match(app.messages.at(-1).html, /Browse the help topics/)
    assert.equal(app.streaming, false)
  }
})

test('silent stall resolves after activity stops', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let released = false
  const { app } = makeApp(async (_url, options) => {
    let reads = 0
    return {
      ok: true,
      body: {
        getReader: () => ({
          read: () => {
            if (reads++ === 0) {
              return Promise.resolve({
                value: sse('content_delta', { content: 'Started' }),
                done: false,
              })
            }
            return new Promise((_resolve, reject) => {
              if (options.signal.aborted) return reject(new Error('aborted'))
              options.signal.addEventListener('abort', () =>
                reject(new Error('aborted'))
              )
            })
          },
          cancel: async () => {},
          releaseLock: () => {
            released = true
          },
        }),
      },
    }
  })
  const pending = app.sendMessage('Help', null)
  for (let index = 0; index < 10; index++) await Promise.resolve()
  t.mock.timers.tick(60000)
  await pending

  assert.equal(app.messages[1].content, 'Started')
  assert.equal(app.messages[2].content, 'This response may be incomplete.')
  assert.match(app.messages.at(-1).html, /Browse the help topics/)
  assert.equal(released, true)
})

test('tool response resumes the stall watchdog', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const { app } = makeApp()
  const stream = newStream(app)
  app.handleEvent(stream, { type: 'content_delta', content: 'A' })
  t.mock.timers.tick(59000)
  app.handleEvent(stream, {
    type: 'tool_call',
    id: 'call-1',
    name: 'tool',
    args: {},
  })
  t.mock.timers.tick(59000)
  assert.equal(stream.failureRendered, false)
  app.handleEvent(stream, {
    type: 'tool_response',
    id: 'call-1',
    render_mode: 'default',
    render_data: {},
  })
  t.mock.timers.tick(59000)
  assert.equal(stream.failureRendered, false)
  t.mock.timers.tick(1000)
  assert.equal(stream.failureRendered, true)
  assert.equal(
    app.messages.filter((item) => item.html.includes('Browse the help topics'))
      .length,
    1
  )
})

test('a tool can run longer than the stall interval, then a later stall fails', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let resolveToolResponse
  let reads = 0
  const { app } = makeApp(async (_url, options) => ({
    ok: true,
    body: {
      getReader: () => ({
        read: () => {
          reads++
          if (reads === 1) {
            return Promise.resolve({
              value: sse('tool_call', {
                id: 'call-1',
                name: 'tool',
                args: {},
                render_mode: 'default',
              }),
              done: false,
            })
          }
          if (reads === 2) {
            return new Promise((resolve) => {
              resolveToolResponse = resolve
            })
          }
          return new Promise((_resolve, reject) => {
            if (options.signal.aborted) return reject(new Error('aborted'))
            options.signal.addEventListener('abort', () =>
              reject(new Error('aborted'))
            )
          })
        },
        cancel: async () => {},
        releaseLock: () => {},
      }),
    },
  }))

  const pending = app.sendMessage('Help', null)
  for (let index = 0; index < 10; index++) await Promise.resolve()
  t.mock.timers.tick(120000)
  assert.equal(
    app.messages.some((item) => item.html.includes('Browse the help topics')),
    false
  )

  resolveToolResponse({
    value: sse('tool_response', {
      id: 'call-1',
      render_mode: 'default',
      render_data: { result: 'finished' },
    }),
    done: false,
  })
  for (let index = 0; index < 10; index++) await Promise.resolve()
  assert.equal(app.messages[1].status, 'done')
  assert.equal(
    app.messages.some((item) => item.html.includes('Browse the help topics')),
    false
  )

  t.mock.timers.tick(60000)
  await pending
  assert.match(app.messages.at(-1).html, /Browse the help topics/)
  assert.equal(app.streaming, false)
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

test('reader rejection after partial content preserves output and cleans up', async () => {
  let reads = 0
  let released = false
  const { app } = makeApp(async () => ({
    ok: true,
    body: {
      getReader: () => ({
        read: async () => {
          if (reads++ === 0) {
            return {
              value: sse('content_delta', { content: 'Partial answer' }),
              done: false,
            }
          }
          throw new Error('network read failed')
        },
        cancel: async () => {
          throw new Error('cancel cleanup failed')
        },
        releaseLock: () => {
          released = true
        },
      }),
    },
  }))

  await app.sendMessage('Help', null)

  assert.equal(app.messages[1].content, 'Partial answer')
  assert.equal(app.messages[2].content, 'This response may be incomplete.')
  assert.match(app.messages[3].html, /Browse the help topics/)
  assert.equal(
    app.messages.filter((item) => item.html.includes('Browse the help topics'))
      .length,
    1
  )
  assert.equal(app.streaming, false)
  assert.equal(app.activeStream, null)
  assert.equal(app.thinkingVisible, false)
  app.input = 'Follow up'
  app.refreshSendState()
  assert.equal(app.sendDisabled, false)
  assert.equal(released, true)
})

test('normal SSE completion keeps streamed output unchanged', async () => {
  let reads = 0
  let canceled = false
  let released = false
  const { app } = makeApp(async () => {
    const chunks = [
      sse('content_delta', { content: 'Healthy answer' }),
      sse('done'),
    ]
    return {
      ok: true,
      body: {
        getReader: () => ({
          read: async () => {
            reads++
            return chunks.length
              ? { value: chunks.shift(), done: false }
              : { value: undefined, done: true }
          },
          cancel: async () => {
            canceled = true
          },
          releaseLock: () => {
            released = true
          },
        }),
      },
    }
  })

  await app.sendMessage('Help', null)

  assert.equal(app.messages.at(-1).content, 'Healthy answer')
  assert.equal(
    app.messages.some((item) => item.html.includes('Browse the help topics')),
    false
  )
  assert.equal(reads, 2)
  assert.equal(canceled, true)
  assert.equal(released, true)
  assert.equal(app.streaming, false)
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
    const { app, context } = makeApp(async () => {
      if (scenario === 'request failure') throw new Error('offline')
      const chunks = [sse('content_delta', { content: 'Answer' }), sse('done')]
      if (scenario === 'judged completion') chunks.unshift(sse('judging'))
      return {
        ok: true,
        body: {
          getReader: () => ({
            read: async () => ({ value: chunks.shift(), done: false }),
            cancel: async () => {},
            releaseLock() {},
          }),
        },
      }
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

    await app.sendMessage('Help', null)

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
