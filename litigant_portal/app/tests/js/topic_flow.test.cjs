const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const { test } = require('node:test')
const vm = require('node:vm')

const source = readFileSync(
  join(__dirname, '../../static/js/topic_flow.js'),
  'utf8'
)

function setup(href) {
  const events = {}
  const replacements = []
  const context = {
    URL,
    gettext: (text) => text,
    document: {
      querySelector: () => ({
        dataset: { flowComponents: 'your_information_privacy interview-1' },
      }),
    },
    window: {
      location: { href, replace: (url) => replacements.push(url) },
      addEventListener: (name, callback) => {
        events[name] = callback
      },
    },
  }
  vm.createContext(context)
  vm.runInContext(source, context)
  return { context, events, replacements }
}

test('legacy section links use replacing navigation and preserve other parameters', () => {
  const { events, replacements } = setup(
    'https://portal.test/t/flow/?from=chat#your_information_privacy'
  )
  events.DOMContentLoaded()
  assert.equal(
    replacements[0],
    'https://portal.test/t/flow/?from=chat&component=your_information_privacy#your_information_privacy'
  )
})

test('only known section fragments redirect on entry or a hash change', () => {
  for (const suffix of [
    '',
    '#',
    '?component=packet#overview',
    '#%zz',
    '#main-content',
    '#other-page-anchor',
    '#https%3A%2F%2Fevil.test',
  ]) {
    const { events, replacements } = setup(
      `https://portal.test/t/flow/${suffix}`
    )
    events.DOMContentLoaded()
    events.hashchange()
    assert.equal(replacements.length, 0)
  }
})

test('hash changes translate encoded known sections', () => {
  const { events, replacements } = setup(
    'https://portal.test/t/flow/#interview%2D1'
  )
  events.hashchange()
  const target = new URL(replacements[0])
  assert.equal(target.origin, 'https://portal.test')
  assert.equal(target.pathname, '/t/flow/')
  assert.equal(target.searchParams.get('component'), 'interview-1')
})

// These small form fixtures exercise draft selection and freshness metadata.
// Actual fetches, DOM replacement, and Alpine behavior are browser smoke checks.
test('saved answers focus on Show and allow native Hide', () => {
  const { events } = setup('https://portal.test/t/flow/')
  let focused = false
  let prevented = false
  const details = {
    open: false,
    querySelector: () => ({
      focus: () => {
        focused = true
      },
    }),
  }
  const summary = { parentElement: details }
  const event = {
    target: { closest: () => summary },
    preventDefault: () => {
      prevented = true
    },
  }
  events.click(event)
  assert.ok(details.open && focused && prevented)
  prevented = false
  events.click(event)
  assert.equal(prevented, false)
})

function draftForm(component, fields = [], returned = '') {
  const elements = [
    ...fields.map((field) => ({
      tagName: 'INPUT',
      type: 'text',
      dataset: {},
      closest: () => null,
      ...field,
    })),
    ...Object.entries({
      component,
      signature: 'old-signature',
      as_of: 'old-timestamp',
      ...Object.fromEntries(
        fields.map((field) => ['as_of__' + field.name, 'old-timestamp'])
      ),
    }).map(([name, value]) => ({
      tagName: 'INPUT',
      type: 'hidden',
      name,
      value,
      dataset: {},
    })),
  ]
  elements.namedItem = (name) =>
    elements.find((element) => element.name === name)
  const form = {
    elements,
    dataset: { flowAction: 'save', flowDrafts: returned },
  }
  for (const element of elements) element.form = form
  return form
}

function draftPage(forms, components) {
  return {
    querySelectorAll: (selector) =>
      selector === '[data-flow-component]'
        ? Object.entries(components).map(([component, variables]) => ({
            dataset: { flowComponent: component, flowVariables: variables },
          }))
        : forms,
    createElement: () => ({}),
  }
}

test('drafts distinguish edited blanks from untouched saved values', () => {
  const { context, events } = setup('https://portal.test/t/flow/')
  const form = draftForm('names', [
    { name: 'public', value: '' },
    { name: 'private', value: 'Private draft' },
    { name: 'untouched', value: 'Saved answer' },
  ])
  for (const name of ['public', 'private']) {
    events.input({ target: form.elements.namedItem(name) })
  }
  const draft = context.topicFlowDraft(form)
  assert.equal(draft.fields.public, '')
  assert.equal(draft.fields.private, 'Private draft')
  assert.equal(Object.hasOwn(draft.fields, 'untouched'), false)
  assert.equal(Object.hasOwn(draft.fields, 'signature'), false)
})

test('drafts returned after validation are retained without another input event', () => {
  const { context } = setup('https://portal.test/t/flow/')
  const draft = context.topicFlowDraft(
    draftForm(
      'names',
      [
        { name: 'private', value: '' },
        { name: 'saved', value: 'Current answer' },
      ],
      'private'
    )
  )
  assert.equal(draft.fields.private, '')
  assert.equal(Object.hasOwn(draft.fields, 'saved'), false)
})

test('refresh restores other drafts and their original freshness metadata, not the submitted form', () => {
  const { context, events } = setup('https://portal.test/t/flow/')
  const other = draftForm('other', [{ name: 'name', value: 'Unsaved' }])
  const submitted = draftForm('submitted', [
    { name: 'value', value: 'Discard this' },
  ])
  events.input({ target: other.elements[0] })
  events.input({ target: submitted.elements[0] })
  context.document = draftPage([other, submitted])
  context.rememberTopicFlowDrafts('submitted')
  const nextOther = draftForm('other', [
    { name: 'name', value: 'New server answer' },
  ])
  const nextSubmitted = draftForm('submitted', [
    { name: 'value', value: 'Server result' },
  ])
  nextOther.elements.namedItem('signature').value = 'new-signature'
  nextOther.elements.namedItem('as_of').value = 'new-timestamp'
  nextOther.elements.namedItem('as_of__name').value = 'new-timestamp'
  context.restoreTopicFlowDrafts(
    draftPage([nextOther, nextSubmitted], { other: 'name', submitted: 'value' })
  )
  assert.equal(nextOther.elements[0].value, 'Unsaved')
  assert.equal(nextOther.elements[0].dataset.flowDirty, 'true')
  assert.equal(nextOther.elements.namedItem('signature').value, 'old-signature')
  assert.equal(
    nextOther.elements.namedItem('as_of__name').value,
    'old-timestamp'
  )
  assert.equal(nextOther.elements.namedItem('as_of').value, 'new-timestamp')
  assert.equal(nextSubmitted.elements[0].value, 'Server result')
})

test('confirming one field preserves sibling drafts without restoring the confirmed field', () => {
  const { context, events } = setup('https://portal.test/t/flow/')
  const form = draftForm('names', [
    { name: 'first', value: 'Submitted' },
    { name: 'last', value: 'Unsaved' },
  ])
  for (const field of context.topicFlowFields(form))
    events.input({ target: field })
  context.document = draftPage([form])
  context.rememberTopicFlowDrafts('names', 'first')
  const next = draftForm('names', [
    { name: 'first', value: 'Saved' },
    { name: 'last', value: '' },
  ])
  next.elements.namedItem('as_of__first').value = 'new-timestamp'
  next.elements.namedItem('as_of__last').value = 'new-timestamp'
  next.elements.namedItem('signature').value = 'new-signature'
  const disclosure = { open: false }
  next.elements.namedItem('last').closest = () => disclosure
  context.restoreTopicFlowDrafts(draftPage([next], { names: 'first last' }))
  assert.equal(next.elements.namedItem('first').value, 'Saved')
  assert.equal(next.elements.namedItem('as_of__first').value, 'new-timestamp')
  assert.equal(next.elements.namedItem('last').value, 'Unsaved')
  assert.equal(next.elements.namedItem('as_of__last').value, 'old-timestamp')
  assert.equal(disclosure.open, true)
  assert.equal(next.elements.namedItem('signature').value, 'new-signature')
})

test('offscreen applicable drafts survive, while hidden fields and components are removed', () => {
  const { context, events } = setup('https://portal.test/t/flow/')
  const visible = draftForm('visible', [
    { name: 'kept', value: 'Draft' },
    { name: 'hidden', value: 'Drop' },
  ])
  const hidden = draftForm('hidden', [{ name: 'gone', value: 'Drop' }])
  for (const form of [visible, hidden]) {
    for (const field of context.topicFlowFields(form))
      events.change({ target: field })
  }
  context.document = draftPage([visible, hidden])
  context.rememberTopicFlowDrafts(null)
  context.restoreTopicFlowDrafts(draftPage([], { visible: 'kept' }))
  const returned = draftForm('visible', [
    { name: 'kept', value: '' },
    { name: 'hidden', value: '' },
  ])
  const returnedHidden = draftForm('hidden', [{ name: 'gone', value: '' }])
  context.restoreTopicFlowDrafts(
    draftPage([returned, returnedHidden], {
      visible: 'kept hidden',
      hidden: 'gone',
    })
  )
  assert.equal(returned.elements[0].value, 'Draft')
  assert.equal(returned.elements[1].value, '')
  assert.equal(returnedHidden.elements[0].value, '')
})

test('a removed choice is shown safely as unavailable instead of silently erasing the draft', () => {
  const { context, events } = setup('https://portal.test/t/flow/')
  const form = draftForm('choice', [{ name: 'choice', value: '<old>' }])
  events.change({ target: form.elements[0] })
  context.document = draftPage([form])
  context.rememberTopicFlowDrafts(null)
  const options = [{ value: 'new' }]
  const next = draftForm('choice', [
    {
      name: 'choice',
      value: '',
      tagName: 'SELECT',
      options,
      append: (option) => options.push(option),
    },
  ])
  context.restoreTopicFlowDrafts(draftPage([next], { choice: 'choice' }))
  assert.equal(next.elements[0].value, '<old>')
  assert.equal(options[1].textContent, 'No longer available: <old>')
  assert.notEqual(options[1].disabled, true)
})

// Only the submission boundary is faked here: a named "action" control
// masks form.action in browsers, and failed requests must unlock the page.
test('submission uses the action attribute, blocks overlap, and retains the page on failure', async () => {
  const { context, events } = setup('https://portal.test/t/flow/')
  const error = { hidden: true, setAttribute() {}, focus() {} }
  const form = draftForm('intro', [
    { name: 'private_name', reportValidity: () => true, isConnected: true },
    { name: 'sibling', value: 'Unsaved' },
  ])
  form.dataset.flowAction = 'continue'
  form.action = { name: 'action', value: 'continue' }
  form.getAttribute = () => null
  const button = { form, disabled: false, isConnected: true }
  const field = { disabled: false, isConnected: true }
  const root = {
    dataset: { viewMode: 'flow' },
    querySelectorAll: () => [button],
    setAttribute() {},
    removeAttribute() {},
  }
  form.closest = (selector) =>
    selector === '[data-topic-flow]'
      ? root
      : { querySelectorAll: () => [field] }
  context.document = { querySelector: () => error }
  context.FormData = class {
    constructor(form) {
      this.form = form
      this.submitted = []
      this.deleted = []
    }
    append(name, value) {
      this.submitted.push([name, value])
    }
    delete(name) {
      this.deleted.push(name)
    }
  }
  const requests = []
  let rejectRequest
  context.fetch = (url, options) => {
    requests.push({ url, options })
    return new Promise((_, reject) => {
      rejectRequest = reject
    })
  }
  const event = { target: form, submitter: form.action, preventDefault() {} }
  const pending = events.submit(event)
  assert.equal(button.disabled, true)
  assert.equal(field.disabled, true)
  const duplicate = events.submit(event)
  assert.equal(requests.length, 1)
  await duplicate
  assert.equal(requests[0].url, 'https://portal.test/t/flow/')
  assert.equal(requests[0].options.method, 'POST')
  assert.equal(requests[0].options.body.form, form)
  assert.deepEqual(requests[0].options.body.submitted, [
    ['_via_fetch', '1'],
    ['action', 'continue'],
  ])
  rejectRequest(new Error('Connection lost'))
  await pending
  assert.equal(error.hidden, false)
  assert.match(error.textContent, /Your entries are still here/)
  assert.equal(button.disabled, false)
  assert.equal(field.disabled, false)
  assert.equal(requests.length, 1)

  form.dataset.flowAction = 'save'
  form.getAttribute = () => '/t/flow/'
  event.submitter = { name: 'confirm_field', value: 'private_name' }
  const retry = events.submit(event)
  assert.equal(requests[1].url, '/t/flow/')
  assert.deepEqual(requests[1].options.body.submitted, [
    ['_via_fetch', '1'],
    ['confirm_field', 'private_name'],
  ])
  assert.deepEqual(requests[1].options.body.deleted, [
    'sibling',
    'as_of__sibling',
  ])
  assert.equal(form.elements.namedItem('private_name').disabled, true)
  rejectRequest(new Error('Connection lost'))
  await retry
  assert.equal(form.elements.namedItem('private_name').disabled, false)
  assert.equal(button.disabled, false)
})

test('explicit sections and unrelated forms use native submission', async () => {
  const { events } = setup('https://portal.test/t/flow/?component=intro')
  for (const [viewMode, flowAction] of [
    ['section', 'continue'],
    ['flow', undefined],
  ]) {
    await events.submit({
      target: {
        dataset: { flowAction },
        closest: () => ({ dataset: { viewMode } }),
      },
      preventDefault: () => assert.fail('Native submission was intercepted'),
    })
  }
})

test('individual confirmation validates its own native control before submitting', async () => {
  const { events } = setup('https://portal.test/t/flow/?component=dates')
  let validations = 0
  await events.submit({
    target: {
      dataset: { flowAction: 'save' },
      closest: () => ({ dataset: { viewMode: 'section' } }),
      elements: {
        namedItem: () => ({
          reportValidity() {
            validations += 1
            return false
          },
        }),
      },
    },
    submitter: { name: 'confirm_field', value: 'date' },
    preventDefault() {},
  })
  assert.equal(validations, 1)
})

// Exercise redirect validation through the submit handler. The small response
// fixture represents a section that disappeared while its form was open.
test('section confirmation accepts same-guide recovery redirects only', async () => {
  for (const [url, redirected, accepted] of [
    ['https://portal.test/t/flow/', true, true],
    ['https://portal.test/t/flow/', false, false],
    ['https://portal.test/accounts/login/', true, false],
    ['https://other.test/t/flow/', true, false],
  ]) {
    const { context, events } = setup(
      'https://portal.test/t/flow/?component=old'
    )
    context.window.location.origin = 'https://portal.test'
    const field = {
      name: 'private',
      reportValidity: () => true,
      isConnected: true,
    }
    const form = draftForm('old', [field])
    form.dataset.flowAction = 'save'
    form.getAttribute = () => null
    const root = {
      dataset: { viewMode: 'section', topicFlow: '/t/flow/' },
      querySelectorAll: () => [],
      setAttribute() {},
      removeAttribute() {},
    }
    form.closest = () => root
    let focused = false
    const heading = {
      tagName: 'H2',
      closest: () => null,
      focus: () => {
        focused = true
      },
    }
    const nextRoot = {
      dataset: { viewMode: 'flow', topicFlow: '/t/flow/' },
      querySelector: (selector) => (selector === 'h2' ? heading : null),
    }
    const error = { hidden: true, setAttribute() {}, focus() {} }
    const replaced = []
    context.document = {
      activeElement: null,
      getElementById: () => null,
      querySelectorAll: () => [],
      querySelector: (selector) =>
        selector === '[data-flow-error]'
          ? error
          : {
              replaceWith() {
                replaced.push(selector)
              },
            },
    }
    context.FormData = class {
      append() {}
      delete() {}
    }
    context.DOMParser = class {
      parseFromString() {
        return {
          querySelector: (selector) =>
            selector === '[data-topic-flow]' ? nextRoot : {},
          querySelectorAll: () => [],
        }
      }
    }
    context.fetch = async () => ({
      ok: true,
      url,
      redirected,
      text: async () => '',
    })
    await events.submit({
      target: form,
      submitter: { name: 'confirm_field', value: 'private' },
      preventDefault() {},
    })
    assert.equal(error.hidden, accepted)
    assert.equal(replaced.length, accepted ? 3 : 0)
    assert.equal(focused, accepted)
  }
})

test('a save answered by the Before you start step opens the step', async () => {
  const step = 'https://portal.test/before-you-start/?next=%2Ft%2Fflow%2F'
  for (const [url, isStep, opened] of [
    [step, true, true],
    [step, false, false],
    ['https://other.test/before-you-start/', true, false],
  ]) {
    const { context, events } = setup('https://portal.test/t/flow/')
    context.window.location.origin = 'https://portal.test'
    const assigned = []
    context.window.location.assign = (target) => assigned.push(target)
    const form = draftForm('old', [{ name: 'full_name', isConnected: true }])
    form.dataset.flowAction = 'save'
    form.getAttribute = () => null
    const root = {
      dataset: { viewMode: 'flow', topicFlow: '/t/flow/' },
      querySelectorAll: () => [],
      setAttribute() {},
      removeAttribute() {},
    }
    form.closest = (selector) =>
      selector === '[data-topic-flow]' ? root : { querySelectorAll: () => [] }
    const error = { hidden: true, setAttribute() {}, focus() {} }
    context.document = { querySelector: () => error }
    context.FormData = class {
      append() {}
      delete() {}
    }
    context.DOMParser = class {
      parseFromString() {
        return {
          querySelector: (selector) =>
            selector === '[data-terms-step]' && isStep ? {} : null,
        }
      }
    }
    context.fetch = async () => ({
      ok: true,
      url,
      redirected: true,
      text: async () => '',
    })
    await events.submit({
      target: form,
      submitter: { name: 'action', value: 'save' },
      preventDefault() {},
    })
    assert.deepEqual(assigned, opened ? [url] : [])
    assert.equal(error.hidden, opened)
  }
})

test('a save refused for the terms reloads the page, and no other 403 does', async () => {
  for (const [status, code, reloaded] of [
    [403, 'terms_required', true],
    [403, 'other', false],
    [200, 'terms_required', false],
  ]) {
    const { context, events } = setup('https://portal.test/t/flow/')
    context.window.location.origin = 'https://portal.test'
    let reloads = 0
    context.window.location.reload = () => {
      reloads += 1
    }
    const form = draftForm('old', [{ name: 'full_name', isConnected: true }])
    form.dataset.flowAction = 'save'
    form.getAttribute = () => null
    const root = {
      dataset: { viewMode: 'flow', topicFlow: '/t/flow/' },
      querySelectorAll: () => [],
      setAttribute() {},
      removeAttribute() {},
    }
    form.closest = (selector) =>
      selector === '[data-topic-flow]' ? root : { querySelectorAll: () => [] }
    const error = { hidden: true, setAttribute() {}, focus() {} }
    context.document = { querySelector: () => error }
    context.FormData = class {
      append() {}
      delete() {}
    }
    context.DOMParser = class {
      parseFromString() {
        return { querySelector: () => null }
      }
    }
    const response = {
      ok: status === 200,
      status,
      url: 'https://portal.test/t/flow/',
      redirected: false,
      json: async () => ({ code }),
      text: async () => '',
    }
    response.clone = () => response
    context.fetch = async () => response
    await events.submit({
      target: form,
      submitter: { name: 'action', value: 'save' },
      preventDefault() {},
    })
    assert.equal(reloads, reloaded ? 1 : 0)
    assert.equal(error.hidden, reloaded)
  }
})
