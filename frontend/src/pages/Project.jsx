import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, NavLink, useLocation, useNavigate, useParams } from 'react-router-dom'
import { api, download } from '../api.js'
import { CodeBrowser, ErrorNote, Note, Progress, RichText, Spinner, StatusChip, isBusy } from '../components/ui.jsx'
import { ChangeTab, HistoryTab } from '../components/Changes.jsx'
import { TestTab } from '../components/Testing.jsx'
import { ExploreApp } from '../components/Explore.jsx'
import { QualityNotes } from '../components/QualityNotes.jsx'
import { BusyBanner } from '../components/Busy.jsx'
import { ReadmeCard } from '../components/Markdown.jsx'
import { Modal, useToast } from '../components/feedback.jsx'
import { Cover } from '../components/fx.jsx'
import { Icon } from '../components/icons.jsx'
import { SlidingIndicator } from '../components/motion.jsx'

function TabBar({ id, tab }) {
  const ref = useRef(null)
  return (
    <nav className="tabs" aria-label="Project sections" ref={ref}>
      {TABS.map(([key, label, icon, short]) => (
        <NavLink key={key} to={`/projects/${id}/${key}`} className={tab === key ? 'active' : ''} aria-label={label}>
          <Icon name={icon} size={14} /><span className="tab-long">{label}</span><span className="tab-short" aria-hidden="true">{short}</span>
        </NavLink>
      ))}
      <SlidingIndicator activeSelector="a.active" watch={tab} className="tab-slider" />
    </nav>
  )
}

const TABS = [['overview', 'Overview', 'overview', 'Overview'], ['code', 'Code', 'code', 'Code'], ['change', 'Make a change', 'edit', 'Change'], ['test', 'Test it', 'play', 'Test'], ['history', 'History', 'history', 'History']]
const JOB_KIND = { generation: 'build', github_connect: 'import', github_analysis: 'import' }

export default function Project() {
  const { id, tab = 'overview' } = useParams()
  const location = useLocation()
  const navigate = useNavigate()
  const toast = useToast()
  const [project, setProject] = useState(null)
  const [job, setJob] = useState(location.state?.jobId ? { id: location.state.jobId, kind: location.state.kind } : null)
  const [refresh, setRefresh] = useState(0)
  const [dialog, setDialog] = useState(null) // 'rename' | 'delete'
  const [error, setError] = useState(null)

  const load = useCallback(() => api(`/api/projects/${id}`).then(setProject).catch(setError), [id])
  useEffect(() => { load() }, [load, refresh])

  // Opened while it is still being built or imported (e.g. after a page reload): follow that job.
  useEffect(() => {
    if (!project || job || !isBusy(project.status) || !project.active_job_id) return
    api(`/api/jobs/${project.active_job_id}`).then((j) => {
      if (JOB_KIND[j.job_type]) setJob({ id: j.id, kind: JOB_KIND[j.job_type] })
    }).catch(() => {})
  }, [project, job])
  // Still busy but no job to follow (e.g. it just finished): check again shortly.
  useEffect(() => {
    if (!project || job || !isBusy(project.status)) return undefined
    const t = setTimeout(load, 3000)
    return () => clearTimeout(t)
  }, [project, job, load])

  if (!project) {
    if (error?.status === 404) return <div className="card narrow center-text"><h2>Project not found</h2><p className="muted">It may have been deleted.</p><Link className="button primary" to="/app">Back to your projects</Link></div>
    return error ? <ErrorNote error={error} /> : <Spinner label="Loading…" />
  }
  const preparing = job && (job.kind === 'build' || job.kind === 'import')
  const title = job?.kind === 'import' ? 'Opening the project' : 'Building your app'
  const save = async () => {
    try { await download(`/api/projects/${id}/download`, 'project.zip'); toast('Download started') } catch (e) { toast(e.message, 'bad') }
  }
  return (
    <>
      <nav className="crumbs" aria-label="Breadcrumb"><Link to="/app">Projects</Link><Icon name="chevron" size={12} /><span className="truncate">{project.name}</span></nav>
      <div className="project-head">
        <Cover project={project} size="lg" />
        <div className="min0 grow">
          <div className="kind">{project.project_type === 'github' ? <><Icon name="branch" size={12} /> Imported from GitHub</> : <><Icon name="blocks" size={12} /> Built with AI</>}</div>
          <h1 className="title-line">{project.name}</h1>
        </div>
        <div className="row">
          <StatusChip status={project.status} />
          {!preparing && (
            <>
              <button className="small" onClick={() => setDialog('rename')}><Icon name="edit" size={14} />Rename</button>
              <button className="small" onClick={save}><Icon name="download" size={14} />Download</button>
              <button className="small danger-text" onClick={() => setDialog('delete')}><Icon name="trash" size={14} />Delete</button>
            </>
          )}
        </div>
      </div>

      {preparing ? (
        <Progress key={job.id} jobId={job.id} kind={job.kind} title={title}
          onDone={(j) => { if (j?.status === 'succeeded') toast(job.kind === 'import' ? 'Project ready' : 'Your app is ready'); setJob(null); navigate(location.pathname, { replace: true, state: null }); setRefresh((r) => r + 1) }} />
      ) : (
        <>
          <BusyBanner projectId={id} />
          <TabBar id={id} tab={tab} />
          {tab === 'overview' && <Overview project={project} onJob={setJob} />}
          {tab === 'code' && <div className="card flush"><CodeBrowser projectId={id} refreshKey={refresh} /></div>}
          {tab === 'change' && <ChangeTab projectId={id} github={project.project_type === 'github'} refreshKey={refresh} onChanged={() => setRefresh((r) => r + 1)} />}
          {tab === 'test' && <TestTab projectId={id} />}
          {tab === 'history' && <HistoryTab projectId={id} github={project.project_type === 'github'} refreshKey={refresh} onChanged={() => setRefresh((r) => r + 1)} />}
        </>
      )}
      {dialog === 'rename' && <RenameDialog project={project} onClose={() => setDialog(null)}
        onDone={(p) => { setProject({ ...project, ...p }); setDialog(null); toast('Renamed') }} />}
      {dialog === 'delete' && <DeleteDialog project={project} onClose={() => setDialog(null)}
        onDone={() => { toast(`"${project.name}" was deleted`); navigate('/app') }} />}
    </>
  )
}

export function RenameDialog({ project, onClose, onDone }) {
  const [name, setName] = useState(project.name)
  const [error, setError] = useState(null)
  const submit = async (e) => {
    e.preventDefault()
    try { onDone(await api(`/api/projects/${project.id}`, { method: 'PATCH', body: { name } })) } catch (err) { setError(err) }
  }
  return (
    <Modal title="Rename project" onClose={onClose}>
      <form onSubmit={submit}>
        <label htmlFor="rename">Name</label>
        <input id="rename" type="text" value={name} onChange={(e) => setName(e.target.value)} maxLength={120} required />
        <ErrorNote error={error} />
        <div className="row end"><button type="button" className="ghost" onClick={onClose}>Cancel</button>
          <button className="primary" disabled={!name.trim() || name.trim() === project.name}>Save</button></div>
      </form>
    </Modal>
  )
}

export function DeleteDialog({ project, onClose, onDone }) {
  const [typed, setTyped] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const remove = async (e) => {
    e.preventDefault()
    setBusy(true); setError(null)
    try {
      await api(`/api/projects/${project.id}?confirm=${encodeURIComponent(project.name)}`, { method: 'DELETE' })
      onDone()
    } catch (err) { setError(err); setBusy(false) }
  }
  return (
    <Modal title="Delete this project?" onClose={onClose}>
      <form onSubmit={remove}>
        <p>This permanently removes <strong>{project.name}</strong> and its files from this app.
          {project.project_type === 'github' && ' The original project on GitHub is not affected.'}</p>
        <label htmlFor="confirm-name">Type the project name to confirm</label>
        <input id="confirm-name" type="text" value={typed} onChange={(e) => setTyped(e.target.value)} placeholder={project.name} autoComplete="off" />
        <ErrorNote error={error} />
        <div className="row end"><button type="button" className="ghost" onClick={onClose}>Cancel</button>
          <button className="danger" disabled={busy || typed !== project.name}>{busy ? 'Deleting…' : 'Delete project'}</button></div>
      </form>
    </Modal>
  )
}

export function Overview({ project, onJob }) {
  const [info, setInfo] = useState(null)
  const [error, setError] = useState(null)
  const isGit = project.project_type === 'github'
  useEffect(() => {
    api(isGit ? `/api/github/${project.id}/summary` : `/api/projects/${project.id}/generation`).then(setInfo).catch(setError)
  }, [project.id, project.status, isGit])
  const explore = project.status === 'ready' && <ExploreApp projectId={project.id} />
  if (error) return <>{explore}<ErrorNote error={error} /></>
  if (!info) return <Spinner label="Loading…" />
  return isGit ? <>{explore}<RepoOverview summary={info} project={project} onJob={onJob} /><ReadmeCard projectId={project.id} refreshKey={project.updated_at} title="Its README" /></>
    : <>{explore}<AppOverview project={project} gen={info} onJob={onJob} /></>
}

function AppOverview({ project, gen, onJob }) {
  const req = gen.requirements || {}
  const stack = gen.technology_stack || {}
  const retry = async () => onJob({ id: (await api(`/api/projects/${project.id}/generate/retry`, { method: 'POST' })).job_id, kind: 'build' })
  const builtWith = [stack.language, stack.backend, stack.frontend, stack.database, stack.testing, ...(stack.other || [])].filter(Boolean)
  return (
    <>
      {project.status === 'needs_input' && <Questions project={project} gen={gen} onJob={onJob} />}
      {['failed', 'validation_failed', 'cancelled'].includes(project.status) && (
        <Note kind="bad">The build didn't finish{gen.error ? `: ${gen.error}` : '.'}{' '}
          <button className="primary small" onClick={retry}>Try again</button></Note>
      )}
      <div className="grid-main">
        <div className="card">
          <h2>About this app</h2>
          <p className="lead"><RichText text={req.summary || project.description || gen.prompt} /></p>
          {req.functional_requirements?.length > 0 && (
            <>
              <h3>{project.status === 'ready' ? 'What it can do' : 'Planned features'}</h3>
              <FeatureList ready={project.status === 'ready'} planned={req.functional_requirements} checked={gen.features} />
            </>
          )}
          {project.status !== 'needs_input' && <Choices questions={gen.questions} />}
        </div>
        <div className="card">
          <h3>At a glance</h3>
          <dl className="facts">
            <dt>Files</dt><dd>{(gen.files || []).length}</dd>
            {builtWith.length > 0 && <><dt>Built with</dt><dd>{builtWith.map((b) => <span key={b} className="pill static">{b}</span>)}</dd></>}
            <dt>Quality check</dt><dd>{gen.validation?.status === 'passed' ? 'Passed' : gen.validation?.status === 'failed' ? 'Problems found' : gen.validation ? 'Passed with warnings' : '-'}</dd>
          </dl>
          <QualityNotes validation={gen.validation} />
          {project.status === 'ready' && (
            <div className="stack">
              <Link className="button primary" to={`/projects/${project.id}/test`}><Icon name="play" size={13} />Test it</Link>
              <Link className="button" to={`/projects/${project.id}/change`}>Ask for a change</Link>
            </div>
          )}
        </div>
      </div>
      {project.status === 'ready' && <ReadmeCard projectId={project.id} refreshKey={project.updated_at} />}
      <p className="muted small">Your request: “{gen.prompt}”</p>
    </>
  )
}

// A feature gets a tick only when the code for it was found (the AI points at it, the app checks it is there).
export function FeatureList({ ready, planned, checked }) {
  const text = (r) => (typeof r === 'string' ? r : r.description || r.title)
  if (!ready) {
    return <>
      <p className="muted small">The build hasn't finished, so these are what was planned, not what works yet.</p>
      <ul className="ticks planned">{planned.map((r, i) => <li key={i}><RichText text={text(r)} /></li>)}</ul>
    </>
  }
  if (!checked) {
    return <>
      <p className="muted small">These were planned. The code hasn't been checked for them, so open the app to see what works.</p>
      <ul className="ticks planned">{planned.map((r, i) => <li key={i}><RichText text={text(r)} /></li>)}</ul>
    </>
  }
  const missing = checked.filter((f) => !f.confirmed).length
  return <>
    {missing > 0 && <p className="muted small">{missing === checked.length ? 'The check found the code for none of these.' : `The check couldn't find the code for ${missing === 1 ? 'one of these' : `${missing} of these`}.`} Ask for a change to add {missing === 1 ? 'it' : 'them'}.</p>}
    <ul className="ticks">{checked.map((f, i) => (
      <li key={i} className={f.confirmed ? '' : 'unconfirmed'}>
        <RichText text={f.text} />{!f.confirmed && <span className="muted small"> (not found in the code)</span>}
      </li>
    ))}</ul>
  </>
}

// What the AI decided by itself because the request didn't say (e.g. a short or vague request).
export function Choices({ questions }) {
  const made = (questions || []).filter((q) => !q.answer && q.assumed_default)
  if (made.length === 0) return null
  return (
    <>
      <h3>Choices the AI made for you</h3>
      <p className="muted small">Your request didn't say, so the AI decided these. Ask for a change if you want something different.</p>
      <ul className="choices-made">
        {made.map((q) => <li key={q.index}><span className="muted">{q.question}</span> <strong>{q.assumed_default}</strong></li>)}
      </ul>
    </>
  )
}

function Questions({ project, gen, onJob }) {
  const open = (gen.questions || []).filter((q) => !q.answer)
  const [answers, setAnswers] = useState({})
  const [error, setError] = useState(null)
  const submit = async () => {
    try {
      const body = { answers: open.map((q) => ({ index: q.index, answer: answers[q.index] || q.assumed_default })) }
      onJob({ id: (await api(`/api/projects/${project.id}/generate/clarify`, { method: 'POST', body })).job_id, kind: 'build' })
    } catch (e) { setError(e) }
  }
  return (
    <div className="card highlight">
      <h2>A few quick questions</h2>
      <p className="muted">Answer what you can; anything left empty uses the suggested answer.</p>
      {open.map((q) => (
        <div key={q.index} className="field">
          <label>{q.question}</label>
          <input type="text" placeholder={q.assumed_default} value={answers[q.index] || ''}
            onChange={(e) => setAnswers({ ...answers, [q.index]: e.target.value })} />
        </div>
      ))}
      <ErrorNote error={error} />
      <button className="primary" onClick={submit}>Continue building →</button>
    </div>
  )
}

function RepoOverview({ summary, project, onJob }) {
  const projectId = project.id
  const [retryError, setRetryError] = useState(null)
  const a = summary.analysis || {}
  const ai = typeof summary.ai_summary === 'object' && summary.ai_summary ? summary.ai_summary : null
  const repo = summary.repository || {}
  const langs = Object.keys(a.stats?.by_language || {})
  const list = (x) => (Array.isArray(x) ? x : x ? [x] : [])
  const ready = project.status === 'ready'
  const importFailed = ['failed', 'cancelled'].includes(project.status) && !repo.cloned_at
  const tryAgain = async () => {
    try { onJob({ id: (await api(`/api/github/${projectId}/retry`, { method: 'POST' })).job_id, kind: 'import' }) } catch (e) { setRetryError(e) }
  }
  return (
    <>
    {importFailed && (
      <Note kind="bad">The import didn't finish{repo.last_error ? `: ${repo.last_error}` : '.'}{' '}
        <button className="primary small" onClick={tryAgain}>Try again</button>
        <span className="muted small"> A failed import doesn't count toward your project limit.</span></Note>
    )}
    <ErrorNote error={retryError} />
    <div className="grid-main">
      <div className="card">
        <h2>What this project is</h2>
        <p className="lead"><RichText text={ai?.purpose || repo.description || 'A summary is not available yet.'} /></p>
        {ai?.architecture && <p>{ai.architecture}</p>}
        {list(ai?.main_components).length > 0 && (
          <>
            <h3>Main parts</h3>
            <ul className="parts">{list(ai.main_components).map((c, i) => (
              <li key={i}>{typeof c === 'string' ? c : <><strong>{c.name}</strong><span className="muted"> — {c.description}</span></>}</li>))}</ul>
          </>
        )}
        {list(ai?.notable_points).length > 0 && (
          <><h3>Worth knowing</h3><ul className="ticks">{list(ai.notable_points).map((n, i) => <li key={i}>{n}</li>)}</ul></>
        )}
      </div>
      <div className="card">
        <h3>At a glance</h3>
        <dl className="facts">
          <dt>Files</dt><dd>{a.stats?.files ?? '-'}</dd>
          {langs.length > 0 && <><dt>Language</dt><dd>{langs.map((l) => <span key={l} className="pill static">{l}</span>)}</dd></>}
          {(a.frameworks || []).length > 0 && <><dt>Uses</dt><dd>{a.frameworks.map((f) => <span key={f.name || f} className="pill static">{f.name || f}</span>)}</dd></>}
          {repo.url && <><dt>Source</dt><dd><a href={repo.url} target="_blank" rel="noreferrer">GitHub <Icon name="external" size={12} /></a></dd></>}
        </dl>
        {ready ? (
          <div className="stack">
            <Link className="button primary" to={`/projects/${projectId}/change`}>Ask for a change →</Link>
            <Link className="button" to={`/projects/${projectId}/test`}>Run its tests</Link>
          </div>
        ) : (
          <div className="stack">
            <button className="primary" disabled title="The project has to be imported first">Ask for a change →</button>
            <button disabled title="The project has to be imported first">Run its tests</button>
            <p className="muted small">These work once the project has been imported.</p>
          </div>
        )}
      </div>
    </div>
    </>
  )
}
