// Older shared links contain only a fragment, which the server cannot read.
// Keep navigation on the same page and let the server check applicability.
function topicFlowSectionUrl(href, components) {
  const url = new URL(href)
  if (url.searchParams.has('component') || !url.hash) return null
  let component
  try {
    component = decodeURIComponent(url.hash.slice(1))
  } catch {
    return null
  }
  if (!component || !components.includes(component)) return null
  url.searchParams.set('component', component)
  return url.href
}

function openTopicFlowSection() {
  const components =
    document.querySelector('[data-topic-flow]')?.dataset.flowComponents || ''
  const url = topicFlowSectionUrl(window.location.href, components.split(' '))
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
  const fields = topicFlowFields(form).filter(
    (field) => field.dataset.flowDirty === 'true' || returned.has(field.name)
  )
  return {
    fields: Object.fromEntries(
      fields.map((field) => [field.name, field.value])
    ),
    signature: form.elements.namedItem('signature').value,
    times: Object.fromEntries(
      fields.map((field) => [
        field.name,
        form.elements.namedItem('as_of__' + field.name).value,
      ])
    ),
  }
}

function rememberTopicFlowDrafts(excluded, excludedField = '') {
  for (const form of document.querySelectorAll(
    'form[data-flow-action="save"]'
  )) {
    const component = form.elements.namedItem('component').value
    if (component === excluded && !excludedField) continue
    const draft = topicFlowDraft(form)
    if (component === excluded) {
      delete draft.fields[excludedField]
      delete draft.times[excludedField]
      // This section has just been validated and rendered for review.
      draft.signature = null
    }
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
      if (!applicable.get(component)?.has(name)) delete draft.fields[name]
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
        field.append(option)
      }
      field.value = value
      field.dataset.flowDirty = 'true'
      form.elements.namedItem('as_of__' + field.name).value =
        draft.times[field.name]
      const disclosure = field.closest('[data-saved-answer]')
      if (disclosure) disclosure.open = true
    }
    // A refreshed page must not make an older draft eligible to overwrite
    // newer answers or accept questions whose wording has changed.
    if (draft.signature)
      form.elements.namedItem('signature').value = draft.signature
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
  const confirmedField =
    event.submitter?.name === 'confirm_field' ? event.submitter.value : ''
  if (
    !form.dataset.flowAction ||
    !root ||
    (root.dataset.viewMode !== 'flow' && !confirmedField)
  )
    return
  event.preventDefault()
  if (topicFlowPending) return
  if (
    confirmedField &&
    !form.elements.namedItem(confirmedField).reportValidity()
  )
    return
  topicFlowPending = true
  const component = form.elements.namedItem('component').value
  const body = new FormData(form)
  // Lets the server refuse with JSON where it would redirect to a page.
  body.append('_via_fetch', '1')
  if (event.submitter?.name)
    body.append(event.submitter.name, event.submitter.value)
  if (confirmedField) {
    for (const field of topicFlowFields(form)) {
      if (field.name === confirmedField) continue
      body.delete(field.name)
      body.delete('as_of__' + field.name)
    }
  }
  const disabled = [
    ...Array.from(root.querySelectorAll('button')).filter(
      (button) => button.form?.dataset.flowAction
    ),
    ...(confirmedField
      ? [form.elements.namedItem(confirmedField)]
      : form.closest('section').querySelectorAll('input, select, textarea')),
  ].filter((element) => !element.disabled)
  for (const element of disabled) element.disabled = true
  root.setAttribute('aria-busy', 'true')
  try {
    const response = await fetch(
      form.getAttribute('action') || window.location.href,
      { method: 'POST', body }
    )
    if (response.status === 403) {
      const refusal = await response
        .clone()
        .json()
        .catch(() => null)
      // A reload reaches the step with its messages still unread.
      if (refusal?.code === 'terms_required') {
        window.location.reload()
        return
      }
    }
    const url = new URL(response.url)
    const next = new DOMParser().parseFromString(
      await response.text(),
      'text/html'
    )
    const nextRoot = next.querySelector('[data-topic-flow]')
    // The step itself came back: the request lost its _via_fetch field.
    if (
      !nextRoot &&
      url.origin === window.location.origin &&
      next.querySelector('[data-terms-step]')
    ) {
      window.location.assign(response.url)
      return
    }
    const selectors = ['.site-frame', 'header', '[data-toast-messages]']
    if (
      !response.ok ||
      url.origin !== window.location.origin ||
      url.pathname !== root.dataset.topicFlow ||
      nextRoot?.dataset.topicFlow !== root.dataset.topicFlow ||
      (nextRoot.dataset.viewMode !== root.dataset.viewMode &&
        !response.redirected) ||
      selectors.some(
        (selector) =>
          !next.querySelector(selector) || !document.querySelector(selector)
      )
    ) {
      throw new Error('Unexpected guide response')
    }
    if (confirmedField && nextRoot.dataset.confirmedField === confirmedField) {
      event.submitter.dataset.confirmed = 'true'
      event.submitter.setAttribute('aria-label', gettext('Saved'))
      root.querySelector('[data-flow-status]').textContent =
        gettext('Answer saved.')
      await new Promise((resolve) => setTimeout(resolve, 2000))
      if (!root.isConnected) return
    }
    const active = document.activeElement
    const keepFocus =
      active?.form?.dataset.flowAction === 'save' && !active.disabled
    const caret =
      keepFocus && typeof active.selectionStart === 'number'
        ? [active.selectionStart, active.selectionEnd]
        : null
    topicFlowDrafts.delete(component)
    // Capture here so typing in other sections during the request survives.
    rememberTopicFlowDrafts(component, confirmedField)
    restoreTopicFlowDrafts(next)
    for (const selector of selectors)
      document.querySelector(selector).replaceWith(next.querySelector(selector))
    let focus =
      (keepFocus && document.getElementById(active.id)) ||
      nextRoot.querySelector('[aria-invalid="true"]') ||
      (confirmedField &&
        document
          .getElementById(confirmedField)
          ?.closest('[data-flow-field]')
          ?.querySelector(
            'details:not([open]) > summary, input:not([type="hidden"]), select'
          )) ||
      nextRoot.querySelector('h2') ||
      document.getElementById('main-content')
    // A masked invalid answer's error is outside its closed disclosure.
    focus =
      focus.closest('details:not([open])')?.querySelector('summary') || focus
    if (/^(H2|MAIN)$/.test(focus.tagName)) focus.tabIndex = -1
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
window.addEventListener('click', (event) => {
  const summary = event.target.closest('[data-saved-answer] > summary')
  if (!summary) return
  if (summary.parentElement.open) return
  event.preventDefault()
  summary.parentElement.open = true
  summary.parentElement.querySelector('input, select, textarea').focus()
})
