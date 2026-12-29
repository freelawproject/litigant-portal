// Format an ISO timestamp as a coarse "time since", e.g. "5 minutes ago".
function timeSince(input) {
  const then = new Date(input).getTime()
  if (isNaN(then)) return ''

  const seconds = Math.max(0, Math.floor((Date.now() - then) / 1000))
  const units = [
    ['year', 31536000],
    ['month', 2592000],
    ['week', 604800],
    ['day', 86400],
    ['hour', 3600],
    ['minute', 60],
  ]

  for (const [name, secs] of units) {
    const value = Math.floor(seconds / secs)
    if (value >= 1) {
      return value + ' ' + name + (value === 1 ? '' : 's') + ' ago'
    }
  }
  return 'just now'
}

window.timeSince = timeSince

// --- Minimal, safe markdown renderer ---------------------------------------
// Everything is HTML-escaped before any markup is added, so LLM output can
// never inject HTML. Links are restricted to http(s)/mailto schemes.

function escapeHtml(s) {
  return String(s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

// Citation chips are a tester tool (#1037): the page's data-citation-chips
// says whether this deployment shows them. Elsewhere the [source:ID] markers
// are dropped from the rendered text; the stored message keeps them.
let showCitationChips = false

// A marker and the spaces before it. The grammar is exactly one or two
// slash-joined slugs (court/key, topic/flow/key), the same pattern as
// CITATION_PATTERN in agents/citations.py; change both together.
const CITATION_MARKER =
  /([ \t]*)\[source:([a-z0-9_-]+(?:\/[a-z0-9_-]+){1,2})\]/g

function setCitationChips(on) {
  showCitationChips = on
}

// A message's text as Copy puts it on the clipboard: the markers stay where
// the page shows them as chips, and go where the page hid them.
function copyableText(content) {
  if (showCitationChips) return content
  return content.replace(CITATION_MARKER, '')
}

function renderInline(text) {
  // Split on inline code spans so their contents are never treated as markdown.
  const parts = escapeHtml(text).split(/(`[^`]+`)/)
  return parts
    .map((part) => {
      if (part.length > 1 && part[0] === '`' && part[part.length - 1] === '`') {
        return '<code>' + part.slice(1, -1) + '</code>'
      }
      return (
        part
          // Citation chips: [source:ID] from grounded answers, matched by
          // CITATION_MARKER. An id outside its grammar stays text, so an
          // invented id never gets a chip. The text is already escaped and the grammar has no
          // quotes, so the id is safe inside the title attribute. Runs before
          // the link rule so that rule never sees these brackets.
          // Without chips, the marker and the spaces before it go, so the
          // sentence's own punctuation closes it up.
          .replace(CITATION_MARKER, (_m, space, id) => {
            if (!showCitationChips) return ''
            return (
              space +
              '<span class="inline-block align-baseline rounded border border-greyscale-200 bg-greyscale-100 px-1 text-xs font-mono text-greyscale-600" title="' +
              id +
              '">' +
              id +
              '</span>'
            )
          })
          .replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_m, label, url) => {
            const safe = /^(https?:|mailto:)/i.test(url) ? url : '#'
            return (
              '<a href="' +
              safe +
              '" target="_blank" rel="noopener noreferrer" class="text-primary-700 underline hover:no-underline">' +
              label +
              '</a>'
            )
          })
          .replace(
            /\*\*([^*]+)\*\*/g,
            '<strong class="font-semibold">$1</strong>'
          )
          .replace(/\*([^*]+)\*/g, '<em class="italic">$1</em>')
      )
    })
    .join('')
}

function renderMarkdown(md) {
  if (!md) return ''
  const lines = md.split('\n')
  const out = []
  let i = 0

  while (i < lines.length) {
    const line = lines[i]

    // Fenced code block.
    if (/^\s*```/.test(line)) {
      const code = []
      i++
      while (i < lines.length && !/^\s*```/.test(lines[i])) {
        code.push(lines[i])
        i++
      }
      i++ // closing fence
      out.push(
        '<pre class="my-2 p-3 rounded-lg bg-greyscale-50 border border-greyscale-200 overflow-x-auto"><code>' +
          escapeHtml(code.join('\n')) +
          '</code></pre>'
      )
      continue
    }

    // Heading (# .. ######) → emphasized line.
    const h = /^(#{1,6})\s+(.*)$/.exec(line)
    if (h) {
      out.push(
        '<p class="font-semibold mt-2 mb-1 first:mt-0">' +
          renderInline(h[2]) +
          '</p>'
      )
      i++
      continue
    }

    // Blockquote.
    if (/^\s*>\s?/.test(line)) {
      const quote = []
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        quote.push(lines[i].replace(/^\s*>\s?/, ''))
        i++
      }
      out.push(
        '<blockquote class="border-l-2 border-greyscale-300 pl-3 my-2 text-base text-greyscale-600">' +
          renderInline(quote.join(' ')) +
          '</blockquote>'
      )
      continue
    }

    // Unordered list.
    if (/^\s*[-*]\s+/.test(line)) {
      const items = []
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
        items.push(
          '<li>' + renderInline(lines[i].replace(/^\s*[-*]\s+/, '')) + '</li>'
        )
        i++
      }
      out.push(
        '<ul class="list-disc pl-5 my-2 space-y-0.5">' +
          items.join('') +
          '</ul>'
      )
      continue
    }

    // Ordered list.
    if (/^\s*\d+\.\s+/.test(line)) {
      const items = []
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(
          '<li>' + renderInline(lines[i].replace(/^\s*\d+\.\s+/, '')) + '</li>'
        )
        i++
      }
      out.push(
        '<ol class="list-decimal pl-5 my-2 space-y-0.5">' +
          items.join('') +
          '</ol>'
      )
      continue
    }

    // Blank line.
    if (/^\s*$/.test(line)) {
      i++
      continue
    }

    // Paragraph — gather until a blank line or a block starter.
    const para = []
    while (
      i < lines.length &&
      !/^\s*$/.test(lines[i]) &&
      !/^\s*```/.test(lines[i]) &&
      !/^#{1,6}\s/.test(lines[i]) &&
      !/^\s*>\s?/.test(lines[i]) &&
      !/^\s*[-*]\s+/.test(lines[i]) &&
      !/^\s*\d+\.\s+/.test(lines[i])
    ) {
      para.push(lines[i])
      i++
    }
    out.push(
      '<p class="my-1.5 first:mt-0 last:mb-0 leading-relaxed">' +
        renderInline(para.join('\n')).replace(/\n/g, '<br>') +
        '</p>'
    )
  }

  return out.join('')
}

// Active-row accent for the history sidebar — a red border when selected,
// a reserved transparent border otherwise (so there's no layout shift).
function threadRowClass(threadId, activeId) {
  return threadId === activeId
    ? 'border-primary-500'
    : 'border-transparent hover:bg-greyscale-100'
}

function blankMessage() {
  return {
    id: 0,
    content: '',
    html: '',
    reviewWarning: false,
    isUser: false,
    isAssistant: false,
    isTool: false,
    notTool: true,
    hasText: false,
    copied: false,
    notCopied: true,
    attachments: [],
    hasAtts: false,
    rowClass: '',
    bubbleClass: '',
    name: '',
    pending: false,
    argsJson: '',
    callHtml: '',
    renderDataJson: '',
    resultHtml: '',
    showCallCustom: false,
    showCallDefault: false,
    showResultCustom: false,
    showResultDefault: false,
    afterReply: false,
  }
}

// Build a message with precomputed style classes + rendered markdown (CSP-safe
// — the template binds dot-paths only, no expressions).
let messageSeq = 0
function makeMessage(role, content, attachments, reviewWarning = false) {
  const isUser = role === 'user'
  const atts = attachments || []
  return {
    ...blankMessage(),
    id: ++messageSeq,
    role,
    content,
    reviewWarning: !!reviewWarning,
    html: isUser ? '' : renderMarkdown(content),
    isUser,
    isAssistant: !isUser,
    thinking: false,
    notThinking: true,
    copied: false,
    notCopied: true,
    isTool: false,
    notTool: true,
    hasText: !isUser || !!content,
    attachments: atts,
    hasAtts: atts.length > 0,
    rowClass: isUser ? 'items-end' : 'items-start',
    bubbleClass: isUser
      ? 'bg-primary-600 text-white'
      : 'bg-greyscale-100 text-greyscale-900',
  }
}

function makeErrorMessage(event) {
  const copy =
    typeof event.message === 'string' && event.message.trim()
      ? event.message
      : 'The assistant is temporarily unavailable.'
  const message = makeMessage('assistant', copy)
  const url = event.fallback_url || ''
  const safeUrl =
    typeof url === 'string' &&
    /^\/(?![\/\\])/.test(url) &&
    !/[\\\u0000-\u001f\u007f]/.test(url)
      ? url
      : '/'
  const label =
    typeof event.fallback_label === 'string' && event.fallback_label.trim()
      ? event.fallback_label
      : 'Browse the help topics'
  message.html +=
    '<p class="my-1.5 last:mb-0"><a href="' +
    escapeHtml(safeUrl) +
    '" class="text-primary-700 underline hover:no-underline">' +
    escapeHtml(label) +
    '</a></p>'
  return message
}

const CHAT_REQUEST_TIMEOUT_MS = 30000
const STREAM_STALL_TIMEOUT_MS = 60000

async function chatRequest(url, body) {
  const response = await fetch(url, {
    method: body ? 'POST' : 'GET',
    headers: { Accept: 'application/json' },
    body,
    cache: 'no-store',
    signal: window.AbortSignal?.timeout?.(CHAT_REQUEST_TIMEOUT_MS),
  })
  if (!response.ok) {
    const error = new Error('Chat request failed')
    error.status = response.status
    try {
      error.code = (await response.json())?.code
    } catch {
      // Not every error has a JSON body.
    }
    throw error
  }
  return response.json()
}

async function submitTurn(base, body, sessionReady) {
  body.append('submission_id', crypto.randomUUID())
  try {
    return await chatRequest(base + 'turns/', body)
  } catch (error) {
    // A lost response can leave a committed turn. Reuse its submission ID.
    // A first anonymous request may also have lost its session cookie.
    if (error.status || !sessionReady) throw error
    return chatRequest(base + 'turns/', body)
  }
}

function isOutstanding(status) {
  return ['queued', 'running', 'stopping'].includes(status)
}

// A Stop request shouldn't have to wait for the next status check.
function waitForCheck(stream, delay) {
  return new Promise((resolve) => {
    const timer = setTimeout(wake, delay)
    function wake() {
      clearTimeout(timer)
      stream.wake = null
      resolve()
    }
    stream.wake = wake
  })
}

async function waitForTurn(base, stream, csrfToken) {
  const url = base + 'turns/' + stream.turnId + '/'
  let delay = 1000
  let stopSent = false
  while (true) {
    if (!navigator.onLine) {
      await new Promise((resolve) =>
        window.addEventListener('online', resolve, { once: true })
      )
    }
    let turn
    try {
      if (stream.stopping && !stopSent) {
        const body = new FormData()
        body.append('csrfmiddlewaretoken', csrfToken)
        turn = await chatRequest(url + 'stop/', body)
        stopSent = true
        delay = 1000
      } else {
        turn = await chatRequest(url)
      }
    } catch (error) {
      if (navigator.onLine) throw error
      continue
    }
    if (!isOutstanding(turn.status)) return turn.status
    if (turn.status === 'stopping') {
      stream.stopping = true
      stopSent = true
    }
    if (stream.stopping && !stopSent) continue
    await waitForCheck(stream, delay)
    delay = Math.min(5000, delay * 2)
  }
}

// Only the submitting page attaches. A closed or silent socket hands off
// to the status endpoint, since the worker can still finish without us.
function connectTurn(stream, onEvent) {
  const url = new URL('/ws/chat/' + stream.turnId, window.location.href)
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
  return new Promise((resolve) => {
    let socket
    try {
      socket = new WebSocket(url)
    } catch {
      resolve()
      return
    }
    stream.socket = socket
    let timer = setTimeout(detach, STREAM_STALL_TIMEOUT_MS)
    function detach() {
      clearTimeout(timer)
      socket.onclose = socket.onmessage = null
      stream.socket = null
      socket.close()
      resolve()
    }
    socket.onclose = detach
    socket.onmessage = ({ data }) => {
      try {
        onEvent(JSON.parse(data))
      } catch (error) {
        window.lpLogger?.({ type: error, msg: 'Chat event failed' })
        detach()
        return
      }
      if (stream.terminal) return detach()
      clearTimeout(timer)
      timer = setTimeout(detach, STREAM_STALL_TIMEOUT_MS)
    }
  })
}

// Chip data for an attachment shown on a sent user message.
function messageAttachment(att) {
  return {
    id: att.id,
    name: att.name,
    isImage: !!att.is_image,
    notImage: !att.is_image,
    url: att.url || '',
    sizeLabel: formatSize(att.size),
    tileClass: fileStyle(att.content_type || '').tileClass,
  }
}

// Pretty-print a value for a "slick JSON box". Empty/undefined -> ''.
function prettyJson(value) {
  if (value === null || value === undefined) return ''
  try {
    return JSON.stringify(value, null, 2)
  } catch (e) {
    return String(value)
  }
}

// Precompute the CSP-safe visibility booleans for a tool part. The default
// JSON boxes persist; a custom call card (spinner) shows only while in flight.
function computeToolFlags(t) {
  const calling = t.status === 'calling'
  const done = t.status === 'done'
  t.isTool = true
  t.notTool = false
  t.isUser = false
  t.isAssistant = false
  t.pending = calling
  t.showCallCustom = t.callMode === 'custom' && calling
  t.showCallDefault = t.callMode === 'default'
  t.showResultCustom = done && t.resultMode === 'custom'
  t.showResultDefault = done && t.resultMode === 'default'
  return t
}

// A tool part from a live `tool_call` event (result fills in later).
function makeToolFromCall(event) {
  return computeToolFlags({
    ...blankMessage(),
    id: ++messageSeq,
    toolId: event.id,
    name: event.name,
    argsJson: prettyJson(event.args || {}),
    callMode: event.render_mode,
    callHtml: event.render_html || '',
    afterReply: !!event.after_reply,
    resultMode: 'pending',
    resultHtml: '',
    renderDataJson: '',
    status: 'calling',
    rowClass: 'items-start',
  })
}

// A completed tool part from a reloaded thread's render item.
function makeToolFromItem(item) {
  return computeToolFlags({
    ...blankMessage(),
    id: ++messageSeq,
    toolId: item.id,
    name: item.name,
    argsJson: prettyJson(item.args || {}),
    callMode: item.call_render_mode,
    callHtml: item.call_render_html || '',
    afterReply: !!item.after_reply,
    resultMode: item.result_render_mode,
    resultHtml: item.result_render_html || '',
    renderDataJson: prettyJson(item.render_data),
    status: 'done',
    rowClass: 'items-start',
  })
}

// A card the person acts on (the review step) streams in before the reply
// that explains it, but belongs below it (#1091). New parts go in ahead of
// the turn's trailing after-reply cards, so those cards stay last.
function replyInsertIndex(messages) {
  let index = messages.length
  while (index > 0 && messages[index - 1].afterReply) index--
  return index
}

// The same placement for a reloaded thread: each turn's after-reply cards
// move to the end of that turn, in order. A user message starts a turn.
function placeCardsAfterReply(parts) {
  const placed = []
  let deferred = []
  for (const part of parts) {
    if (part.afterReply) {
      deferred.push(part)
      continue
    }
    if (part.isUser) {
      placed.push(...deferred)
      deferred = []
    }
    placed.push(part)
  }
  return placed.concat(deferred)
}

// Build a render item (from the reload endpoint) into a message/tool part.
function buildItem(item) {
  if (item.kind === 'tool') return makeToolFromItem(item)
  return makeMessage(
    item.kind,
    item.content,
    (item.attachments || []).map(messageAttachment),
    item.review_warning
  )
}

const MAX_INPUT_HEIGHT = 160

// Title shown for threads that don't have a generated description yet.
const NEW_CHAT_TITLE = 'New chat'

// Shape of a thread id, as the "threads/<uuid:thread_id>/" route accepts it.
const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

// --- Attachments -------------------------------------------------------------

// Mirrors the backend's allowed types (services/upload.py) so obviously bad
// files are rejected before a round trip. The server remains the authority.
const UPLOAD_EXTENSIONS = [
  '.pdf',
  '.doc',
  '.docx',
  '.xls',
  '.xlsx',
  '.txt',
  '.md',
  '.csv',
  '.rtf',
  '.png',
  '.jpg',
  '.jpeg',
  '.gif',
  '.webp',
]
const MAX_UPLOAD_SIZE = 20 * 1024 * 1024 // 20 MB

// Failure reasons; the wrong-type line matches the server's.
const UPLOAD_WRONG_TYPE =
  "This file type isn't supported (%ext). Use PDF, Word, Excel, images or text."
const UPLOAD_TOO_MANY = 'Too many uploads at once. Wait a minute and try again.'
const UPLOAD_SESSION_EXPIRED =
  'Your session expired. Reload the page and try again.'
const UPLOAD_FAILED = 'Upload failed. Check your connection and try again.'
// Only a proxy sends a 413; the file passed our own check.
const UPLOAD_REFUSED_SIZE =
  '%name was refused as too large. Try a smaller file.'

const UPLOAD_ROW_CLASSES = {
  uploading: 'border-greyscale-200 bg-greyscale-50',
  done: 'border-green-200 bg-green-50',
  failed: 'border-red-200 bg-red-50',
}

function uploadTooLargeMessage(file) {
  return file.name + ' is ' + formatSize(file.size) + '. The limit is 20 MB.'
}

// One row in the attach dialog.
function makeUploadJob(seq, name) {
  const job = { id: 'job-' + seq, name }
  applyUploadStatus(job, 'uploading', '')
  return job
}

function uploadAnnouncementText(job) {
  if (job.isUploading) return 'Uploading ' + job.name
  if (job.isDone) return 'Uploaded ' + job.name
  return job.name + ' failed: ' + job.error
}

// Recompute the flags the template binds to.
function applyUploadStatus(job, status, error) {
  job.status = status
  job.error = error || ''
  job.isUploading = status === 'uploading'
  job.isDone = status === 'done'
  job.isFailed = status === 'failed'
  job.rowClass = UPLOAD_ROW_CLASSES[status]
}

// The terms changed since the page loaded. A reload shows the step.
function isTermsRefusal(status, code) {
  return status === 403 && code === 'terms_required'
}

// The step returns to the page asked for, so name the open conversation.
function termsStepShow(threadId) {
  if (!threadId) {
    window.location.reload()
    return
  }
  const params = new URLSearchParams(window.location.search)
  params.set('thread', threadId)
  window.location.assign(
    window.location.pathname + '?' + params + window.location.hash
  )
}

// A JSON error from our own view is shown as is.
function uploadFailureMessage(file, response, body) {
  if (body && body.error) return body.error
  if (response.status === 413) {
    return UPLOAD_REFUSED_SIZE.replace('%name', file.name)
  }
  if (response.status === 429) return UPLOAD_TOO_MANY
  if (response.status === 403) return UPLOAD_SESSION_EXPIRED
  return UPLOAD_FAILED
}

const DROPZONE_IDLE =
  'border-greyscale-300 bg-greyscale-25 hover:border-primary-400 hover:bg-primary-25'
const DROPZONE_ACTIVE = 'border-primary-500 bg-primary-50'

function formatSize(bytes) {
  if (typeof bytes !== 'number' || isNaN(bytes)) return ''
  if (bytes < 1024) return bytes + ' B'
  if (bytes < 1048576) return Math.round(bytes / 1024) + ' KB'
  return (bytes / 1048576).toFixed(1) + ' MB'
}

// Badge text + tinted tile classes for non-image files, keyed by content type.
const FILE_STYLES = [
  [/pdf/, 'PDF', 'bg-red-50 text-red-600'],
  [/msword|wordprocessing/, 'DOC', 'bg-blue-50 text-blue-600'],
  [/ms-excel|spreadsheet/, 'XLS', 'bg-green-50 text-green-700'],
  [/csv/, 'CSV', 'bg-green-50 text-green-700'],
  [/markdown/, 'MD', 'bg-greyscale-100 text-greyscale-600'],
  [/rtf/, 'RTF', 'bg-greyscale-100 text-greyscale-600'],
  [/text/, 'TXT', 'bg-greyscale-100 text-greyscale-600'],
]

function fileStyle(contentType) {
  for (const [pattern, badge, tileClass] of FILE_STYLES) {
    if (pattern.test(contentType)) return { badge, tileClass }
  }
  return { badge: 'FILE', tileClass: 'bg-greyscale-100 text-greyscale-600' }
}

function uploadCardClass(selected) {
  return selected
    ? 'border-primary-500 ring-2 ring-primary-500/50 shadow-sm'
    : 'border-greyscale-200 hover:border-greyscale-300 hover:shadow-md'
}

// The per-card delete control: a small X at rest that expands into a
// red "Confirm delete" pill; clicking anywhere else collapses it.
function uploadDeleteClass(armed) {
  return (
    'absolute top-1.5 z-10 inline-flex items-center justify-center ' +
    'border shadow cursor-pointer transition-all duration-150 ' +
    (armed
      ? 'inset-x-1.5 min-h-5 px-2 py-0.5 rounded-lg bg-red-600 border-red-600 text-white'
      : 'right-1.5 w-5 h-5 rounded-full bg-white/90 border-greyscale-200 text-greyscale-400 hover:text-red-600 hover:border-red-300')
  )
}

const DELETE_TITLE = 'Delete file'
const DELETE_ARMED_TITLE = 'Permanently delete this file'

// Precompute everything the CSP-safe template needs to render an upload card.
function decorateUpload(upload, selected) {
  return {
    ...upload,
    ...fileStyle(upload.content_type),
    isImage: upload.is_image,
    notImage: !upload.is_image,
    sizeLabel: formatSize(upload.size),
    metaLabel: formatSize(upload.size) + ' · ' + timeSince(upload.created_at),
    selected,
    cardClass: uploadCardClass(selected),
    deleteArmed: false,
    deleteIdle: true,
    deleteClass: uploadDeleteClass(false),
    deleteTitle: DELETE_TITLE,
  }
}

document.addEventListener('alpine:init', () => {
  Alpine.data('chatApp', () => ({
    // Mount point of the agent's API (e.g. "/api/agents/assistant/") — the
    // component itself is agent-agnostic.
    base: '',
    reviewWarningText: '',
    // Server-rendered briefcase fragment, re-fetched when a tool saves a fact.
    briefcaseUrl: '',
    briefcaseFetches: 0,
    // The flow of the guide that linked here. Only the first new
    // conversation starts on it.
    guideFlow: '',
    // History sidebar
    threads: [],
    sessionReady: false,
    pageUrl: '',
    showEmpty: false,
    // Conversation
    messages: [],
    conversationEmpty: true,
    // The toolbar's delete and New chat wait for the person's first
    // message: the automatic greeting alone is not a conversation to act on.
    hasQuestion: false,
    noQuestion: true,
    input: '',
    threadId: null,
    threadTitle: '',
    streaming: false,
    // True while openThread() is fetching, so a send can't race the load
    // and land in the wrong thread.
    loadingThread: false,
    loadingThreadId: null,
    navigationId: 0,
    pendingOpening: null,
    sendDisabled: true,
    confirmingDelete: false,
    thinkingVisible: false,
    checkingVisible: false,
    // The in-flight stream context, if any. It owns the message array it
    // writes into, so switching threads mid-stream just detaches the view
    // while the stream keeps filling its own buffer in the background.
    activeStream: null,
    // Sidebar status per thread id: 'streaming' | 'unseen' (finished in
    // the background and not yet viewed).
    threadStatus: {},
    // Agent state for the active thread (pulled on load + as messages stream).
    stateData: {},
    stateJson: '',
    hasState: false,
    noState: true,
    // Attach-files modal + attachments riding on the next message.
    attachOpen: false,
    uploads: [],
    hasUploads: false,
    uploadsEmpty: false,
    // One per file picked; cleared on close.
    uploadJobs: [],
    hasUploadJobs: false,
    uploadSeq: 0,
    // Live region text, and the lines waiting for the next tick.
    uploadAnnouncement: '',
    pendingAnnouncements: [],
    dragDepth: 0,
    dropzoneClass: DROPZONE_IDLE,
    attachments: [],
    hasAttachments: false,
    uploadCountLabel: '',
    selectedLabel: '',
    attachLabel: 'Attach',
    attachDisabled: true,

    async init() {
      this.base = this.$root.dataset.agentBase
      this.reviewWarningText = this.$root.dataset.reviewWarning
      this.briefcaseUrl = this.$root.dataset.briefcaseUrl
      this.guideFlow = this.$root.dataset.guideFlow || ''
      setCitationChips(this.$root.dataset.citationChips === 'true')
      // On the first visit the sidebar establishes the anonymous session.
      // Starting a turn in parallel could give the socket a different owner.
      this.loadingThread = true
      await this.loadThreads()
      this.loadingThread = false
      this.openInitialConversation()
    },

    // A supplied question starts its own turn, without a separate greeting.
    // Consume both parameters together so initialization starts only one turn.
    openInitialConversation() {
      const params = new URLSearchParams(window.location.search)
      const threadId = (params.get('thread') || '').trim()
      const message = (params.get('q') || '').trim()
      params.delete('thread')
      params.delete('q')
      const query = params.toString()
      this.pageUrl =
        window.location.pathname +
        (query ? '?' + query : '') +
        window.location.hash
      const saved = window.history.state
      window.history.replaceState(saved, '', this.pageUrl)
      if (message) this.sendMessage(message, null)
      else if (threadId) {
        if (UUID_RE.test(threadId)) this.openSavedThread(threadId)
      } else if (UUID_RE.test(saved?.chatThread)) {
        this.openSavedThread(saved.chatThread, saved)
      } else this.newChat()
    },

    // An existing conversation keeps its own flow. If it cannot load, the
    // next new conversation still starts on the guide.
    async openSavedThread(threadId, saved = null) {
      const guideFlow = this.guideFlow
      this.guideFlow = ''
      if (await this.openThread(threadId, saved)) this.guideFlow = guideFlow
    },

    // Reload resumes the selected conversation without putting private
    // messages or a persistent conversation link in the address bar.
    rememberThread(turnId = null) {
      window.history?.replaceState(
        { chatThread: this.threadId, chatTurn: turnId },
        '',
        this.pageUrl
      )
    },

    // --- History ---

    async loadThreads() {
      try {
        const data = await chatRequest(this.base + 'threads/')
        this.sessionReady = true
        this.threads = (data.threads || []).map((thread) => ({
          ...thread,
          title: thread.description || NEW_CHAT_TITLE,
          relativeTime: timeSince(thread.last_at),
          rowClass: threadRowClass(thread.id, this.threadId),
          dotClass: this.threadDotClass(thread.id),
        }))
        // Pick up a freshly generated description for the active thread.
        const active = this.threads.find((t) => t.id === this.threadId)
        if (active) this.threadTitle = active.title
      } catch (e) {
        console.error('Failed to load chat history:', e)
      }
      this.showEmpty = this.threads.length === 0
    },

    // Recompute which history row reads as active.
    markActive() {
      this.threads.forEach((t) => {
        t.rowClass = threadRowClass(t.id, this.threadId)
      })
    },

    // --- Stream/thread status ---

    // Whether the conversation view is showing this stream's thread.
    attached(stream) {
      return this.messages === stream.messages
    },

    threadDotClass(threadId) {
      const status = this.threadStatus[threadId]
      if (status === 'streaming') return 'bg-yellow-400 animate-pulse'
      if (status === 'unseen') return 'bg-green-500'
      return 'bg-greyscale-300'
    },

    setThreadStatus(threadId, status) {
      if (!threadId) return
      if (status) this.threadStatus[threadId] = status
      else delete this.threadStatus[threadId]
      this.threads.forEach((t) => {
        t.dotClass = this.threadDotClass(t.id)
      })
    },

    // --- Conversation ---

    newChat() {
      if (
        this.threadId === null &&
        (this.pendingOpening ||
          (this.activeStream && this.attached(this.activeStream)))
      )
        return
      this.navigationId += 1
      this.loadingThread = false
      this.loadingThreadId = null
      this.pendingOpening = null
      this.closeDrawers()
      this.threadId = null
      if (window.history?.state?.chatThread) this.rememberThread()
      this.threadTitle = ''
      // A fresh array detaches the view from any in-flight stream, which
      // keeps writing into its own buffer.
      this.messages = []
      this.conversationEmpty = true
      this.updateQuestion()
      this.setState({})
      this.refreshBriefcase()
      this.clearInput()
      this.clearAttachments()
      this.markActive()
      this.updateThinking()
      this.queueOpening()
    },

    // Opening an active conversation follows its existing turn. Only an
    // idle conversation needs a new greeting.
    queueOpening(turn = null) {
      this.pendingOpening = {
        turn,
        navigationId: this.navigationId,
        threadId: this.threadId,
      }
      this.startPendingOpening()
    },

    startPendingOpening() {
      if (this.streaming || this.loadingThread) return
      const visit = this.pendingOpening
      this.pendingOpening = null
      if (visit && visit.navigationId === this.navigationId) {
        if (visit.turn) {
          const stream = this.beginStream(visit.threadId)
          this.followConversation(stream, visit.turn).finally(() =>
            this.finishStream(stream)
          )
        } else {
          this.sendMessage('', visit.threadId, 'open')
        }
      }
    },

    updateQuestion() {
      this.hasQuestion = this.messages.some((m) => m.isUser)
      this.noQuestion = !this.hasQuestion
    },

    // --- Drawers ---

    // Below xl the site frame's regions are native popover drawers (#988).
    // Choosing a thread or starting a new chat closes whichever one is open.
    closeDrawers() {
      for (const id of ['frame-left', 'frame-right']) {
        const region = document.getElementById(id)
        if (
          region &&
          typeof region.hidePopover === 'function' &&
          region.matches(':popover-open')
        ) {
          region.hidePopover()
        }
      }
    },

    // Open the delete-confirmation modal for the active thread.
    deleteThread() {
      if (!this.threadId) return
      this.confirmingDelete = true
    },

    cancelDelete() {
      this.confirmingDelete = false
    },

    // Confirmed delete — remove the thread and reset to a fresh conversation.
    async confirmDelete() {
      if (!this.threadId) return
      try {
        const body = new FormData()
        body.append('csrfmiddlewaretoken', this.csrfToken())
        const res = await fetch(
          this.base + 'threads/' + this.threadId + '/delete/',
          { method: 'POST', body }
        )
        if (!res.ok) throw new Error('Request failed: ' + res.status)
        this.confirmingDelete = false
        this.newChat()
        this.loadThreads()
      } catch (e) {
        console.error('Failed to delete thread:', e)
      }
    },

    // Click handler for a history row — the thread id rides on the element.
    selectThread(e) {
      this.closeDrawers()
      this.openThread(e.currentTarget.dataset.threadId)
    },

    // Load a thread's messages into the center conversation. If a stream
    // is running for that thread, re-attach to its live buffer instead.
    async openThread(threadId, saved = null) {
      if (
        this.loadingThreadId === threadId ||
        (!this.loadingThread && this.threadId === threadId)
      )
        return
      const navigationId = ++this.navigationId
      this.pendingOpening = null
      this.loadingThreadId = threadId
      // Viewing the thread acknowledges a background-finished stream; an
      // in-progress stream keeps its yellow dot.
      if (this.threadStatus[threadId] === 'unseen') {
        this.setThreadStatus(threadId, null)
      }

      const live = this.activeStream
      if (live && live.threadId === threadId) {
        this.loadingThread = false
        this.loadingThreadId = null
        const row = this.threads.find((t) => t.id === threadId)
        this.threadId = threadId
        this.refreshBriefcase()
        this.threadTitle = (row && row.title) || NEW_CHAT_TITLE
        this.messages = live.messages
        this.setState(live.state)
        this.rememberThread(live.turnId)
        this.conversationEmpty = false
        this.updateQuestion()
        this.clearInput()
        this.clearAttachments()
        this.markActive()
        this.updateThinking()
        this.scrollToBottom()
        return
      }

      this.loadingThread = true
      this.clearInput()
      this.clearAttachments()
      let loaded = false
      let failed = false
      let turn
      try {
        const data = await chatRequest(
          this.base + 'threads/' + encodeURIComponent(threadId) + '/'
        )
        if (navigationId !== this.navigationId) return
        turn = data.outstanding_turns?.[0]
        if (UUID_RE.test(saved?.chatTurn)) {
          // The worker may have finished between reload and this request.
          turn =
            data.outstanding_turns?.find((t) => t.turn_id === saved.chatTurn) ||
            (await chatRequest(this.base + 'turns/' + saved.chatTurn + '/'))
          if (navigationId !== this.navigationId) return
        }
        this.threadId = data.id
        this.rememberThread(turn?.turn_id)
        this.refreshBriefcase()
        this.threadTitle = data.description || NEW_CHAT_TITLE
        this.messages = placeCardsAfterReply((data.items || []).map(buildItem))
        this.setState(data.state)
        this.conversationEmpty = this.messages.length === 0
        this.updateQuestion()
        this.markActive()
        this.updateThinking()
        this.scrollToBottom()
        loaded = true
      } catch (e) {
        if (isTermsRefusal(e.status, e.code)) {
          if (navigationId === this.navigationId) termsStepShow(threadId)
          return
        }
        if (navigationId === this.navigationId) {
          failed = true
          console.error('Failed to load thread:', e)
          this.messages.push(
            makeErrorMessage({
              message:
                'Unable to load this conversation. Please try opening it again.',
            })
          )
          this.conversationEmpty = false
        }
      } finally {
        if (navigationId === this.navigationId) {
          this.loadingThread = false
          this.loadingThreadId = null
          if (loaded && (turn || !saved)) this.queueOpening(turn)
          this.refreshSendState()
        }
      }
      return failed
    },

    // --- Input ---

    updateInput(e) {
      this.input = e.target.value
      this.autoResize(e.target)
      this.refreshSendState()
    },

    get composerDisabled() {
      return this.streaming || this.loadingThread
    },

    // The send button is disabled while streaming, while a thread is
    // loading, or when there is nothing to send: no text and no chips.
    refreshSendState() {
      this.sendDisabled =
        this.composerDisabled || (!this.input.trim() && !this.hasAttachments)
    },

    handleKeydown(e) {
      // Enter sends; Shift+Enter inserts a newline.
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault()
        this.send()
      }
    },

    autoResize(el) {
      if (!el) return
      el.style.height = 'auto'
      el.style.height = Math.min(el.scrollHeight, MAX_INPUT_HEIGHT) + 'px'
    },

    clearInput() {
      this.input = ''
      this.refreshSendState()
      this.$nextTick(() => this.autoResize(this.$refs.input))
    },

    // Not while a thread loads: it may already hold a question.
    get showPrompts() {
      return this.noQuestion && !this.loadingThread
    },

    // A suggested prompt fills the box for the person to edit or send.
    usePrompt(e) {
      this.input = e.currentTarget.dataset.prompt
      this.refreshSendState()
      this.$nextTick(() => {
        this.autoResize(this.$refs.input)
        this.$refs.input?.focus()
      })
    },

    // Send the composer's text and chips; true when a message went out.
    send() {
      const message = this.input.trim()
      if (!message && !this.hasAttachments) return false
      if (this.composerDisabled) return false
      this.clearInput()
      this.sendMessage(message, this.threadId)
      return true
    },

    async sendMessage(message, threadId, intent = 'message') {
      if (this.composerDisabled) return
      const opening = intent === 'open'
      const attachments = opening ? [] : this.attachments
      if (!opening) {
        this.clearAttachments()
        this.messages.push(makeMessage('user', message, attachments))
      }
      const stream = this.beginStream(threadId)
      this.scrollToBottom()
      try {
        const body = new FormData()
        body.append('intent', intent)
        if (!opening) body.append('message', message)
        body.append('csrfmiddlewaretoken', this.csrfToken())
        const timeZone = Intl.DateTimeFormat().resolvedOptions().timeZone
        if (timeZone) body.append('client_timezone', timeZone)
        if (threadId) body.append('thread_id', threadId)
        else if (this.guideFlow) body.append('topic_flow', this.guideFlow)
        attachments.forEach((a) => body.append('attachment_ids', a.id))

        const turn = await submitTurn(this.base, body, this.sessionReady)
        if (turn.client_timezone_invalid === true) {
          window.lpLogger?.({
            type: 'warning',
            msg: 'Client timezone unavailable; using UTC',
          })
        }
        this.acceptTurn(stream, turn)
        if (!threadId) this.guideFlow = ''
        if (!stream.stopping && ['queued', 'running'].includes(turn.status)) {
          await connectTurn(stream, (event) => this.handleEvent(stream, event))
        }
        if (!stream.failureRendered) {
          // Another tab may have submitted a follow-up while we streamed.
          // After done, load history directly. Otherwise check this turn first.
          await this.followConversation(stream, stream.terminal ? null : turn)
        }
      } catch (error) {
        if (isTermsRefusal(error.status, error.code)) {
          termsStepShow(stream.threadId)
          return
        }
        if (opening && threadId && !stream.turnId && error.status === 409) {
          // Another tab just submitted. Follow that turn without greeting again.
          await this.followConversation(stream)
        } else {
          this.reportFailure(stream, error, intent)
        }
      } finally {
        this.finishStream(stream)
      }
    },

    beginStream(threadId) {
      this.activeStream = {
        threadId,
        turnId: null,
        messages: this.messages,
        state: this.stateData,
        openIndex: null,
        hadAssistantText: false,
        failureRendered: false,
        terminal: false,
        judging: false,
        stopping: false,
        waiting: false,
        socket: null,
      }
      this.conversationEmpty = false
      this.updateQuestion()
      this.streaming = true
      this.setThreadStatus(threadId, 'streaming')
      this.refreshSendState()
      this.updateThinking()
      return this.activeStream
    },

    acceptTurn(stream, turn) {
      if (
        !UUID_RE.test(turn.turn_id) ||
        !UUID_RE.test(turn.thread_id) ||
        (stream.threadId && stream.threadId !== turn.thread_id)
      ) {
        throw new Error('Invalid chat turn')
      }
      stream.turnId = turn.turn_id
      stream.threadId = turn.thread_id
      this.setThreadStatus(stream.threadId, 'streaming')
      if (this.attached(stream)) {
        this.threadId = turn.thread_id
        this.rememberThread(stream.turnId)
        if (!this.threadTitle) this.threadTitle = NEW_CHAT_TITLE
        this.markActive()
      }
      if (
        turn.intent === 'message' &&
        !this.threads.some((t) => t.id === turn.thread_id)
      )
        this.loadThreads()
    },

    get showStop() {
      return (
        !!this.activeStream &&
        this.attached(this.activeStream) &&
        !this.activeStream.terminal
      )
    },

    get showSend() {
      return !this.showStop
    },

    get stopping() {
      return !!this.activeStream?.stopping
    },

    get waitingForReply() {
      return this.showStop && this.activeStream.waiting && !this.stopping
    },

    get stoppingReply() {
      return this.showStop && this.stopping
    },

    stop() {
      const stream = this.activeStream
      if (!this.showStop || stream.stopping) return
      stream.stopping = true
      if (stream.socket?.readyState === WebSocket.OPEN) {
        stream.socket.send('stop')
      } else {
        // If submission or connection is pending, waitForTurn will POST Stop
        // as soon as we know which turn to cancel.
        stream.socket?.close()
        stream.wake?.()
      }
    },

    async reloadSaved(stream) {
      const data = await chatRequest(
        this.base + 'threads/' + stream.threadId + '/'
      )
      const saved = placeCardsAfterReply(data.items.map(buildItem))
      stream.messages.splice(0, stream.messages.length, ...saved)
      stream.hadAssistantText = false
      stream.state = data.state
      if (this.attached(stream)) {
        this.updateQuestion()
        this.threadTitle = data.description || NEW_CHAT_TITLE
        this.setState(data.state)
        this.scrollToBottom()
      }
      this.refreshBriefcase()
      return data.outstanding_turns || []
    },

    // A reload, a missed socket or a queued follow-up can all leave the
    // browser behind the database. Read completed turns in submission order.
    async followConversation(stream, turn) {
      try {
        if (!turn) [turn] = await this.reloadSaved(stream)
        while (turn) {
          if (turn.turn_id !== stream.turnId) {
            if (!this.attached(stream)) return
            if (stream.turnId) stream.stopping = false
            stream.terminal = false
            this.acceptTurn(stream, turn)
          }
          let status = turn.status
          if (isOutstanding(status)) {
            stream.waiting = true
            stream.judging = false
            this.updateThinking()
            status = await waitForTurn(this.base, stream, this.csrfToken())
          }
          // A retry can return a completed turn before we open a socket.
          const [next] = await this.reloadSaved(stream)
          if (status === 'failed' || status === 'interrupted') {
            this.failStream(stream)
            return
          }
          turn = next
        }
      } catch (error) {
        if (!stream.terminal) return this.reportFailure(stream, error)
        window.lpLogger?.({ type: error, msg: 'Chat history refresh failed' })
        this.appendAssistant(
          stream,
          'We couldn’t refresh this conversation. Reload this page to see the latest messages.'
        )
        if (this.attached(stream)) this.scrollToBottom()
      }
    },

    reportFailure(stream, error, intent) {
      window.lpLogger?.({ type: error, msg: 'Chat stream failed' })
      if (stream.turnId) {
        stream.unknown = true
        this.failStream(stream, {
          message:
            'We couldn’t check the reply. Reload this page to see if it finished.',
        })
      } else if (error.status === 403 || error.status === 409) {
        // A rejected retry can follow a successful first submission.
        this.failStream(stream, {
          message:
            intent === 'message'
              ? 'We couldn’t confirm whether your message was sent. Reload this page and check your chats before sending it again.'
              : 'We couldn’t open this chat. Reload this page and try again.',
        })
      } else {
        this.failStream(stream)
      }
    },

    finishStream(stream) {
      this.streaming = false
      this.setThreadStatus(
        stream.threadId,
        this.attached(stream) ? null : 'unseen'
      )
      if (this.attached(stream)) {
        if (!stream.unknown) this.rememberThread()
        this.conversationEmpty = !this.messages.length
      }
      this.activeStream = null
      this.startPendingOpening()
      this.updateThinking()
      this.refreshSendState()
      this.loadThreads()
      this.$nextTick(() => {
        if (
          this.attached(stream) &&
          !this.streaming &&
          !this.attachOpen &&
          !this.confirmingDelete &&
          document.hasFocus() &&
          document.activeElement === document.body
        ) {
          this.$refs.input?.focus({ preventScroll: true })
        }
      })
    },

    // Swap in the server-rendered briefcase when a tool saved or corrected
    // an answer (#941). Django renders the panel; this only replaces the
    // mounted copy with the fresh markup. Only the latest fetch swaps, so an
    // earlier response that resolves late can't put back stale facts.
    async refreshBriefcase() {
      if (!this.briefcaseUrl) return
      const fetchId = ++this.briefcaseFetches
      const threadId = this.threadId
      try {
        const url = threadId
          ? this.briefcaseUrl + '?thread_id=' + encodeURIComponent(threadId)
          : this.briefcaseUrl
        const res = await fetch(url)
        if (!res.ok) throw new Error('Request failed: ' + res.status)
        const fresh = new DOMParser()
          .parseFromString(await res.text(), 'text/html')
          .querySelector('[data-briefcase-facts]')
        if (
          !fresh ||
          fetchId !== this.briefcaseFetches ||
          threadId !== this.threadId
        )
          return
        this.$root.querySelectorAll('[data-briefcase-facts]').forEach((el) => {
          el.replaceWith(fresh.cloneNode(true))
        })
      } catch (e) {
        console.error('Failed to refresh briefcase:', e)
      }
    },

    handleEvent(stream, event) {
      if (
        !event ||
        typeof event !== 'object' ||
        typeof event.type !== 'string'
      ) {
        return
      }
      if (event.type === 'heartbeat') {
        if (stream.judging) {
          stream.judging = false
          if (this.attached(stream)) this.updateThinking()
        }
        return
      }
      if (event.type === 'judging') {
        stream.judging = true
      } else if (event.type === 'content_delta') {
        stream.judging = false
        this.appendContent(stream, event.content || '', event.review_warning)
      } else if (event.type === 'tool_call') {
        stream.judging = false
        // A new tool starts a fresh text run after it.
        stream.openIndex = null
        const tool = makeToolFromCall(event)
        const index = tool.afterReply
          ? stream.messages.length
          : replyInsertIndex(stream.messages)
        stream.messages.splice(index, 0, tool)
      } else if (event.type === 'tool_response') {
        this.applyToolResponse(stream, event)
      } else if (event.type === 'description') {
        if (this.attached(stream)) this.threadTitle = event.description
      } else if (event.type === 'state') {
        stream.state = event.state
        if (this.attached(stream)) this.setState(event.state)
      } else if (event.type === 'briefcase_changed') {
        // Facts are shared, but applicability follows the thread being viewed.
        this.refreshBriefcase()
      } else if (event.type === 'error') {
        this.failStream(stream, event)
      } else if (event.type === 'done') {
        stream.judging = false
        stream.terminal = true
      }
      if (this.attached(stream)) {
        this.updateThinking()
        this.scrollToBottom()
      }
    },

    failStream(stream, event = {}) {
      if (stream.failureRendered) return
      stream.judging = false
      stream.failureRendered = true
      stream.terminal = true
      stream.messages.forEach((message, index) => {
        if (message.isTool && message.status === 'calling') {
          stream.messages[index] = computeToolFlags({
            ...message,
            status: 'failed',
          })
        }
      })
      if (stream.hadAssistantText) {
        this.appendAssistant(stream, 'This response may be incomplete.')
      }
      stream.messages.push(makeErrorMessage(event))
      stream.openIndex = null
      if (this.attached(stream)) {
        this.updateThinking()
        this.scrollToBottom()
      }
    },

    // Append streamed content to the open assistant part (creating it lazily).
    appendContent(stream, text, reviewWarning = false) {
      if (text) stream.hadAssistantText = true
      if (stream.openIndex === null) {
        stream.openIndex = replyInsertIndex(stream.messages)
        stream.messages.splice(
          stream.openIndex,
          0,
          makeMessage('assistant', '')
        )
      }
      const msg = stream.messages[stream.openIndex]
      const content = msg.content + text
      stream.messages[stream.openIndex] = {
        ...msg,
        content,
        reviewWarning: !!reviewWarning || msg.reviewWarning,
        html: renderMarkdown(content),
      }
    },

    // Append a complete assistant message (e.g. an error) and close the run.
    appendAssistant(stream, content) {
      stream.messages.push(makeMessage('assistant', content))
      stream.openIndex = null
    },

    // Fill a pending tool part with its result once the tool finishes.
    applyToolResponse(stream, event) {
      const index = stream.messages.findIndex(
        (m) => m.isTool && m.toolId === event.id
      )
      if (index === -1) return
      const part = { ...stream.messages[index] }
      part.resultMode = event.render_mode
      part.resultHtml = event.render_html || ''
      part.renderDataJson = prettyJson(event.render_data)
      part.status = 'done'
      stream.messages[index] = computeToolFlags(part)
    },

    // Pull in agent state (on load and as the stream reports changes).
    setState(state) {
      this.stateData = state || {}
      this.stateJson = prettyJson(this.stateData)
      this.hasState = !!state && Object.keys(state).length > 0
      this.noState = !this.hasState
    },

    // Show the standalone thinking row while waiting, unless a tool spinner or
    // streaming text is already the most recent thing on screen. Only the
    // stream attached to the visible thread shows it.
    updateThinking() {
      this.checkingVisible = false
      if (
        !this.streaming ||
        !this.activeStream ||
        this.activeStream.terminal ||
        !this.attached(this.activeStream)
      ) {
        this.thinkingVisible = false
        return
      }
      if (this.activeStream.judging) {
        this.thinkingVisible = true
        this.checkingVisible = true
        return
      }
      // A running tool's spinner stands in for the thinking row. Tools and
      // reply text stream in above any after-reply card, so check the part
      // just above those cards as well as the very last one.
      const isCallingTool = (m) => m && m.isTool && m.status === 'calling'
      const last = this.messages[this.messages.length - 1]
      const reply = this.messages[replyInsertIndex(this.messages) - 1]
      if (isCallingTool(last) || isCallingTool(reply)) {
        this.thinkingVisible = false
        return
      }
      if (reply && reply.isAssistant && reply.content) {
        this.thinkingVisible = false
        return
      }
      this.thinkingVisible = true
    },

    // Copy a message's text — the message id rides on the button.
    copyMessage(e) {
      const id = Number(e.currentTarget.dataset.messageId)
      const message = this.messages.find((m) => m.id === id)
      if (!message) return
      if (navigator.clipboard) {
        const content = copyableText(message.content)
        navigator.clipboard.writeText(
          message.reviewWarning
            ? this.reviewWarningText + '\n\n' + content
            : content
        )
      }
      message.copied = true
      message.notCopied = false
      setTimeout(() => {
        message.copied = false
        message.notCopied = true
      }, 1500)
    },

    // --- Attachments ---

    async openAttach() {
      this.attachOpen = true
      // Dialog focus management: move focus into the modal on open and
      // return it to the trigger on close.
      this.attachTrigger = document.activeElement
      this.$nextTick(() => this.$refs.dropzone?.focus())
      await this.loadUploads()
    },

    closeAttach() {
      this.attachOpen = false
      this.dragDepth = 0
      this.dropzoneClass = DROPZONE_IDLE
      this.disarmUploadDelete()
      this.uploadJobs = []
      this.uploadAnnouncement = ''
      this.pendingAnnouncements = []
      this.refreshAttachState()
      if (this.attachTrigger) {
        this.attachTrigger.focus()
        this.attachTrigger = null
      }
    },

    // Fetch the identity's uploads; anything already attached shows selected.
    async loadUploads() {
      try {
        const res = await fetch(this.base + 'uploads/', {
          headers: { Accept: 'application/json' },
        })
        if (!res.ok) throw new Error('Request failed: ' + res.status)
        const data = await res.json()
        const attached = new Set(this.attachments.map((a) => a.id))
        this.uploads = (data.uploads || []).map((u) =>
          decorateUpload(u, attached.has(u.id))
        )
      } catch (e) {
        console.error('Failed to load uploads:', e)
      }
      this.refreshAttachState()
    },

    // Recompute the CSP-safe labels/flags the modal binds to.
    refreshAttachState() {
      this.hasUploads = this.uploads.length > 0
      this.hasUploadJobs = this.uploadJobs.length > 0
      this.uploadsEmpty = !this.hasUploads && !this.hasUploadJobs
      this.uploadCountLabel =
        this.uploads.length === 1 ? '1 file' : this.uploads.length + ' files'
      const count = this.uploads.filter((u) => u.selected).length
      this.selectedLabel =
        count === 0
          ? 'No files selected'
          : count === 1
            ? '1 file selected'
            : count + ' files selected'
      this.attachLabel = count > 1 ? 'Attach ' + count + ' files' : 'Attach'
      // With nothing selected, Attach still works as "detach all" if there
      // are chips on the composer; otherwise it's a no-op, so disable it.
      this.attachDisabled = count === 0 && this.attachments.length === 0
    },

    setUploadStatus(job, status, error) {
      applyUploadStatus(job, status, error)
      this.announce(uploadAnnouncementText(job))
    },

    // Same-tick lines are joined into one announcement so none is lost.
    // Clear first so a repeat is announced again.
    announce(text) {
      this.pendingAnnouncements.push(text)
      if (this.pendingAnnouncements.length > 1) return
      this.uploadAnnouncement = ''
      this.$nextTick(() => {
        this.uploadAnnouncement = this.pendingAnnouncements.join('. ')
        this.pendingAnnouncements = []
      })
    },

    browseFiles() {
      this.$refs.fileInput.click()
    },

    handleFileInput(e) {
      this.uploadFiles(e.target.files)
      e.target.value = ''
    },

    // Drag state uses a depth counter — dragleave fires on every child hop.
    dragEnter() {
      this.dragDepth++
      this.dropzoneClass = DROPZONE_ACTIVE
    },

    dragOver() {},

    dragLeave() {
      this.dragDepth = Math.max(0, this.dragDepth - 1)
      if (this.dragDepth === 0) this.dropzoneClass = DROPZONE_IDLE
    },

    handleDrop(e) {
      this.dragDepth = 0
      this.dropzoneClass = DROPZONE_IDLE
      if (e.dataTransfer) this.uploadFiles(e.dataTransfer.files)
    },

    // Upload files concurrently; each success lands in the grid pre-selected.
    async uploadFiles(fileList) {
      const files = Array.from(fileList || [])
      if (!files.length) return

      // A new pick drops the finished rows.
      this.uploadJobs = this.uploadJobs.filter((j) => j.isUploading)

      await Promise.all(
        files.map(async (file) => {
          // Read back through Alpine's proxy so changes are tracked.
          this.uploadJobs.push(makeUploadJob(++this.uploadSeq, file.name))
          const job = this.uploadJobs[this.uploadJobs.length - 1]
          this.announce(uploadAnnouncementText(job))
          this.refreshAttachState()

          const ext = '.' + (file.name.split('.').pop() || '').toLowerCase()
          if (!UPLOAD_EXTENSIONS.includes(ext)) {
            const reason = UPLOAD_WRONG_TYPE.replace('%ext', ext)
            this.setUploadStatus(job, 'failed', reason)
            return
          }
          if (file.size > MAX_UPLOAD_SIZE) {
            this.setUploadStatus(job, 'failed', uploadTooLargeMessage(file))
            return
          }

          try {
            const body = new FormData()
            body.append('file', file)
            body.append('csrfmiddlewaretoken', this.csrfToken())
            const res = await fetch(this.base + 'uploads/create/', {
              method: 'POST',
              body,
            })
            const data = await res.json().catch(() => null)
            if (isTermsRefusal(res.status, data?.code)) {
              termsStepShow(this.threadId)
              return
            }
            if (!res.ok) {
              const reason = uploadFailureMessage(file, res, data)
              this.setUploadStatus(job, 'failed', reason)
              return
            }
            this.uploads.unshift(decorateUpload(data.upload, true))
            job.uploadId = data.upload.id
            this.setUploadStatus(job, 'done')
          } catch (err) {
            this.setUploadStatus(job, 'failed', UPLOAD_FAILED)
          } finally {
            this.refreshAttachState()
          }
        })
      )
    },

    // Toggle a card's selection — the upload id rides on the element.
    toggleUpload(e) {
      this.disarmUploadDelete()
      const id = e.currentTarget.dataset.uploadId
      const upload = this.uploads.find((u) => u.id === id)
      if (!upload) return
      upload.selected = !upload.selected
      upload.cardClass = uploadCardClass(upload.selected)
      this.refreshAttachState()
    },

    // Permanent delete: first click arms the button, second click commits.
    deleteUpload(e) {
      const id = e.currentTarget.dataset.uploadId
      const upload = this.uploads.find((u) => u.id === id)
      if (!upload) return
      if (!upload.deleteArmed) {
        this.disarmUploadDelete()
        upload.deleteArmed = true
        upload.deleteIdle = false
        upload.deleteClass = uploadDeleteClass(true)
        upload.deleteTitle = DELETE_ARMED_TITLE
        return
      }
      this.confirmUploadDelete(upload)
    },

    disarmUploadDelete() {
      this.uploads.forEach((u) => {
        if (u.deleteArmed) {
          u.deleteArmed = false
          u.deleteIdle = true
          u.deleteClass = uploadDeleteClass(false)
          u.deleteTitle = DELETE_TITLE
        }
      })
    },

    async confirmUploadDelete(upload) {
      try {
        const body = new FormData()
        body.append('csrfmiddlewaretoken', this.csrfToken())
        const res = await fetch(
          this.base + 'uploads/' + upload.id + '/delete/',
          { method: 'POST', body }
        )
        if (!res.ok) throw new Error('Request failed: ' + res.status)
        this.uploads = this.uploads.filter((u) => u.id !== upload.id)
        this.uploadJobs = this.uploadJobs.filter(
          (j) => j.uploadId !== upload.id
        )
        this.setAttachments(this.attachments.filter((a) => a.id !== upload.id))
        this.refreshAttachState()
      } catch (e) {
        console.error('Failed to delete upload:', e)
        this.disarmUploadDelete()
      }
    },

    // Commit the selection to the composer as chips. With nothing typed and
    // no turn in flight, the files go out on their own right away.
    confirmAttach() {
      this.setAttachments(
        this.uploads.filter((u) => u.selected).map((u) => ({ ...u }))
      )
      if (this.hasAttachments && !this.input.trim() && this.send()) {
        // The reply returns focus to the composer, as after a typed send,
        // so the closing dialog must not pin it to the Attach button.
        this.attachTrigger = null
      }
      this.closeAttach()
    },

    // Remove a composer chip — the upload id rides on the button.
    removeAttachment(e) {
      const id = e.currentTarget.dataset.uploadId
      this.setAttachments(this.attachments.filter((a) => a.id !== id))
    },

    clearAttachments() {
      this.setAttachments([])
    },

    // Replace the composer chips; the send button follows them.
    setAttachments(attachments) {
      this.attachments = attachments
      this.hasAttachments = attachments.length > 0
      this.refreshSendState()
    },

    csrfToken() {
      const input = document.querySelector('[name=csrfmiddlewaretoken]')
      return input ? input.value : ''
    },

    scrollToBottom() {
      this.$nextTick(() => {
        const el = this.$refs.messagesArea
        if (el) el.scrollTop = el.scrollHeight
      })
    },
  }))

  // Superuser-only token/cost readout for the active thread. Rendered only for
  // superusers (so non-superusers never instantiate it or hit the endpoint).
  // Assumes it lives inside a chatApp component — it reads the thread id from
  // the parent and refreshes when the thread changes or a turn finishes.
  Alpine.data('chatUsage', () => ({
    totalTokens: '0',
    totalCost: '$0.00',
    app: null,

    init() {
      this.app = Alpine.$data(this.$root.closest('[x-data="chatApp"]'))
      this.$watch('app.threadId', () => this.refresh())
      this.$watch('app.streaming', (streaming) => {
        if (!streaming) this.refresh()
      })
      this.refresh()
    },

    async refresh() {
      const threadId = this.app && this.app.threadId
      if (!threadId) {
        this.totalTokens = '0'
        this.totalCost = '$0.00'
        return
      }
      try {
        const res = await fetch(
          this.app.base + 'threads/' + threadId + '/usage/',
          { headers: { Accept: 'application/json' } }
        )
        if (!res.ok) return
        const data = await res.json()
        this.totalTokens = (data.total_tokens || 0).toLocaleString()
        this.totalCost = '$' + (data.total_cost || 0).toFixed(4)
      } catch (e) {
        console.error('Failed to load chat usage:', e)
      }
    },
  }))

  // The ReviewFacts tool card: the human-only confirm step. UI flips are
  // imperative DOM updates, not x-bind/x-show: bindings evaluated while x-html
  // inserts the card leak into the hosting x-html effect, so the first
  // reactive write re-renders and resets the card (CSP build 3.14.9).
  Alpine.data('factReviewCard', () => ({
    names: [],
    confirmUrl: '',
    asOf: '',
    busy: false,
    done: false,

    init() {
      this.names = (this.$root.dataset.names || '').split(',').filter(Boolean)
      this.confirmUrl = this.$root.dataset.confirmUrl
      this.asOf = this.$root.dataset.asOf || ''
      this.armLaunch()
      if (this.$root.dataset.allReviewed === 'true') this.markConfirmed()
    },

    // Token in the form body: the X-CSRFToken header is stripped on QA.
    // as_of is when the card read its answers; the endpoint confirms only
    // rows unchanged since, so a value this card never showed stays pending.
    // The response's `pending` list, not its count, decides the outcome: a
    // short count also happens when an earlier card already confirmed rows.
    async confirmFacts() {
      if (this.busy || this.done || this.names.length === 0) return
      this.busy = true
      this.showNote('error-note', false)
      this.showNote('stale-note', false)
      try {
        const body = new FormData()
        body.append('csrfmiddlewaretoken', this.csrfToken())
        body.append('as_of', this.asOf)
        for (const key of ['court', 'topic', 'role']) {
          body.append(key, this.$root.dataset[key] || '')
        }
        for (const name of this.names) body.append('names', name)
        const res = await fetch(this.confirmUrl, { method: 'POST', body })
        if (res.status === 409) {
          this.showNote('stale-note', true)
          return
        }
        if (!res.ok) throw new Error('confirm failed: ' + res.status)
        const { pending } = await res.json()
        if (Array.isArray(pending) && pending.length > 0) {
          this.showNote('stale-note', true)
        } else {
          this.markConfirmed()
        }
      } catch (e) {
        console.error('Failed to confirm facts:', e)
        this.showNote('error-note', true)
      } finally {
        this.busy = false
      }
    },

    markConfirmed() {
      this.done = true
      const confirm = this.$root.querySelector('[data-role=confirm]')
      if (confirm) confirm.disabled = true
      this.showNote('confirmed-note', true)
      this.showNote('error-note', false)
      this.showNote('stale-note', false)
      this.showAll('badge-pending', false)
      this.showAll('badge-confirmed', true)
      this.showAll('evidence', false)
    },

    showAll(role, show) {
      for (const el of this.$root.querySelectorAll(
        '[data-role=' + role + ']'
      )) {
        el.hidden = !show
      }
    },

    showNote(role, show) {
      const note = this.$root.querySelector('[data-role=' + role + ']')
      if (note) note.hidden = !show
    },

    // The launch form's token input is created here, already filled: an empty
    // one in the message flow would shadow the page's token for every caller.
    armLaunch() {
      const form = this.$root.querySelector('form')
      if (!form) return
      const token = this.csrfToken()
      let input = form.querySelector('input[name=csrfmiddlewaretoken]')
      if (!input) {
        input = document.createElement('input')
        input.type = 'hidden'
        input.name = 'csrfmiddlewaretoken'
        form.appendChild(input)
      }
      input.value = token
    },

    // Skips empty inputs: this card's own input precedes the page's in DOM order.
    csrfToken() {
      for (const input of document.querySelectorAll(
        '[name=csrfmiddlewaretoken]'
      )) {
        if (input.value) return input.value
      }
      return ''
    },
  }))
})
