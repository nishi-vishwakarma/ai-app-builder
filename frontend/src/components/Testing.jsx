import { useEffect, useState } from 'react'
import { api } from '../api.js'
import { Details, ErrorNote, Note, Progress, Spinner, when } from './ui.jsx'
import { Review } from './Changes.jsx'
import { Donut } from './fx.jsx'
import { Icon } from './icons.jsx'
import { Burst } from './motion.jsx'
import { AppBlocker, blockerFrom, stopOther } from './AppBlocker.jsx'
import { AppFrame, EXPLORE_SECONDS } from './Explore.jsx'

const pretty = (name) => String(name || '').split('::').pop().replace(/^test_/, '').replace(/_/g, ' ')

export function TestTab({ projectId }) {
  const [env, setEnv] = useState(null)
  const [last, setLast] = useState(null)
  const [flow, setFlow] = useState(null) // { job, kind, exec, next }
  const [error, setError] = useState(null)
  const [blocker, setBlocker] = useState(null) // another app of yours is running: { project_name, ..., retry }

  const load = (refresh = false) => Promise.all([
    api(`/api/projects/${projectId}/environment${refresh ? '?refresh=true' : ''}`).then(setEnv),
    api(`/api/projects/${projectId}/status`).then((s) => { if (s.latest?.test) setLast((cur) => cur ?? s.latest.test.id) }),
  ]).catch(setError)
  useEffect(() => { load() }, [projectId])

  if (!env) return error ? <ErrorNote error={error} /> : <Spinner label="Looking at the project…" />
  const comp = env.components[0]
  if (!comp) return <div className="card"><p className="muted">This project has nothing that can be run or tested automatically (only Python and JavaScript projects are supported).</p></div>
  const target = { component: comp.path, stack: comp.stack, allow_host_execution: true } // pressing the button is the go-ahead; the restricted runner's limits still apply
  const needsInstall = (kind) => comp.install_required_for.includes(kind)
    && (!comp.installed || comp.installed.backend !== env.backend.selected)
  const hasTests = comp.commands.some((c) => c.kind === 'test')
  const runCommands = comp.commands.filter((c) => c.kind === 'run')

  // Same check as the Overview: if another of your apps is running, say so with a button to stop it.
  const refused = (e, retry) => {
    const b = blockerFrom(e, projectId)
    if (b) setBlocker({ ...b, retry })
    else setError(e)
  }
  const start = async (kind, body = {}) => {
    setError(null); setBlocker(null)
    try {
      if (needsInstall(kind)) {
        // Like the Overview, ask the server to start the app after the setup: it then checks straight away (not
        // after minutes of setup) that the app is allowed to start.
        const thenRun = kind === 'run' ? { then_run: { command: body.command, args: body.args || [], preview: Boolean(body.preview), timeout_seconds: body.timeout_seconds } } : {}
        const out = await api(`/api/projects/${projectId}/install`, { method: 'POST', body: { ...target, approve: true, ...thenRun } })
        setFlow({ job: out.job_id, kind: 'install', exec: out.execution.id, next: { kind, body } })
        return
      }
      const path = kind === 'test' ? 'test' : 'run'
      const out = await api(`/api/projects/${projectId}/${path}`, { method: 'POST', body: { ...target, ...(kind === 'test' ? { kind: 'test' } : {}), ...body } })
      setFlow({ job: out.job_id, kind, exec: out.execution.id })
    } catch (e) { refused(e, { kind, body }) }
  }
  const stopOtherAndStart = async () => {
    const b = blocker
    setBlocker(null)
    await stopOther(b)
    start(b.retry.kind, b.retry.body)
  }
  const finished = async (job) => {
    const f = flow
    if (f.kind === 'install') {
      if (job.status === 'succeeded') {
        await load(true)
        setFlow(null)
        const r = job.result || {}
        if (r.next_job_id) setFlow({ job: r.next_job_id, kind: 'run', exec: r.next_execution_id }) // the server started it
        else if (r.next_error) refused(Object.assign(new Error(r.next_error), { details: r.next_details }), f.next)
        // continue with what the user asked for, now that the libraries are there
        else setTimeout(() => startAfterInstall(f.next), 0)
      } else {
        setFlow(null)
        setError(new Error(job.status === 'cancelled' ? 'Setup was stopped.'
          : `The project's libraries could not be set up. ${job.error || ''}`))
      }
      return
    }
    if (f.kind === 'test') setLast(f.exec)
    setFlow({ ...f, done: true })
  }
  const startAfterInstall = async (next) => {
    try {
      const path = next.kind === 'test' ? 'test' : 'run'
      const out = await api(`/api/projects/${projectId}/${path}`, { method: 'POST', body: { ...target, ...(next.kind === 'test' ? { kind: 'test' } : {}), ...next.body } })
      setFlow({ job: out.job_id, kind: next.kind, exec: out.execution.id })
    } catch (e) { refused(e, next) }
  }
  const running = flow && !flow.done

  return (
    <>
      <div className="card">
        <h2>Check that everything works</h2>
        <p className="muted">Runs the project's own automatic checks in a safe, separate area, so nothing can affect your files.
          {needsInstall('test') && ' The first time, the libraries it needs are downloaded (about 1–2 minutes).'}</p>
        {hasTests ? (
          <button className="accent big" disabled={running} onClick={() => start('test')}><Icon name="play" size={13} />Run tests</button>
        ) : <p className="muted">This project doesn't include automatic tests.</p>}
        <ErrorNote error={error} />
      </div>

      {flow && (flow.kind === 'install' || flow.kind === 'test') && !flow.done && (
        <Progress key={flow.job} jobId={flow.job} kind={flow.kind}
          title={flow.kind === 'install' ? 'Setting up the project' : 'Running the checks'} onDone={finished} />
      )}
      {last && !running && <TestResult key={last} projectId={projectId} executionId={last} />}

      {runCommands.length > 0 && (
        <TryIt projectId={projectId} commands={runCommands} disabled={running}
          onStart={(body) => start('run', body)} flow={flow?.kind === 'run' ? flow : null} onDone={finished}
          blocker={<AppBlocker blocker={blocker} onStopAndStart={stopOtherAndStart} />} />
      )}
    </>
  )
}

function TryIt({ projectId, commands, disabled, onStart, flow, onDone, blocker }) {
  const [key, setKey] = useState(commands[0].key)
  const [args, setArgs] = useState('')
  const cmd = commands.find((c) => c.key === key) || commands[0]
  const [status, setStatus] = useState(null)
  useEffect(() => {
    if (!flow || flow.done || !cmd.server) return undefined
    const t = setInterval(() => api(`/api/projects/${projectId}/status`).then(setStatus).catch(() => {}), 2000)
    return () => clearInterval(t)
  }, [flow, cmd.server, projectId])
  const name = (c) => (c.server ? `Start the app (${c.label.split(' ')[1] || 'web'})` : c.label.replace(/^python |^node /, 'Run '))
  return (
    <div className="card">
      <h2>Try the app</h2>
      <div className="row">
        {commands.length > 1 && (
          <select value={key} onChange={(e) => setKey(e.target.value)} style={{ maxWidth: 320 }}>
            {commands.map((c) => <option key={c.key} value={c.key}>{name(c)}</option>)}
          </select>
        )}
        {cmd.accepts_args && !cmd.server && <input type="text" value={args} onChange={(e) => setArgs(e.target.value)} placeholder="Optional: extra words to give it, e.g. --help" style={{ maxWidth: 360 }} />}
        <button className="primary" disabled={disabled} onClick={() => onStart({ command: cmd.key, args: args.trim() && !cmd.server ? args.trim().match(/"[^"]*"|\S+/g).map((a) => a.replace(/^"|"$/g, '')) : [],
          // A web app opens inside this page, like on the Overview, and keeps running for the same time.
          ...(cmd.server ? { preview: true, timeout_seconds: EXPLORE_SECONDS } : {}) })}>
          <Icon name="play" size={13} />{commands.length > 1 ? 'Start' : name(cmd)}</button>
      </div>
      {blocker}
      {flow && !flow.done && cmd.server && status?.active?.kind === 'run' && (
        <Note kind={status.listening ? 'ok' : 'info'}>{status.listening ? 'Your app is running, shown below.' : 'Starting the app…'}{' '}
          <button className="ghost small" onClick={() => api(`/api/projects/${projectId}/executions/${flow.exec}/stop`, { method: 'POST' })}>Stop it</button></Note>
      )}
      {flow && !flow.done && cmd.server && status?.listening && status.preview_url && <AppFrame url={status.preview_url} />}
      {flow && !flow.done && <Progress key={flow.job} jobId={flow.job} kind="run" title="Running the app" onDone={onDone} />}
      {flow?.done && <RunOutput projectId={projectId} executionId={flow.exec} />}
    </div>
  )
}

function RunOutput({ projectId, executionId }) {
  const [e, setE] = useState(null)
  useEffect(() => { api(`/api/projects/${projectId}/executions/${executionId}`).then(setE).catch(() => {}) }, [projectId, executionId])
  if (!e) return null
  return (
    <>
      <p className="muted small">{e.details?.out_of_memory ? 'This project needs more memory than this server has. It was stopped before the server ran out of memory; nothing else was affected.'
        : e.details?.build_failed ? 'The app could not be built, so it was not started.'
          : e.status === 'succeeded' ? 'Finished.' : e.status === 'timeout' ? 'Stopped after the time limit.' : 'The app ended with an error.'}</p>
      <pre className="terminal">{(e.output || '') + (e.error ? `\n${e.error}` : '') || '(no output)'}</pre>
    </>
  )
}

// The outcome of one test run in plain words, with "Fix it with AI" when something failed.
export function TestResult({ projectId, executionId }) {
  const [e, setE] = useState(null)
  const [fix, setFix] = useState(null) // { job, mod, attempt, max }
  const [fixReady, setFixReady] = useState(false)
  const [error, setError] = useState(null)
  useEffect(() => { api(`/api/projects/${projectId}/executions/${executionId}`).then(setE).catch(setError) }, [projectId, executionId])
  if (!e) return error ? <ErrorNote error={error} /> : <Spinner label="Loading the results…" />
  const r = e.details?.results || {}
  const s = r.summary
  const ok = e.status === 'succeeded'
  const bad = s ? s.failed + s.errors : 0
  const headline = ok ? (s ? `All ${s.total} checks passed` : 'Everything worked')
    : e.status === 'timeout' ? 'The checks took too long and were stopped'
      : e.status === 'cancelled' ? 'The checks were stopped'
        : s && s.total ? `${bad} of ${s.total} checks failed` : 'The checks did not pass'
  const analysis = e.details?.analysis
  const codeFiles = (analysis?.files || []).map((f) => f.path).filter((p) => !/(^|\/)(tests?|__tests__|spec)\/|(^|\/)test_|[._](test|spec)\.[jt]sx?$/.test(p))
  const askFix = async () => {
    setError(null); setFixReady(false)
    try {
      const out = await api(`/api/projects/${projectId}/debug`, { method: 'POST', body: { execution_id: e.id } })
      setFix({ job: out.job_id, mod: out.modification.id, attempt: out.attempt, max: out.max_attempts })
    } catch (err) { setError(err) }
  }
  return (
    <div className={`card result ${ok ? 'pass' : 'fail'}`}>
      <div className="result-head">
        <span className="donut-wrap">
          <Donut passed={s ? s.passed : 0} total={s ? s.total : 0} ok={ok} />
          {ok && Date.now() - new Date(e.finished_at || e.created_at).getTime() < 60000 && <Burst />}
        </span>
        <div>
          <h2>{headline}</h2>
          <span className="muted small">{when(e.finished_at || e.created_at)}{e.duration_ms ? ` · took ${(e.duration_ms / 1000).toFixed(1)} s` : ''}</span>
        </div>
      </div>
      {s && s.total > 0 && (
        <div className="meter"><div className="pass" style={{ width: `${(s.passed / s.total) * 100}%` }} /><div className="fail" style={{ width: `${(bad / s.total) * 100}%` }} /></div>
      )}
      {r.failures?.length > 0 && (
        <ul className="failures">
          {r.failures.slice(0, 10).map((f, i) => (
            <li key={i}><strong>{pretty(f.test)}</strong>{f.message && <div className="muted small">{f.message.split('\n')[0].slice(0, 220)}</div>}</li>
          ))}
        </ul>
      )}
      {!ok && codeFiles.length > 0 && <p className="muted small">The problem seems to be in {codeFiles.slice(0, 3).join(', ')}.</p>}
      {!ok && !fix && ['failed', 'timeout'].includes(e.status) && (
        <button className="accent" onClick={askFix}><Icon name="wrench" size={14} />Fix it with AI</button>
      )}
      <ErrorNote error={error} />
      <Details summary="Show the technical output"><pre className="terminal">{(e.output || '') + (e.error ? `\n${e.error}` : '') || '(empty)'}</pre></Details>
      {fix && <Progress key={fix.job} jobId={fix.job} kind="change"
        title={`The AI is finding the cause${fix.max > 1 ? ` (attempt ${fix.attempt} of ${fix.max})` : ''}`} onDone={() => setFixReady(true)} />}
      {fix && fixReady && <Review projectId={projectId} modId={fix.mod} compact />}
    </div>
  )
}
