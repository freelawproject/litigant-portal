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
