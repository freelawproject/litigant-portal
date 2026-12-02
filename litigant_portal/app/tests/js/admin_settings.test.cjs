// Exercise settings load/save through the real Alpine handlers, including
// the form payload and the server response, without a browser or network.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const vm = require('node:vm')

const source = fs.readFileSync(
  path.join(__dirname, '../../static/js/admin.js'),
  'utf8'
)

function mountAdmin(fetch) {
  let initialize
  let factory
  const context = {
    FormData,
    fetch,
    console: { error() {} },
    document: {
      addEventListener(name, callback) {
        if (name === 'alpine:init') initialize = callback
      },
      querySelector() {
        return { value: 'csrf-token' }
      },
    },
    Alpine: {
      data(name, callback) {
        if (name === 'adminApp') factory = callback
      },
    },
  }
  vm.runInNewContext(source, context)
  initialize()
  return factory()
}

const savedSite = {
  court_name: 'Test Court',
  jurisdiction_level: '',
  state: '',
  official_url: '',
  official_resources_url: '',
  fast_model: '',
  assistant_model: '',
  judge_model: '',
  chat_projection_limit: 3,
  guided_projection_limit: 2,
}

test('separate projection limits load, save, and survive reopening settings', async () => {
  let persisted = { ...savedSite }
  let payload
  const fetch = async (url, options) => {
    if (options.method === 'POST') {
      assert.equal(url, '/api/admin/site/update/')
      payload = Object.fromEntries(options.body)
      persisted = {
        ...persisted,
        chat_projection_limit: Number(payload.chat_projection_limit),
        guided_projection_limit: Number(payload.guided_projection_limit),
      }
    } else {
      assert.equal(url, '/api/admin/site/')
    }
    return { ok: true, json: async () => ({ ...persisted }) }
  }
  const admin = mountAdmin(fetch)
  await admin.loadSite()
  assert.equal(admin.siteChatProjectionLimit, 3)
  assert.equal(admin.siteGuidedProjectionLimit, 2)
  for (const [field, value] of [
    ['siteChatProjectionLimit', '5'],
    ['siteGuidedProjectionLimit', '4'],
  ]) {
    admin.updateSiteField({ currentTarget: { dataset: { field }, value } })
  }
  await admin.saveSite()
  assert.equal(payload.chat_projection_limit, '5')
  assert.equal(payload.guided_projection_limit, '4')
  assert.equal(admin.siteSaved, true)
  const reopened = mountAdmin(fetch)
  await reopened.loadSite()
  assert.equal(reopened.siteChatProjectionLimit, 5)
  assert.equal(reopened.siteGuidedProjectionLimit, 4)
})

test('invalid limits show the server error and retain the attempted input', async () => {
  const admin = mountAdmin(async (url, options) => ({
    ok: options.method !== 'POST',
    json: async () =>
      options.method === 'POST'
        ? { error: 'Enter a positive whole number.' }
        : savedSite,
  }))
  await admin.loadSite()
  admin.updateSiteField({
    currentTarget: {
      dataset: { field: 'siteGuidedProjectionLimit' },
      value: '0',
    },
  })
  await admin.saveSite()
  assert.equal(admin.siteSaved, false)
  assert.equal(admin.siteError, 'Enter a positive whole number.')
  assert.equal(admin.siteGuidedProjectionLimit, '0')
  assert.equal(admin.siteChatProjectionLimit, 3)
})
