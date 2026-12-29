import { useEffect, useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { api } from '../api.js'
import { Details, DiffView, ErrorNote, Note, Progress, Spinner, friendly, when } from './ui.jsx'
import { TestResult } from './Testing.jsx'
import { useToast } from './feedback.jsx'
import { Icon } from './icons.jsx'
import { SendToGitHub } from './SendToGitHub.jsx'

const IDEAS = [
  'Add clear error messages when the input is invalid',
  'Add a new option to sort the results',
  'Write more tests for the edge cases',
]
const MOD_STATUS = {
  pending: ['Waiting for your review', 'warn'], applied: ['Applied', 'ok'], reverted: ['Undone', ''],
  rejected: ['Discarded', ''], failed: ["Didn't work", 'bad'], cancelled: ['Stopped', ''],
  drafting: ['Being prepared…', 'run'], applying: ['Applying…', 'run'],
}
const CONFIRM = {
  approve_deletions: 'I understand this change deletes files',
  approve_replacements: 'I understand this change rewrites most of a file',
  accept_validation_errors: 'Apply it even though the automatic check found problems',
}

export function ChangeTab({ projectId, onChanged, github = false, refreshKey }) {
  const location = useLocation()
  const [request, setRequest] = useState(() => (typeof location.state?.request === 'string' ? location.state.request.slice(0, 7900) : ''))
  const [work, setWork] = useState(null) // { job, mod }
  const [ready, setReady] = useState(false)
  const [error, setError] = useState(null)
  const [failed, setFailed] = useState(null) // the last request the AI could not prepare: { prompt, reason }
  // Coming back to this tab: pick up a change the AI is still preparing, or one waiting for review.
  useEffect(() => {
    let live = true
    api(`/api/projects/${projectId}/changes`).then((list) => {
      if (!live) return
      const open = list.find((m) => (m.approval_status === 'drafting' && m.job_id) || m.approval_status === 'pending')
      if (!open) {
        if (list[0]?.approval_status === 'failed') { // the newest request failed: say why here, not only in History
          setFailed({ prompt: list[0].prompt, reason: list[0].error })
          setRequest((r) => r || list[0].prompt.slice(0, 7900))
        }
        return
      }
      setWork((w) => w || { job: open.approval_status === 'drafting' ? open.job_id : null, mod: open.id })
      if (open.approval_status === 'pending') setReady(true)
      setRequest((r) => r || open.prompt.slice(0, 7900))
    }).catch(() => {})
    return () => { live = false }
  }, [projectId])
  const send = async (prompt) => {
    setError(null); setReady(false); setFailed(null)
    try {
      const out = await api(`/api/projects/${projectId}/modify`, { method: 'POST', body: { prompt: prompt.trim() } })
      setWork({ job: out.job_id, mod: out.modification.id })
    } catch (err) { setError(err) }
  }
  const submit = (e) => { e.preventDefault(); send(request) }
  const prepared = (job) => {
    if (job?.status === 'failed' || job?.status === 'cancelled') {
      setWork(null)
      setFailed({ prompt: request, reason: job.status === 'cancelled' ? 'It was stopped.' : job.error })
    } else setReady(true)
  }
  const busy = work && !ready
  return (
    <>
      <form className="card" onSubmit={submit}>
        <h2>What should change?</h2>
        <p className="muted">Describe it like you would to a developer. You'll see exactly what changes before anything is applied.</p>
        <textarea value={request} onChange={(e) => setRequest(e.target.value)} required minLength={15} disabled={busy}
          placeholder="For example: when someone enters a negative number, show a friendly error instead of crashing" />
        <div className="examples">
          <span className="muted">Ideas:</span>
          {IDEAS.map((x) => <button type="button" key={x} className="pill" onClick={() => setRequest(x)}>{x}</button>)}
        </div>
        <ErrorNote error={error} />
        <div className="row end"><button className="primary" disabled={busy || request.trim().length < 15}>Suggest the change →</button></div>
      </form>
      {failed && !work && (
        <Note kind="bad">
          <span>The AI couldn't prepare this change. {friendly(failed.reason || 'Something went wrong.')}</span>
          <button className="primary small" onClick={() => send(failed.prompt)}><Icon name="refresh" size={13} />Try again</button>
        </Note>
      )}
      {work?.job && <Progress key={work.job} jobId={work.job} kind="change" title="The AI is preparing your change" onDone={prepared} />}
      {work && ready && <Review projectId={projectId} modId={work.mod} onChanged={onChanged} onRetry={send} />}
      {github && <SendToGitHub projectId={projectId} refreshKey={refreshKey} />}
    </>
  )
}

// Shows a proposed change in plain words, with the code differences one click away; apply / discard / undo.
export function Review({ projectId, modId, onChanged, onRetry, compact = false }) {
  const [mod, setMod] = useState(null)
  const [confirmed, setConfirmed] = useState({})
  const [check, setCheck] = useState(null) // tests started after applying: { job, exec }
  const [checkDone, setCheckDone] = useState(false)
  const [note, setNote] = useState(null)
  const [restartHint, setRestartHint] = useState(false) // the running app still has the old version
  const navigate = useNavigate()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const toast = useToast()
  const load = () => api(`/api/projects/${projectId}/changes/${modId}`).then(setMod).catch(setError)
  useEffect(() => { load() }, [projectId, modId])

  const act = async (action) => {
    setBusy(true); setError(null); setNote(null); setRestartHint(false)
    try {
      const body = { modification_id: modId }
      if (action === 'apply') Object.assign(body, confirmed, { run_tests: true, allow_host_execution: true })
      const out = await api(`/api/projects/${projectId}/changes/${action}`, { method: 'POST', body })
      if (action === 'apply') {
        if (out.tests?.job_id) {
          const installFirst = /^Started: install /.test(out.tests.note || '')
          setCheck({ job: out.tests.job_id, exec: out.tests.execution_id, kind: installFirst ? 'install' : 'test' }); setCheckDone(false)
        }
        else if (/already running/i.test(out.tests?.error || '')) {
          setRestartHint(true)
        } else setNote('Open "Test it" to check the change with the project\'s tests.')
      }
      await load()
      onChanged?.()
      toast({ apply: 'Change applied', revert: 'Change undone', reject: 'Change discarded' }[action])
    } catch (e) { setError(e) } finally { setBusy(false) }
  }
  if (!mod) return error ? <ErrorNote error={error} /> : <Spinner label="Loading the change…" />
  const isFix = mod.options?.origin === 'debug'
  const pending = mod.approval_status === 'pending'
  const problems = pending ? (mod.validation?.errors || []) : []
  const retry = async () => { // discard this one and ask the AI for the change again
    setBusy(true); setError(null)
    try {
      await api(`/api/projects/${projectId}/changes/reject`, { method: 'POST', body: { modification_id: modId } })
      onRetry(mod.prompt)
    } catch (e) { setError(e); setBusy(false) }
  }
  const [label, cls] = MOD_STATUS[mod.approval_status] || [mod.approval_status, '']
  const needs = mod.requires || []
  return (
    <div className="card review">
      <div className="row between">
        <h2>{isFix ? 'Suggested fix' : 'Suggested change'}</h2>
        <span className={`chip ${cls}`}>{label}</span>
      </div>
      {!compact && <p className="muted">You asked: “{mod.prompt}”</p>}
      {mod.error && <Note kind="bad">The AI couldn't prepare this change. {mod.error}</Note>}
      {mod.summary && <p className="lead">{mod.summary}</p>}
      {mod.files.length > 0 && (
        <ul className="file-changes">
          {mod.files.map((f) => (
            <li key={f.path}>
              <div className="row">
                <span className={`file-icon ${f.action}`}><Icon name={f.action === 'create' ? 'plus' : f.action === 'delete' ? 'minus' : 'edit'} size={13} /></span>
                <strong>{f.path}</strong>
                <span className="muted small">{f.action === 'create' ? 'new file' : f.action === 'delete' ? 'removed' : `${f.additions} lines added, ${f.deletions} removed`}</span>
              </div>
              {/* the technical notes stay with the code; the summary above is in plain words */}
              <Details summary="Show the code changes">
                {f.description && <p className="muted small">{f.description}</p>}
                <DiffView diff={f.diff} />
              </Details>
            </li>
          ))}
        </ul>
      )}
      {problems.length > 0 && (
        <Note kind="bad">
          <div>
            <strong>The automatic check found {problems.length === 1 ? 'a problem' : `${problems.length} problems`} the AI couldn't fix:</strong>
            <ul className="check-problems">
              {problems.slice(0, 5).map((p, i) => <li key={i}>{p.file ? `${p.file}: ` : ''}{p.message}</li>)}
            </ul>
            {onRetry ? 'You can ask the AI to try again, or apply it anyway and fix it later.' : 'You can discard it, or apply it anyway and fix it later.'}
          </div>
          {onRetry && <button className="primary small" disabled={busy} onClick={retry}><Icon name="refresh" size={13} />Try again</button>}
        </Note>
      )}
      {pending && mod.warnings?.length > 0 && (
        <ul className="muted small check-problems">{mod.warnings.map((w, i) => <li key={i}>{w}</li>)}</ul>
      )}
      {pending && (
        <div className="decide">
          {needs.map((r) => (
            <label key={r} className="check"><input type="checkbox" checked={!!confirmed[r]}
              onChange={(e) => setConfirmed({ ...confirmed, [r]: e.target.checked })} />{CONFIRM[r] || r}</label>
          ))}
          <div className="row">
            <button className="accent" disabled={busy || needs.some((r) => !confirmed[r])} onClick={() => act('apply')}>
              {isFix ? 'Apply the fix and re-check' : 'Apply this change'}</button>
            <button className="ghost" disabled={busy} onClick={() => act('reject')}>Discard</button>
          </div>
          <p className="muted small">Your project keeps a restore point, so you can undo this at any time.</p>
        </div>
      )}
      {mod.approval_status === 'applied' && (
        <div className="row between applied">
          <span><Icon name="check" size={14} /> Applied {when(mod.applied_at)}.</span>
          <button className="ghost" disabled={busy} onClick={() => act('revert')}>Undo this change</button>
        </div>
      )}
      {mod.approval_status === 'reverted' && <p className="muted">This change was undone {when(mod.reverted_at)}.</p>}
      {note && <Note>{note}</Note>}
      {restartHint && (
        <Note kind="info">
          <span>Your app is still running the version from before this change.</span>{' '}
          <button className="primary small" onClick={() => navigate(`/projects/${projectId}`, { state: { restart: true } })}>
            <Icon name="refresh" size={13} />Restart the app</button>
        </Note>
      )}
      {check && <Progress key={check.job} jobId={check.job} kind={check.kind}
        title={check.kind === 'install' ? 'Setting up the project again (its libraries changed)' : 'Checking the change with the tests'}
        onDone={(job) => {
          const next = job?.result?.next_job_id
          if (check.kind === 'install' && next) setCheck({ job: next, exec: job.result.next_execution_id, kind: 'test' })
          else if (check.kind === 'install') { setNote(job?.result?.next_error || (job?.status === 'succeeded' ? null : 'The project could not be set up again; see "Test it".')); setCheck(null) }
          else setCheckDone(true)
        }} />}
      {check && check.kind === 'test' && checkDone && <TestResult projectId={projectId} executionId={check.exec} />}
      <ErrorNote error={error} />
    </div>
  )
}

export function HistoryTab({ projectId, onChanged, github = false, refreshKey }) {
  const [mods, setMods] = useState(null)
  const [runs, setRuns] = useState([])
  const [open, setOpen] = useState(null)
  const [error, setError] = useState(null)
  const load = () => {
    api(`/api/projects/${projectId}/changes`).then(setMods).catch(setError)
    api(`/api/projects/${projectId}/logs?limit=30`).then((all) => setRuns(all.filter((x) => x.kind === 'test'))).catch(() => {})
  }
  useEffect(load, [projectId])
  if (!mods) return error ? <ErrorNote error={error} /> : <Spinner label="Loading…" />
  const events = [
    ...mods.map((m) => ({ type: 'change', at: m.created_at, item: m })),
    ...runs.map((r) => ({ type: 'test', at: r.created_at, item: r })),
  ].sort((a, b) => (a.at < b.at ? 1 : -1))
  return (
    <>
    {github && <SendToGitHub projectId={projectId} refreshKey={refreshKey} />}
    <div className="card">
      <h2>History</h2>
      {events.length === 0 && <p className="muted">No changes or test runs yet.</p>}
      <ul className="timeline">
        {events.map(({ type, item }) => {
          const key = `${type}-${item.id}`
          if (type === 'change') {
            const [label, cls] = MOD_STATUS[item.approval_status] || [item.approval_status, '']
            const fix = item.options?.origin === 'debug'
            return (
              <li key={key}>
                <button className="row between plain" onClick={() => setOpen(open === key ? null : key)}>
                  <span><span className="t-icon"><Icon name={fix ? 'wrench' : 'edit'} size={14} /></span>{fix ? 'AI fix: ' : ''}{item.prompt.length > 110 ? `${item.prompt.slice(0, 110)}…` : item.prompt}</span>
                  <span className="row"><span className={`chip ${cls}`}>{label}</span><span className="muted small">{when(item.created_at)}</span></span>
                </button>
                {open === key && <Review projectId={projectId} modId={item.id} compact onChanged={() => { load(); onChanged?.() }} />}
              </li>
            )
          }
          const s = item.details?.results?.summary
          const passed = item.status === 'succeeded'
          return (
            <li key={key}>
              <button className="row between plain" onClick={() => setOpen(open === key ? null : key)}>
                <span><span className={`t-icon ${passed ? 'ok' : 'bad'}`}><Icon name={passed ? 'check' : 'x'} size={14} /></span>Test run{s ? `: ${s.passed} of ${s.total} checks passed` : passed ? ': passed' : ': did not pass'}</span>
                <span className="muted small">{when(item.created_at)}</span>
              </button>
              {open === key && <TestResult projectId={projectId} executionId={item.id} />}
            </li>
          )
        })}
      </ul>
    </div>
    </>
  )
}
