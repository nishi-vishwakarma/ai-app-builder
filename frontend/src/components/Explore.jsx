import { useEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import { api } from '../api.js'
import { ErrorNote, Note, Progress, Spinner } from './ui.jsx'
import { Icon } from './icons.jsx'
import { clock, useElapsed } from './fx.jsx'
import { AppBlocker, blockerFrom, stopOther } from './AppBlocker.jsx'

// How long a web app started from here keeps running (the server stops it after this).
export const EXPLORE_SECONDS = 30 * 60
// The opened app runs as a separate, unknown site: it can't see this app's sign-in.
const SANDBOX = 'allow-scripts allow-forms allow-popups allow-modals allow-downloads'

// Which part of the project runs, whether its libraries must be set up first, and what to send to start it.
function plan(info, env) {
  const comp = env.components.find((c) => info.web_app && c.path === info.web_app.component && c.stack === info.web_app.stack) || env.components[0]
  const needsInstall = Boolean(comp && comp.install_required_for.includes('run') && (!comp.installed || comp.installed.backend !== env.backend.selected))
  // Pressing Start is the go-ahead to run it; without Docker the restricted runner's limits still apply.
  const target = comp ? { component: comp.path, stack: comp.stack, allow_host_execution: true } : null
  return { comp, needsInstall, target }
}

// "Try your app" on the Overview: open it (static site), start it and open it (web app), or run it with your own
// input (command-line app). Nothing here changes the project's files.
export function ExploreApp({ projectId }) {
  const [info, setInfo] = useState(null)
  const [env, setEnv] = useState(null)
  const [status, setStatus] = useState(null)
  const [error, setError] = useState(null)
  const [open, setOpen] = useState(null) // the link shown in the frame
  const [flow, setFlow] = useState(null) // { job, kind: 'install' | 'run', exec, next, web }
  const [args, setArgs] = useState('')
  const [command, setCommand] = useState(null)
  const [restarting, setRestarting] = useState(false)
  const [phase, setPhase] = useState('') // the run job's latest step, e.g. "Building the app"
  const [runJob, setRunJob] = useState(null) // the server's record of the run job (its real start time)
  const [blocker, setBlocker] = useState(null) // another app of yours holds the app slot: { project_name, ... }
  const location = useLocation()
  const navigate = useNavigate()
  const wantRestart = useRef(Boolean(location.state?.restart)) // "Restart the app" after applying a change

  const refreshStatus = () => api(`/api/projects/${projectId}/status`).then((s) => { setStatus(s); return s })
  useEffect(() => {
    Promise.all([
      api(`/api/projects/${projectId}/preview`).then(setInfo),
      api(`/api/projects/${projectId}/environment`).then(setEnv),
      refreshStatus().then((s) => {
        if (s.preview_url && s.listening) setOpen(s.preview_url)
        // Coming back while this app is starting or being set up: follow that job again instead of calling it
        // "something else".
        const a = s.active
        if (a?.kind === 'run' && a.job_id && s.preview_url) setFlow({ job: a.job_id, kind: 'run', exec: a.id, web: true })
        else if (a?.kind === 'install' && a.job_id) setFlow({ job: a.job_id, kind: 'install', exec: a.id, next: null })
      }),
    ]).catch(setError)
  }, [projectId])

  // While a web app starts or runs, follow it: open it once it answers, close the frame when it stops.
  const webRunning = flow?.web && flow.kind === 'run' && !flow.done
  const startElapsed = useElapsed(Boolean(webRunning && !status?.listening), runJob?.started_at || runJob?.created_at)
  const live = status?.active?.kind === 'run' && status.preview_url
  // While something else runs for this project (e.g. tests), keep checking, so Start comes back by itself.
  const othersActive = Boolean(status?.active) && !(flow && !flow.done) && !(status?.active?.kind === 'run' && status.preview_url)
  useEffect(() => {
    if (!othersActive) return undefined
    const t = setInterval(() => refreshStatus().catch(() => {}), 3000)
    return () => clearInterval(t)
  }, [othersActive, projectId])
  useEffect(() => {
    if (!webRunning && !live) return undefined
    const t = setInterval(() => refreshStatus().then((s) => {
      if (s.preview_url && s.listening) setOpen((cur) => cur || s.preview_url)
      if (!s.active) setOpen((cur) => (cur && info?.static_url === cur ? cur : null))
    }).catch(() => {}), 1500)
    return () => clearInterval(t)
  }, [webRunning, live, projectId])

  if (!info || !env) return error ? <ErrorNote error={error} /> : <div className="card"><Spinner label="Getting your app ready to open…" /></div>

  const { comp, needsInstall, target } = plan(info, env)
  const cli = (comp?.commands || []).filter((c) => c.kind === 'run' && !c.server)
  const busy = flow && !flow.done
  const otherRun = status?.active && !(flow && flow.exec === status.active.id) && !live
  const stopOtherAndStart = async () => {
    const b = blocker
    setBlocker(null); setError(null); setRestarting(true)
    try {
      await stopOther(b)
      await startWeb()
    } finally { setRestarting(false) }
  }

  const run = async (body, web, to = target) => {
    setError(null); setBlocker(null)
    try {
      const out = await api(`/api/projects/${projectId}/run`, { method: 'POST', body: { ...to, ...body } })
      setRunJob(null); setPhase('')
      setFlow({ job: out.job_id, kind: 'run', exec: out.execution.id, web })
      if (web) refreshStatus()
    } catch (e) {
      const b = blockerFrom(e, projectId)
      if (b) setBlocker(b)
      else setError(e)
    }
  }
  const start = async (body, web, p = { needsInstall, target }) => {
    setError(null)
    if (p.needsInstall) {
      setBlocker(null)
      try {
        // The server starts the app itself when the setup is done, so leaving this page doesn't stop it.
        const thenRun = { command: body.command, args: body.args || [], preview: Boolean(body.preview), timeout_seconds: body.timeout_seconds }
        const out = await api(`/api/projects/${projectId}/install`, { method: 'POST', body: { ...p.target, approve: true, then_run: thenRun } })
        setFlow({ job: out.job_id, kind: 'install', exec: out.execution.id, next: { body, web } })
      } catch (e) {
        const b = blockerFrom(e, projectId)
        if (b) setBlocker(b)
        else setError(e)
      }
      return
    }
    run(body, web, p.target)
  }
  const startWeb = () => start({ command: info.web_app.command, preview: true, timeout_seconds: EXPLORE_SECONDS }, true)
  const startCli = () => {
    const cmd = cli.find((c) => c.key === command) || cli[0]
    const list = args.trim() ? args.trim().match(/"[^"]*"|\S+/g).map((a) => a.replace(/^"|"$/g, '')) : []
    start({ command: cmd.key, args: cmd.accepts_args ? list : [] }, false)
  }
  const finished = async (job) => {
    const f = flow
    if (!f || job.id !== f.job) return // an earlier run ending (e.g. the one a restart stopped)
    if (f.kind === 'install') {
      if (job.status !== 'succeeded') {
        setFlow(null)
        setError(new Error(job.status === 'cancelled' ? 'Setup was stopped.' : `The app's libraries could not be set up. ${job.error || ''}`))
        return
      }
      setEnv(await api(`/api/projects/${projectId}/environment`))
      setFlow(null)
      const r = job.result || {}
      const web = f.next ? f.next.web : Boolean(info.web_app)
      if (r.next_job_id) { // the server started the app after the setup: follow it
        setRunJob(null); setPhase('')
        setFlow({ job: r.next_job_id, kind: 'run', exec: r.next_execution_id, web })
        if (web) refreshStatus()
      } else if (r.next_error) {
        const b = blockerFrom({ details: r.next_details }, projectId)
        if (b) setBlocker(b)
        else setError(new Error(r.next_error))
        refreshStatus()
      } else if (f.next) run(f.next.body, f.next.web)
      else refreshStatus()
      return
    }
    setFlow({ ...f, done: true })
    if (f.web) { setOpen(null); refreshStatus() }
  }
  const stop = async () => {
    const id = status?.active?.id || flow?.exec
    if (id) await api(`/api/projects/${projectId}/executions/${id}/stop`, { method: 'POST' }).catch(() => {})
    setOpen(null)
    refreshStatus()
  }
  // Stop, wait until it has really stopped, read the project again (a change may need new libraries), start.
  const restart = async () => {
    setRestarting(true); setError(null)
    try {
      const id = status?.active?.kind === 'run' ? status.active.id : flow?.kind === 'run' && !flow.done ? flow.exec : null
      if (id) await api(`/api/projects/${projectId}/executions/${id}/stop`, { method: 'POST' }).catch(() => {})
      setOpen(null); setFlow(null)
      for (let i = 0; i < 60; i++) {
        const s = await refreshStatus()
        if (!s.active) break
        await new Promise((r) => setTimeout(r, 750))
      }
      const [freshInfo, freshEnv] = await Promise.all([api(`/api/projects/${projectId}/preview`), api(`/api/projects/${projectId}/environment`)])
      setInfo(freshInfo); setEnv(freshEnv)
      const p = plan(freshInfo, freshEnv)
      if (!freshInfo.web_app) throw new Error('This app can no longer be started from here after the change. Open "Test it" or ask the AI to fix it.')
      await start({ command: freshInfo.web_app.command, preview: true, timeout_seconds: EXPLORE_SECONDS }, true, p)
    } catch (e) { setError(e) } finally { setRestarting(false) }
  }
  if (wantRestart.current && status && !busy && !restarting) {
    wantRestart.current = false
    navigate(location.pathname, { replace: true, state: null })
    setTimeout(() => { if (info.web_app) restart() }, 0)
  }

  return (
    <div className="card explore">
      <div className="explore-head">
        <div>
          <h2>Try your app</h2>
          <p className="muted">
            {info.static_url ? 'Open it and click around. This only shows the app; nothing is changed.'
              : info.web_app ? `Start it and use it like a visitor would. It keeps running for ${EXPLORE_SECONDS / 60} minutes, or until you stop it.`
                : cli.length ? 'This is a command-line app: it answers in text. Give it some input and see what it prints.'
                  : 'This project has nothing that can be opened or run here yet.'}
            {needsInstall && !open && (info.web_app || cli.length > 0) && ' The first time, the libraries it needs are downloaded (about 1–2 minutes).'}
          </p>
        </div>
        <div className="row">
          {info.static_url && !open && <button className="accent big" onClick={() => setOpen(info.static_url)}><Icon name="play" size={13} />Open the app</button>}
          {info.web_app && !open && !webRunning && !live && (
            <button className="accent big" disabled={busy || otherRun} onClick={startWeb}><Icon name="play" size={13} />Start the app</button>
          )}
          {open && <a className="button" href={open} target="_blank" rel="noreferrer">Open in a new tab <Icon name="external" size={12} /></a>}
          {(live || webRunning) && <button className="ghost" disabled={restarting} onClick={restart} title="Stop it and start it again, with your latest changes"><Icon name="refresh" size={13} />{restarting ? 'Restarting…' : 'Restart'}</button>}
          {(live || webRunning) && <button className="ghost" disabled={restarting} onClick={stop}>Stop the app</button>}
          {open && info.static_url && <button className="ghost" onClick={() => setOpen(null)}>Close</button>}
        </div>
      </div>
      {restarting && !webRunning && <Note kind="info">Restarting your app…</Note>}
      <AppBlocker blocker={blocker} onStopAndStart={stopOtherAndStart} />
      {otherRun && !busy && !restarting && <Note kind="info">Something else is working on this project right now (see the bar at the top of the page). Stop it there, or try again when it finishes.</Note>}
      <ErrorNote error={error} />

      {flow?.kind === 'install' && !flow.done && <Progress key={flow.job} jobId={flow.job} kind="install" title="Getting the app ready" onDone={finished} />}
      {flow?.kind === 'run' && flow.web && !flow.done && (
        <>
          {!open && (
            <Note kind="info">{status?.listening ? 'Your app is up. Opening it…'
              : (status?.active?.phase === 'building' || /^Building/.test(phase)) ? `Building your app before it starts… ${clock(startElapsed)}. This can take a few minutes.`
                : `Starting your app… ${clock(startElapsed)}. On the free server this can take a minute or two.`}</Note>
          )}
          <WatchRun jobId={flow.job} onDone={finished} onJob={(j) => { setPhase(j.message || ''); setRunJob(j) }} />
        </>
      )}
      {flow?.kind === 'run' && flow.web && flow.done && !open && <RunEnded projectId={projectId} executionId={flow.exec} />}

      {open && <AppFrame url={open} />}
      {open && !info.static_url && (live || webRunning) && (status?.active?.job_id || flow?.job) && (
        <AskToFixRunning projectId={projectId} jobId={status?.active?.job_id || flow?.job} />
      )}

      {!info.static_url && !info.web_app && cli.length > 0 && (
        <>
          <div className="row">
            {cli.length > 1 && (
              <select value={command || cli[0].key} onChange={(e) => setCommand(e.target.value)} style={{ maxWidth: 280 }}>
                {cli.map((c) => <option key={c.key} value={c.key}>{c.label.replace(/^python |^node /, 'Run ')}</option>)}
              </select>
            )}
            {(cli.find((c) => c.key === command) || cli[0]).accepts_args && (
              <input type="text" value={args} onChange={(e) => setArgs(e.target.value)} placeholder='Optional: extra words to give it, e.g. --help' style={{ maxWidth: 360 }} />
            )}
            <button className="primary" disabled={busy || otherRun} onClick={startCli}><Icon name="play" size={13} />Run it</button>
          </div>
          {flow?.kind === 'run' && !flow.web && !flow.done && <Progress key={flow.job} jobId={flow.job} kind="run" title="Running the app" onDone={finished} />}
          {flow?.kind === 'run' && !flow.web && flow.done && <RunEnded projectId={projectId} executionId={flow.exec} cli />}
        </>
      )}
      {!info.static_url && !info.web_app && !cli.length && (
        <p className="muted small">You can still read the code, or <Link to={`/projects/${projectId}/change`}>ask for a change</Link>.</p>
      )}
    </div>
  )
}

// While the app runs: if a page shows an error, hand the AI what the app printed (the error is in there).
function AskToFixRunning({ projectId, jobId }) {
  const navigate = useNavigate()
  const [busy, setBusy] = useState(false)
  const ask = async () => {
    setBusy(true)
    let printed = ''
    try {
      const events = await api(`/api/jobs/${jobId}/logs`)
      printed = events.map((e) => e.message).join('\n').slice(-3500)
    } catch { /* still ask, without the output */ }
    navigate(`/projects/${projectId}/change`, { state: { request:
      'When I use the running app, something goes wrong (for example a page shows "Internal Server Error" or does not load). '
      + 'Find the cause in what the app printed below and fix it, so every page works. Use the current API of each '
      + 'library (the newest versions are installed). The same mistake is often repeated in other files: fix it '
      + 'everywhere in the project, not only where the error points.\n\nWhat the app printed (last lines):\n' + (printed || '(nothing yet)') } })
  }
  return (
    <div className="row">
      <span className="muted small">Something not working, like an error page?</span>
      <button className="ghost small" disabled={busy} onClick={ask}><Icon name="edit" size={13} />{busy ? 'One moment…' : 'Ask the AI to fix it'}</button>
    </div>
  )
}

// The app, in a frame that keeps it apart from this app.
export function AppFrame({ url }) {
  const ref = useRef(null)
  return (
    <div className="app-frame">
      <div className="app-frame-bar">
        <span className="dots"><i /><i /><i /></span>
        <span className="app-frame-url">Your app</span>
        <button className="ghost small" title="Reload" onClick={() => { if (ref.current) ref.current.src = url }}><Icon name="refresh" size={13} /></button>
      </div>
      <iframe ref={ref} title="Your app" src={url} sandbox={SANDBOX} />
    </div>
  )
}

// Follows a long run quietly (the frame is the progress here); tells the parent when it ends.
function WatchRun({ jobId, onDone, onJob }) {
  const done = useRef(onDone)
  done.current = onDone
  const seen = useRef(onJob)
  seen.current = onJob
  useEffect(() => {
    let stop = false
    const tick = async () => {
      while (!stop) {
        try {
          const job = await api(`/api/jobs/${jobId}`)
          seen.current?.(job)
          if (!['queued', 'running'].includes(job.status)) { done.current(job); return }
        } catch { /* try again */ }
        await new Promise((r) => setTimeout(r, 2000))
      }
    }
    tick()
    return () => { stop = true }
  }, [jobId])
  return null
}

function RunEnded({ projectId, executionId, cli = false }) {
  const [e, setE] = useState(null)
  const navigate = useNavigate()
  useEffect(() => { api(`/api/projects/${projectId}/executions/${executionId}`).then(setE).catch(() => {}) }, [projectId, executionId])
  if (!e) return null
  if (e.details?.out_of_memory) { // not a mistake in the code: the server is too small for this project
    return <Note kind="bad">This project needs more memory than this server has, so it was stopped before the server
      ran out of memory. Nothing else was affected. It needs a larger server to build and run.</Note>
  }
  const output = ((e.output || '') + (e.error ? `\n${e.error}` : '')).trim()
  const failed = !['cancelled', 'timeout', 'succeeded'].includes(e.status)
  // Turn the crash into a change request; the fix is shown for review before anything is applied.
  const askToFix = () => navigate(`/projects/${projectId}/change`, { state: { request:
    (e.details?.build_failed ? 'Building the app fails with the error below (it runs "npm run build" before starting). ' : '')
    + `When I ${cli ? 'run' : 'start'} the app, it stops with the error below. Find the cause and fix it so the app ${cli ? 'runs' : 'starts'} `
    + 'without errors. If a package is missing from the dependency file, add it there. If the same mistake appears in '
    + 'other files, fix it there too.\n\nWhat it printed (last lines):\n'
    + output.slice(-3000) } })
  const fixButton = failed && output && (
    <div className="row"><button className="primary" onClick={askToFix}><Icon name="edit" size={13} />Ask the AI to fix this</button>
      <span className="muted small">You'll see the fix before anything changes.</span></div>
  )
  if (cli) {
    return (
      <>
        <p className="muted small">{e.details?.build_failed ? 'The app could not be built. The build printed:' : e.status === 'succeeded' ? 'It printed:' : e.status === 'timeout' ? 'It was stopped after the time limit. It printed:' : 'It stopped with an error:'}</p>
        <pre className="terminal">{output || '(nothing)'}</pre>
        {fixButton}
      </>
    )
  }
  return (
    <Note kind={failed ? 'bad' : 'info'}>
      {e.status === 'cancelled' ? 'The app was stopped.' : e.status === 'timeout' ? 'The app was stopped after its time limit.'
        : !failed ? 'The app finished.' : e.details?.build_failed ? 'The app could not be built, so it was not started. This is what the build printed:'
          : 'The app stopped with an error. This is what it printed:'}
      {failed && output && <pre className="terminal">{output.slice(-3000)}</pre>}
      {fixButton}
    </Note>
  )
}
