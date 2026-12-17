// Tests for the back/forward cache reload in static/js/components.js.
//
// Run with: node --test litigant_portal/app/tests/js/components_back_forward.test.cjs
//
// A page the browser restores from its back/forward cache can still show
// the last person's answers, so it hides itself and loads again. A page
// the browser is about to keep hides first.

const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const vm = require('node:vm')

const source = fs.readFileSync(
  path.join(__dirname, '../../static/js/components.js'),
  'utf8'
)

function loadPage() {
  const page = { reloads: 0, handlers: {} }
  const context = {
    window: {
      addEventListener(name, handler) {
        page.handlers[name] = handler
      },
      location: {
        reload() {
          page.reloads += 1
        },
      },
    },
    document: {
      documentElement: { hidden: false },
      addEventListener() {},
    },
  }
  vm.createContext(context)
  vm.runInContext(source, context)
  page.root = context.document.documentElement
  return page
}

test('a page restored from the back/forward cache hides and reloads once', () => {
  const page = loadPage()

  page.handlers.pageshow({ persisted: true })

  assert.equal(page.root.hidden, true)
  assert.equal(page.reloads, 1)
})

test('a normal page load does nothing', () => {
  const page = loadPage()

  page.handlers.pageshow({ persisted: false })

  assert.equal(page.root.hidden, false)
  assert.equal(page.reloads, 0)
})

test('a page the browser keeps on leaving hides without reloading', () => {
  const page = loadPage()

  page.handlers.pagehide({ persisted: true })

  assert.equal(page.root.hidden, true)
  assert.equal(page.reloads, 0)
})

test('a page the browser drops on leaving does nothing', () => {
  const page = loadPage()

  page.handlers.pagehide({ persisted: false })

  assert.equal(page.root.hidden, false)
  assert.equal(page.reloads, 0)
})
