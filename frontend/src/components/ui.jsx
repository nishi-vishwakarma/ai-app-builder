import { useEffect, useRef, useState } from 'react'
import { api, streamJob } from '../api.js'
import { clock, useElapsed } from './fx.jsx'
import { Icon, StatusIcon, toneOf } from './icons.jsx'

// Friendly step lists for long-running work; the current step follows the job's progress (0-100).
export const STEPS = {
  build: [[0, 'Understanding your idea'], [15, 'Designing the app'], [35, 'Writing the code'], [85, 'Checking the result']],
  import: [[0, 'Downloading the project'], [50, 'Reading the code'], [80, 'Writing a summary']],
  change: [[0, 'Reading the project'], [20, 'Planning the change'], [45, 'Writing the change'], [75, 'Double-checking it']],
  install: [[0, 'Preparing a safe test area'], [10, 'Downloading the libraries it needs']],
  test: [[0, 'Preparing a safe test area'], [10, 'Running the checks']],
  run: [[0, 'Preparing a safe area'], [8, 'Building the app (when it needs it)'], [10, 'Running the app']],
}

const TIPS = {
  build: ['Tip: you can rename the project once it is built.', 'Every app comes with its own tests, so you can check it in one click.',
    'Nothing is published: the code stays in this app until you download it.', 'After it is built, ask for changes in plain words.'],
  import: ['The original repository is never changed.', 'Private code only goes to a cloud AI if you allowed it.',
    'Next: ask a question about the code, or request a change.'],
  change: ['You will see every line before anything is changed.', 'Any change can be undone later from History.'],
}
// Follows a background job and shows it as a checklist. Calls onDone(finalJob) once.
export function Progress({ jobId, kind, title, onDone }) {
  const [progress, setProgress] = useState(0)
  const [job, setJob] = useState(null) // the server's view: queued (with its place in line), start time
  const [final, setFinal] = useState(null)
  const [error, setError] = useState(null)
  const doneRef = useRef(onDone)
  doneRef.current = onDone
  useEffect(() => {
    const controller = new AbortController()
    let finished = false
    const finish = (job) => { if (!finished) { finished = true; setFinal(job); doneRef.current?.(job) } }
    // The stream can end (server timeout) or drop (a network blip, a proxy closing a long connection) before the
    // job does: either way, keep asking the server until the job is over. A failed ask is tried again; only
    // a job that no longer exists, or many failures in a row, is shown as an error.
    const poll = async () => {
      let failures = 0
      while (!finished && !controller.signal.aborted) {
        try {
          const job = await api(`/api/jobs/${jobId}`)
          failures = 0
          if (job.progress != null) setProgress((p) => Math.max(p, job.progress))
          if (!['queued', 'running'].includes(job.status)) { finish(job); break }
        } catch (e) {
          if (controller.signal.aborted) return
          if (e.status === 404 || ++failures >= 30) { setError(e); return }
        }
        await new Promise((r) => setTimeout(r, 2000))
      }
    }
    streamJob(jobId, (type, data) => {
      if (type === 'progress' && data.progress != null) setProgress((p) => Math.max(p, data.progress))
      else if (type === 'end') { if (data.status === 'succeeded') setProgress(100); finish(data) }
    }, controller.signal)
      .catch((e) => { if (e.name === 'AbortError') throw e })
      .then(poll)
      .catch((e) => { if (e.name !== 'AbortError') setError(e) })
    return () => controller.abort()
  }, [jobId])
  // Waiting in line, and the real start time, come from the server (so coming back to the page keeps counting).
  useEffect(() => {
    let alive = true
    let timer
    const load = async () => {
      try {
        const j = await api(`/api/jobs/${jobId}`)
        if (!alive) return
        setJob(j)
        if (j.progress != null) setProgress((p) => Math.max(p, j.progress))
        if (!['queued', 'running'].includes(j.status)) return
      } catch { /* try again */ }
      if (alive) timer = setTimeout(load, 3000)
    }
    load()
    return () => { alive = false; clearTimeout(timer) }
  }, [jobId])
  const steps = STEPS[kind] || STEPS.change
  const current = steps.reduce((idx, [at], i) => (progress >= at ? i : idx), 0)
  const done = final?.status === 'succeeded'
  const waiting = !final && job?.status === 'queued'
  const elapsed = useElapsed(!final && Boolean(job), job?.started_at || job?.created_at)
  const tips = TIPS[kind] || []
  const tip = tips.length ? tips[Math.floor(elapsed / 6) % tips.length] : null
  return (
    <div className={`card progress-card ${final ? (done ? 'is-done' : 'is-stopped') : 'is-running'}`}>
      <div className="progress-head">
        <div className="orb" aria-hidden="true">{done ? <Icon name="check" size={18} strokeWidth={2.4} /> : final ? <Icon name="x" size={18} strokeWidth={2.4} /> : <span className="orb-spin" />}</div>
        <div className="min0 grow">
          <h3>{title}</h3>
          <span className="muted small">{final ? (done ? 'Finished' : 'Stopped')
            : waiting ? `Waiting for another job to finish${job.queue_position ? (job.queue_position === 1 ? ' (next in line)' : ` (number ${job.queue_position} in line)`) : ''}`
              : `${steps[current][1]}…`} · {clock(elapsed)}</span>
        </div>
        <span className="pct" aria-label={`${Math.round(progress)} percent`}>{Math.round(progress)}%</span>
        {!final && <button className="ghost small" onClick={() => api(`/api/jobs/${jobId}/cancel`, { method: 'POST' }).catch(() => {})}>Stop</button>}
      </div>
      <div className="bar live"><div style={{ width: `${Math.max(progress, 4)}%` }} /></div>
      <ul className="steps">
        {steps.map(([, label], i) => {
          const ranCheck = final && ['test', 'run'].includes(kind) && ['failed', 'timeout'].includes(final.status) // the result card explains it
          const state = done || ranCheck || i < current ? 'done' : final ? (i === current ? 'stopped' : 'todo') : i === current && !waiting ? 'now' : 'todo'
          return <li key={label} className={state}><span className="dot">{state === 'done' ? <Icon name="check" size={11} strokeWidth={3} /> : state === 'stopped' ? '!' : i + 1}</span>{label}</li>
        })}
      </ul>
      {!final && tip && <p key={tip} className="tip muted small"><Icon name="bulb" size={14} />{tip}</p>}
      {final && final.status !== 'succeeded' && !(['test', 'run'].includes(kind) && final.status !== 'cancelled') && (
        <Note kind="bad">{final.status === 'cancelled' ? 'Stopped.' : friendly(final.error) || 'Something went wrong.'}</Note>
      )}
      <ErrorNote error={error} />
    </div>
  )
}

// Turns backend error text into something a non-technical reader can act on.
export function friendly(text) {
  if (!text) return ''
  const t = String(text)
  if (/did not give a usable answer within/i.test(t)) return t
  if (/All AI providers failed|No AI provider is currently usable|quota|rate limit|429/i.test(t)) return 'The AI services are busy or out of free requests right now. Please try again in a few minutes.'
  if (/valid structured output/i.test(t)) return 'The AI answered in a form the app could not read. Trying again usually works.'
  if (/^Request failed \(HTTP 5\d\d\)$/.test(t)) return 'The server is busy or restarting. Please try again in a minute.'
  if (/Install the dependencies first|requires.*install/i.test(t)) return 'The project needs its libraries first. Click "Run tests" to set them up.'
  if (/already running|busy|in progress/i.test(t)) return 'Something is already running for this project. Wait for it to finish.'
  return t.replace(/\((?:GET|POST|PUT|PATCH|DELETE) [^)]*\)/g, '').replace(/(?:see )?(?:GET|POST|PUT|PATCH|DELETE) \/api\S*/g, '').trim()
}

export function Note({ kind = 'info', children }) {
  return <div className={`note ${kind}`}>{children}</div>
}

export function ErrorNote({ error }) {
  if (!error) return null
  return <Note kind="bad">{friendly(error.message || String(error))}</Note>
}

export function Spinner({ label }) {
  return <div className="spinner-row"><span className="spinner" />{label}</div>
}

export function Details({ summary = 'Show details', children }) {
  return <details className="details"><summary>{summary}</summary>{children}</details>
}

export function DiffView({ diff }) {
  if (!diff) return null
  return (
    <div className="diff">
      {diff.split('\n').filter((l) => !/^(diff |index |--- |\+\+\+ )/.test(l)).map((line, i) => {
        const cls = line.startsWith('@@') ? 'hunk' : line.startsWith('+') ? 'add' : line.startsWith('-') ? 'del' : ''
        return <div key={i} className={cls}>{line.startsWith('@@') ? '⋯' : line || ' '}</div>
      })}
    </div>
  )
}

export function CodeBrowser({ projectId, refreshKey }) {
  const [files, setFiles] = useState([])
  const [open, setOpen] = useState({})
  const [selected, setSelected] = useState(null)
  const [content, setContent] = useState(null)
  const [error, setError] = useState(null)
  const viewerRef = useRef(null)
  useEffect(() => { api(`/api/projects/${projectId}/files`).then(setFiles).catch(setError) }, [projectId, refreshKey])
  const show = async (path) => {
    setSelected(path); setContent(null); setError(null)
    try { setContent(await api(`/api/projects/${projectId}/files/content?path=${encodeURIComponent(path)}`)) } catch (e) { setError(e) }
    // On a phone the file opens below the list: bring it into view.
    if (window.matchMedia?.('(max-width: 640px)').matches) {
      requestAnimationFrame(() => viewerRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' }))
    }
  }
  const rows = []
  const dirs = new Set()
  files.forEach((f) => { const p = f.path.split('/'); for (let i = 1; i < p.length; i++) dirs.add(p.slice(0, i).join('/')) })
  const walk = (prefix) => {
    const depth = prefix ? prefix.split('/').length : 0
    const inside = (p) => p.split('/').length === depth + 1 && (prefix ? p.startsWith(prefix + '/') : true)
    ;[...dirs].filter(inside).sort().forEach((d) => { rows.push({ dir: true, path: d, depth }); if (open[d]) walk(d) })
    files.filter((f) => inside(f.path)).forEach((f) => rows.push({ dir: false, path: f.path, depth }))
  }
  walk('')
  return (
    <div className="code-browser">
      <div className="tree">
        {rows.map((r) => (
          <div key={r.path} className={selected === r.path ? 'sel' : ''} style={{ paddingLeft: 12 + r.depth * 16 }}
            onClick={() => (r.dir ? setOpen({ ...open, [r.path]: !open[r.path] }) : show(r.path))}>
            <span className="icon"><Icon name={r.dir ? (open[r.path] ? 'folderOpen' : 'folder') : 'file'} size={14} /></span>{r.path.split('/').pop()}
          </div>
        ))}
        {!files.length && <div className="muted pad">No files yet.</div>}
      </div>
      <div className="viewer" ref={viewerRef}>
        <ErrorNote error={error} />
        {content ? <><div className="viewer-title">{content.path}</div><pre className="code">{content.content}</pre></>
          : <div className="empty"><span className="hide-mobile">Choose a file on the left to read it.</span><span className="only-mobile">Choose a file above to read it.</span></div>}
      </div>
    </div>
  )
}

const STATUS = {
  ready: ['Ready', 'ok'], needs_input: ['Needs your answers', 'warn'], failed: ['Needs attention', 'bad'],
  validation_failed: ['Needs attention', 'bad'], cancelled: ['Stopped', 'bad'],
}
export function StatusChip({ status }) {
  const [label, cls] = STATUS[status] || ['Working…', 'run']
  return <span className={`chip ${cls}`}><StatusIcon tone={toneOf(status)} size={12} />{label}</span>
}
export const isBusy = (status) => !STATUS[status]

export const when = (iso) => {
  if (!iso) return ''
  const d = new Date(iso)
  const mins = Math.round((Date.now() - d) / 60000)
  if (mins < 1) return 'just now'
  if (mins < 60) return `${mins} min ago`
  if (mins < 60 * 24) return `${Math.round(mins / 60)} h ago`
  return d.toLocaleDateString()
}

// Plain text where `backticks` mark code, as AI-written text often does (rendered as text, never as HTML).
export function RichText({ text }) {
  return String(text ?? '').split(/(`[^`\n]+`)/).map((part, i) =>
    part.length > 2 && part.startsWith('`') && part.endsWith('`') ? <code key={i}>{part.slice(1, -1)}</code> : part)
}
