// Older shared links contain only a fragment, which the server cannot read.
// Keep navigation on the same page and let the server check applicability.
function topicFlowSectionUrl(href) {
  const url = new URL(href)
  if (url.searchParams.has('component') || !url.hash) return null
  let component
  try {
    component = decodeURIComponent(url.hash.slice(1))
  } catch {
    return null
  }
  if (!component) return null
  url.searchParams.set('component', component)
  return url.href
}

function openTopicFlowSection() {
  const url = topicFlowSectionUrl(window.location.href)
  if (url) window.location.replace(url)
}

window.addEventListener('DOMContentLoaded', openTopicFlowSection)
window.addEventListener('hashchange', openTopicFlowSection)

const topicFlowDrafts = new Map()
let topicFlowPending = false

function topicFlowFields(form) {
  return Array.from(form.elements).filter(
    (field) =>
      /^(INPUT|SELECT|TEXTAREA)$/.test(field.tagName) && field.type !== 'hidden'
  )
}

function topicFlowDraft(form) {
  const returned = new Set((form.dataset.flowDrafts || '').split(' '))
  return {
    fields: Object.fromEntries(
      topicFlowFields(form)
        .filter(
          (field) =>
            field.dataset.flowDirty === 'true' ||
            returned.has(field.name.replace(/__clear$/, ''))
        )
        .map((field) => [
          field.name,
          field.type === 'checkbox' ? field.checked : field.value,
        ])
    ),
    signature: form.elements.namedItem('signature').value,
    as_of: form.elements.namedItem('as_of').value,
  }
}

function rememberTopicFlowDrafts(excluded) {
  for (const form of document.querySelectorAll(
    'form[data-flow-action="save"]'
  )) {
    const component = form.elements.namedItem('component').value
    if (component === excluded) continue
    const draft = topicFlowDraft(form)
    if (Object.keys(draft.fields).length) topicFlowDrafts.set(component, draft)
    else topicFlowDrafts.delete(component)
  }
}

function restoreTopicFlowDrafts(next) {
  const applicable = new Map(
    Array.from(next.querySelectorAll('[data-flow-component]'), (link) => [
      link.dataset.flowComponent,
      new Set(link.dataset.flowVariables.split(' ')),
    ])
  )
  for (const [component, draft] of topicFlowDrafts) {
    for (const name of Object.keys(draft.fields)) {
      if (!applicable.get(component)?.has(name.replace(/__clear$/, '')))
        delete draft.fields[name]
    }
    if (!Object.keys(draft.fields).length) topicFlowDrafts.delete(component)
  }
  for (const form of next.querySelectorAll('form[data-flow-action="save"]')) {
    const draft = topicFlowDrafts.get(
      form.elements.namedItem('component').value
    )
    if (!draft) continue
    for (const field of topicFlowFields(form)) {
      if (!Object.hasOwn(draft.fields, field.name)) continue
      const value = draft.fields[field.name]
      if (
        field.tagName === 'SELECT' &&
        !Array.from(field.options).some((option) => option.value === value)
      ) {
        const option = next.createElement('option')
        option.value = value
        option.textContent = gettext('No longer available:') + ' ' + value
        option.disabled = true
        field.append(option)
      }
      if (field.type === 'checkbox') field.checked = value
      else field.value = value
      field.dataset.flowDirty = 'true'
    }
    // A refreshed page must not make an older draft eligible to overwrite
    // newer answers or accept questions whose wording has changed.
    for (const name of ['signature', 'as_of'])
      form.elements.namedItem(name).value = draft[name]
  }
}

function markTopicFlowDraft(event) {
  const field = event.target
  if (field.form?.dataset.flowAction === 'save' && field.type !== 'hidden')
    field.dataset.flowDirty = 'true'
}

async function submitTopicFlowSection(event) {
  const form = event.target
  const root = form.closest('[data-topic-flow]')
  if (!form.dataset.flowAction || root?.dataset.viewMode !== 'flow') return
  event.preventDefault()
  if (topicFlowPending) return
  topicFlowPending = true
  const component = form.elements.namedItem('component').value
  const body = new FormData(form)
  if (event.submitter?.name)
    body.append(event.submitter.name, event.submitter.value)
  const disabled = [
    ...Array.from(root.querySelectorAll('button')).filter(
      (button) => button.form?.dataset.flowAction
    ),
    ...form.closest('section').querySelectorAll('input, select, textarea'),
  ].filter((element) => !element.disabled)
  for (const element of disabled) element.disabled = true
  root.setAttribute('aria-busy', 'true')
  try {
    const response = await fetch(
      form.getAttribute('action') || window.location.href,
      { method: 'POST', body }
    )
    const url = new URL(response.url)
    const next = new DOMParser().parseFromString(
      await response.text(),
      'text/html'
    )
    const nextRoot = next.querySelector('[data-topic-flow]')
    const selectors = ['.site-frame', 'header', '[data-toast-messages]']
    if (
      !response.ok ||
      url.origin !== window.location.origin ||
      url.pathname !== root.dataset.topicFlow ||
      nextRoot?.dataset.topicFlow !== root.dataset.topicFlow ||
      nextRoot.dataset.viewMode !== 'flow' ||
      selectors.some(
        (selector) =>
          !next.querySelector(selector) || !document.querySelector(selector)
      )
    ) {
      throw new Error('Unexpected guide response')
    }
    const active = document.activeElement
    const keepFocus =
      active?.form?.dataset.flowAction === 'save' && !active.disabled
    const caret =
      keepFocus && typeof active.selectionStart === 'number'
        ? [active.selectionStart, active.selectionEnd]
        : null
    const excluded = form.dataset.flowAction === 'confirm' ? null : component
    if (excluded) topicFlowDrafts.delete(excluded)
    // Capture here so typing in other sections during the request survives.
    rememberTopicFlowDrafts(excluded)
    restoreTopicFlowDrafts(next)
    for (const selector of selectors)
      document.querySelector(selector).replaceWith(next.querySelector(selector))
    const focus =
      (keepFocus && document.getElementById(active.id)) ||
      nextRoot.querySelector('[aria-invalid="true"]') ||
      nextRoot.querySelector('h2') ||
      document.getElementById('main-content')
    if (!/^(INPUT|SELECT|TEXTAREA)$/.test(focus.tagName)) focus.tabIndex = -1
    focus.focus()
    if (caret && typeof focus.selectionStart === 'number')
      focus.setSelectionRange(...caret)
  } catch {
    const error = document.querySelector('[data-flow-error]')
    error.setAttribute('role', 'alert')
    error.textContent = gettext(
      'Could not refresh this guide. Your entries are still here. Check your connection and try again.'
    )
    error.hidden = false
    error.focus()
  } finally {
    for (const element of disabled)
      if (element.isConnected) element.disabled = false
    root.removeAttribute('aria-busy')
    topicFlowPending = false
  }
}

window.addEventListener('input', markTopicFlowDraft)
window.addEventListener('change', markTopicFlowDraft)
window.addEventListener('submit', submitTopicFlowSection)
