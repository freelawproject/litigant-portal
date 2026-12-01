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

test('explicit sections, plain entry and malformed fragments do not redirect', () => {
  for (const suffix of ['', '#', '?component=packet#overview', '#%zz']) {
    const { events, replacements } = setup(
      `https://portal.test/t/flow/${suffix}`
    )
    events.DOMContentLoaded()
    assert.equal(replacements.length, 0)
  }
})

test('hash changes use the same translation without allowing an external target', () => {
  const { events, replacements } = setup(
    'https://portal.test/t/flow/#https%3A%2F%2Fevil.test'
  )
  events.hashchange()
  const target = new URL(replacements[0])
  assert.equal(target.origin, 'https://portal.test')
  assert.equal(target.pathname, '/t/flow/')
  assert.equal(target.searchParams.get('component'), 'https://evil.test')
})
