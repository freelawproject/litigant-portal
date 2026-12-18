// Regression tests for adminApp.deleteUser busy-state (#1307).
//
// Run with: node --test litigant_portal/app/tests/js/admin_delete_user.test.cjs
//
// A second click on Delete account must not fire another POST while the
// first request is still in flight. The confirm button stays disabled and
// shows Deleting… until the delete POST settles — not while the list
// refresh is still pending.

const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const vm = require('node:vm')

const source = fs.readFileSync(
  path.join(__dirname, '../../static/js/admin.js'),
  'utf8'
)

function response(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  }
}

function makeApp(fetchImpl) {
  const components = {}
  const calls = []
  const closed = []
  const gettextCalls = []
  const context = {
    FormData,
    URLSearchParams,
    console: { ...console, error() {} },
    // Django JavaScriptCatalog exposes gettext globally in the browser.
    gettext(message) {
      gettextCalls.push(message)
      return message
    },
    fetch: (url, options) => {
      calls.push({ url: String(url), options })
      return fetchImpl(url, options)
    },
    document: {
      querySelector() {
        return { value: 'csrf-token' }
      },
      addEventListener(_name, callback) {
        callback()
      },
    },
    Alpine: {
      data(name, factory) {
        components[name] = factory
      },
    },
  }
  vm.runInNewContext(source, context)
  const app = components.adminApp()
  app.$el = { dataset: { tabs: 'users' } }
  app.$refs = {
    userDeleteDialog: {
      close() {
        closed.push('userDeleteDialog')
      },
      querySelector() {
        return null
      },
      showModal() {},
    },
    userCreateDialog: {
      close() {},
      querySelector() {
        return null
      },
      showModal() {},
    },
    userPasswordDialog: {
      close() {},
      querySelector() {
        return null
      },
      showModal() {},
    },
    userPasswordLinkDialog: {
      close() {},
      querySelector() {
        return null
      },
      showModal() {},
    },
    userTwoFactorResetDialog: {
      close() {},
      querySelector() {
        return null
      },
      showModal() {},
    },
  }
  return { app, calls, closed, gettextCalls }
}

function deleteCalls(calls) {
  return calls.filter(
    (c) => c.url.includes('/delete/') && c.options?.method === 'POST'
  )
}

function usersListCalls(calls) {
  return calls.filter((c) => c.url.startsWith('/api/admin/users/?'))
}

test('deleteUser blocks a second click and shows Deleting… while pending', async () => {
  let finishDelete
  const { app, calls, closed, gettextCalls } = makeApp((url) => {
    const path = String(url)
    if (path.includes('/delete/')) {
      return new Promise((resolve) => {
        finishDelete = () => resolve(response(200, { ok: true }))
      })
    }
    if (path.startsWith('/api/admin/users/?')) {
      return Promise.resolve(
        response(200, {
          users: [],
          page: 1,
          num_pages: 1,
          total: 0,
        })
      )
    }
    return Promise.resolve(response(500, { error: 'unexpected ' + path }))
  })

  app.userDialogId = 7
  app.userDialogEmail = 'user@example.com'
  assert.equal(app.userDeleting, false)
  assert.equal(app.userDeleteButtonLabel, 'Delete account')
  assert.ok(gettextCalls.includes('Delete account'))

  const first = app.deleteUser()
  await Promise.resolve()

  assert.equal(app.userDeleting, true)
  assert.equal(app.userDeleteButtonLabel, 'Deleting…')
  assert.ok(gettextCalls.includes('Deleting…'))
  assert.equal(deleteCalls(calls).length, 1)

  const second = app.deleteUser()
  await Promise.resolve()
  assert.equal(deleteCalls(calls).length, 1)

  finishDelete()
  await first
  await second

  assert.equal(deleteCalls(calls).length, 1)
  assert.equal(app.userDeleting, false)
  assert.equal(app.userDeleteButtonLabel, 'Delete account')
  assert.deepEqual(closed, ['userDeleteDialog'])
  assert.ok(
    usersListCalls(calls).length >= 1,
    'successful delete reloads the user list'
  )
})

test('deleteUser keeps the dialog open on failure and resets busy state', async () => {
  const { app, calls, closed } = makeApp((url) => {
    if (String(url).includes('/delete/')) {
      return Promise.resolve(response(404, { error: 'User not found' }))
    }
    return Promise.resolve(response(500, { error: 'unexpected' }))
  })

  app.userDialogId = 7
  await app.deleteUser()

  assert.equal(deleteCalls(calls).length, 1)
  assert.equal(app.userDialogError, 'User not found')
  assert.equal(app.userDeleting, false)
  assert.equal(app.userDeleteButtonLabel, 'Delete account')
  assert.deepEqual(closed, [])
  assert.equal(usersListCalls(calls).length, 0)
})

test('deleteUser can be retried after a failed request', async () => {
  let deleteAttempts = 0
  const { app, calls, closed } = makeApp((url) => {
    const path = String(url)
    if (path.includes('/delete/')) {
      deleteAttempts += 1
      if (deleteAttempts === 1) {
        return Promise.resolve(response(404, { error: 'User not found' }))
      }
      return Promise.resolve(response(200, { ok: true }))
    }
    if (path.startsWith('/api/admin/users/?')) {
      return Promise.resolve(
        response(200, {
          users: [],
          page: 1,
          num_pages: 1,
          total: 0,
        })
      )
    }
    return Promise.resolve(response(500, { error: 'unexpected' }))
  })

  app.userDialogId = 7
  await app.deleteUser()
  assert.equal(app.userDialogError, 'User not found')
  assert.equal(app.userDeleting, false)
  assert.deepEqual(closed, [])

  app.userDialogError = ''
  await app.deleteUser()

  assert.equal(deleteCalls(calls).length, 2)
  assert.equal(app.userDialogError, '')
  assert.equal(app.userDeleting, false)
  assert.equal(app.userDeleteButtonLabel, 'Delete account')
  assert.deepEqual(closed, ['userDeleteDialog'])
})

test('deleteUser clears busy state before a pending list refresh', async () => {
  let finishUsers
  const { app, calls, closed } = makeApp((url) => {
    const path = String(url)
    if (path.includes('/delete/')) {
      return Promise.resolve(response(200, { ok: true }))
    }
    if (path.startsWith('/api/admin/users/?')) {
      return new Promise((resolve) => {
        finishUsers = () =>
          resolve(
            response(200, {
              users: [],
              page: 1,
              num_pages: 1,
              total: 0,
            })
          )
      })
    }
    return Promise.resolve(response(500, { error: 'unexpected ' + path }))
  })

  app.userDialogId = 7
  const pending = app.deleteUser()

  // Drain microtasks until the delete POST has settled and loadUsers
  // has started its deferred fetch — still before that fetch resolves.
  for (let i = 0; i < 50 && usersListCalls(calls).length === 0; i++) {
    await Promise.resolve()
  }

  assert.equal(deleteCalls(calls).length, 1)
  assert.equal(usersListCalls(calls).length, 1)
  assert.deepEqual(closed, ['userDeleteDialog'])
  assert.equal(
    app.userDeleting,
    false,
    'busy flag must clear before the list refresh finishes'
  )
  assert.equal(app.userDeleteButtonLabel, 'Delete account')

  // Opening another delete confirm must not inherit a stale busy label.
  app.users = [
    {
      id: 8,
      email: 'other@example.com',
      is_active: true,
      can_manage: true,
      can_set_role: false,
    },
  ]
  app.openUserDelete({
    currentTarget: { dataset: { userId: '8' } },
  })
  assert.equal(app.userDialogId, 8)
  assert.equal(app.userDeleting, false)
  assert.equal(app.userDeleteButtonLabel, 'Delete account')

  finishUsers()
  await pending
  assert.equal(app.userDeleting, false)
  assert.equal(app.userDeleteButtonLabel, 'Delete account')
})

test('deleteUser resets busy state when the delete request throws', async () => {
  const { app, calls, closed } = makeApp((url) => {
    if (String(url).includes('/delete/')) {
      return Promise.reject(new Error('network down'))
    }
    return Promise.resolve(response(500, { error: 'unexpected' }))
  })

  app.userDialogId = 7
  await app.deleteUser()

  assert.equal(deleteCalls(calls).length, 1)
  // postUserForm catches network errors and returns ok: false.
  assert.equal(app.userDialogError, 'Something went wrong. Try again.')
  assert.equal(app.userDeleting, false)
  assert.equal(app.userDeleteButtonLabel, 'Delete account')
  assert.deepEqual(closed, [])
  assert.equal(usersListCalls(calls).length, 0)
})
