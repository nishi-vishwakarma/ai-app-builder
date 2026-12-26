import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { api } from '../api.js'
import { ErrorNote, Note } from '../components/ui.jsx'
import { Icon } from '../components/icons.jsx'

const EXAMPLES = [
  ['check', 'To-do list', 'A to-do list web app where I can add, complete, edit and delete tasks, filter by done and not done, and my tasks are saved, with tests'],
  ['layers', 'Book library', 'A book library web app: add books with title, author and year, list them and search by author, with tests'],
  ['chart', 'Expense tracker', 'An expense tracker web app: add expenses with amount, category and date, and see the total per category, highest first, with tests'],
]

export function BuildBox({ big = false }) {
  const [idea, setIdea] = useState('')
  const [more, setMore] = useState(false)
  const [name, setName] = useState('')
  const [ask, setAsk] = useState(false)
  const [privateAI, setPrivateAI] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const navigate = useNavigate()
  const [limits, setLimits] = useState(null) // builds left today, project slots left
  useEffect(() => { api('/api/users/usage').then((u) => setLimits(u.limits)).catch(() => {}) }, [])
  const length = idea.trim().length
  const ready = length >= 15
  const builds = limits?.generations_today
  const projects = limits?.projects
  const blocked = builds?.limit && builds.remaining <= 0 ? `You've used today's ${builds.limit} builds. You can build again after ${nextReset()}.`
    : projects?.limit && projects.remaining <= 0 ? `You have ${projects.limit} projects, the most allowed. Delete one to build a new app.` : null
  const submit = async (e) => {
    e.preventDefault()
    setBusy(true); setError(null)
    try {
      const body = { prompt: idea.trim(), clarification_mode: ask ? 'ask' : 'assume', local_only: privateAI }
      if (name.trim()) body.name = name.trim()
      const out = await api('/api/projects/generate', { method: 'POST', body })
      navigate(`/projects/${out.project.id}`, { state: { jobId: out.job_id, kind: 'build' } })
    } catch (err) {
      setError(err); setBusy(false)
      api('/api/users/usage').then((u) => setLimits(u.limits)).catch(() => {})
    }
  }
  return (
    <form onSubmit={submit} className={big ? 'build-box big' : 'build-box'}>
      <label htmlFor="idea" className="sr-only">Describe your app</label>
      <div className="textarea-wrap">
        <textarea id="idea" value={idea} onChange={(e) => setIdea(e.target.value)} required minLength={15} maxLength={4000}
          onKeyDown={(e) => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && ready) submit(e) }}
          placeholder="Describe the app in your own words. For example: a to-do list where I can add tasks and mark them done…" />
        <span className={`char-count ${ready ? 'ok' : ''}`} aria-hidden="true">{ready ? 'Ready' : `${length}/15`}</span>
      </div>
      {!ready && <p className="muted small hint-line">Write at least 15 characters{length ? ` (${15 - length} more)` : ''} so the AI knows what to build.</p>}
      <div className="examples">
        <span className="muted small">Try</span>
        {EXAMPLES.map(([icon, label, text]) => (
          <button type="button" key={label} className={`pill ${idea === text ? 'on' : ''}`} onClick={() => setIdea(text)}>
            <Icon name={icon} size={13} />{label}</button>))}
      </div>
      {more && (
        <div className="options reveal">
          <div className="field">
            <label htmlFor="pname">Project name <span className="muted">(optional)</span></label>
            <input id="pname" type="text" value={name} onChange={(e) => setName(e.target.value)} maxLength={120} placeholder="The AI names it if you leave this empty" />
          </div>
          <label className="check"><input type="checkbox" checked={ask} onChange={(e) => setAsk(e.target.checked)} />
            <span>Ask me questions first if something important is unclear</span></label>
          <label className="check"><input type="checkbox" checked={privateAI} onChange={(e) => setPrivateAI(e.target.checked)} />
            <span>Private: use on-device AI only (slower; needs Ollama or a similar AI app on your computer)</span></label>
        </div>
      )}
      {blocked && <Note kind="info">{blocked} What you typed is kept.</Note>}
      {!blocked && <ErrorNote error={error} />}
      <div className="row between form-foot">
        <button type="button" className="link" onClick={() => setMore(!more)} aria-expanded={more}>
          <Icon name="chevron" size={14} className={`chev ${more ? 'open' : ''}`} />{more ? 'Fewer options' : 'More options'}</button>
        <div className="row">
          {builds?.limit && !blocked && <span className="muted small">{builds.remaining} of {builds.limit} builds left today</span>}
          <span className="muted small hide-mobile"><kbd>Ctrl</kbd><kbd>↵</kbd></span>
          <button className="accent big" disabled={busy || !ready || Boolean(blocked)} title={blocked || (!ready ? 'Write at least 15 characters' : undefined)}>{busy ? <><span className="spinner dark" /> Starting…</> : 'Build my app →'}</button>
        </div>
      </div>
    </form>
  )
}

// Daily limits restart at midnight UTC: show when that is on this person's clock.
function nextReset() {
  const now = new Date()
  const reset = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate() + 1))
  const sameDay = reset.toDateString() === now.toDateString()
  return reset.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }) + (sameDay ? ' today' : ' tomorrow')
}

export default function Build() {
  return (
    <div className="narrow">
      <span className="eyebrow"><span className="eyebrow-dot" />New app</span>
      <h1>Build a new app</h1>
      <p className="lead">Describe what you need. The AI plans it, writes the code and tests, and checks the result. It usually takes a few minutes.</p>
      <div className="composer"><BuildBox big /></div>
      <div className="how">
        <div style={{ '--i': 0 }}><span>1</span><strong>Describe</strong><p className="muted small">Say what the app should do, in plain words.</p></div>
        <div style={{ '--i': 1 }}><span>2</span><strong>Review</strong><p className="muted small">Read what was built and browse the code.</p></div>
        <div style={{ '--i': 2 }}><span>3</span><strong>Test &amp; improve</strong><p className="muted small">Run the checks, ask for changes, undo anything.</p></div>
      </div>
    </div>
  )
}
