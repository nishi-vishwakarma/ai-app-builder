import { describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { ensureSession, getToken, isDemoSession } from '../api.js'
import { Progress, RichText, friendly } from '../components/ui.jsx'
import { ToastProvider } from '../components/feedback.jsx'
import Home from '../pages/Home.jsx'
import { BuildBox } from '../pages/Build.jsx'
import { DeleteDialog } from '../pages/Project.jsx'
import { TestResult, TestTab } from '../components/Testing.jsx'
import { ChangeTab, Review } from '../components/Changes.jsx'
import Settings, { Problems } from '../pages/Settings.jsx'
import { Choices, FeatureList, Overview } from '../pages/Project.jsx'
import { QualityNotes, plainIssue } from '../components/QualityNotes.jsx'
import { SendToGitHub, changeName } from '../components/SendToGitHub.jsx'
import { GitHubAccount, GitHubReturnNotice } from '../components/GitHubConnect.jsx'
import Login from '../pages/Login.jsx'
import { fakeApi } from './fakeApi.js'
import { chatBody, sendAnswer, THINKING_ROOM } from '../localBridge.js'

const wrap = (ui, path = '/') => render(
  <ToastProvider><MemoryRouter initialEntries={[path]}>
    <Routes><Route path="*" element={ui} /><Route path="/projects/:id" element={<p>project page</p>} /></Routes>
  </MemoryRouter></ToastProvider>,
)
const PROJECTS = [
  { id: 1, name: 'expressjs/cors', project_type: 'github', status: 'ready', description: null, repository_url: 'https://github.com/expressjs/cors', updated_at: '2026-12-21T10:00:00Z' },
  { id: 2, name: 'Expense Totals', project_type: 'generated', status: 'ready', description: 'Totals per category', updated_at: '2026-12-21T12:00:00Z' },
  { id: 3, name: 'Book API', project_type: 'generated', status: 'generating', description: null, updated_at: '2026-12-21T11:00:00Z' },
]

describe('session', () => {
  it('signs in automatically in demo mode', async () => {
    fakeApi({ 'POST /api/users/demo-session': { access_token: 'tok', user: { id: 1, email: 'demo@local.test' } } })
    expect((await ensureSession()).email).toBe('demo@local.test')
    expect(getToken()).toBe('tok')
    expect(isDemoSession()).toBe(true)
  })
  it('asks for a sign-in when demo mode is off', async () => {
    fakeApi({ 'POST /api/users/demo-session': { status: 404, body: {} } })
    expect(await ensureSession()).toBeNull()
    expect(getToken()).toBeNull()
  })
})

describe('plain-language errors', () => {
  it('translates technical messages', () => {
    expect(friendly('All AI providers failed: gemini 429')).toMatch(/busy or out of free requests right now/)
    expect(friendly('The AI model did not return valid structured output')).toMatch(/Trying again usually works/)
    expect(friendly('Could not load (GET /api/ai/status)')).toBe('Could not load')
    expect(friendly('Request failed (HTTP 502)')).toMatch(/busy or restarting/)
    expect(friendly('Install the dependencies first (POST /api/projects/1/install with approve=true)')).toMatch(/Run tests/)
    expect(friendly('Something else')).toBe('Something else')
  })
  it('shows `code` in AI text as code, never as HTML', () => {
    const { container } = render(<p><RichText text="Call `split(total)` then <b>x</b>" /></p>)
    expect(container.querySelector('code').textContent).toBe('split(total)')
    expect(container.querySelector('b')).toBeNull()
    expect(container.textContent).toBe('Call split(total) then <b>x</b>')
  })
})

describe('home', () => {
  it('lists projects newest first, with search and filters', async () => {
    fakeApi({ 'GET /api/projects': PROJECTS })
    wrap(<Home />)
    const cards = await screen.findAllByRole('link', { name: /Built with AI|Imported/ })
    expect(cards.map((c) => within(c).getByRole('heading').textContent)).toEqual(['Expense Totals', 'Book API', 'expressjs/cors'])
    expect(within(cards[1]).getByText('Working…')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Imported' }))
    expect(screen.getAllByRole('heading', { level: 3 }).map((h) => h.textContent)).toEqual(['expressjs/cors'])
    await userEvent.click(screen.getByRole('button', { name: 'All' }))
    await userEvent.type(screen.getByRole('searchbox'), 'category')
    expect(screen.getAllByRole('heading', { level: 3 }).map((h) => h.textContent)).toEqual(['Expense Totals'])
  })
  it('shows a friendly empty state', async () => {
    fakeApi({ 'GET /api/projects': [] })
    wrap(<Home />)
    expect(await screen.findByText('No projects yet')).toBeInTheDocument()
  })
})

describe('build', () => {
  it('starts a build with the chosen options and opens the project', async () => {
    const calls = fakeApi({ 'POST /api/projects/generate': { project: { id: 7 }, job_id: 'j1' } })
    wrap(<BuildBox big />)
    const go = screen.getByRole('button', { name: 'Build my app →' })
    expect(go).toBeDisabled()
    await userEvent.click(screen.getByRole('button', { name: 'To-do list' }))
    await userEvent.click(screen.getByRole('button', { name: 'More options' }))
    await userEvent.type(screen.getByLabelText(/Project name/), 'Tasks')
    await userEvent.click(screen.getByLabelText(/Ask me questions first/))
    await userEvent.click(go)
    expect(await screen.findByText('project page')).toBeInTheDocument()
    const sent = calls.find((c) => c.method === 'POST')
    expect(sent.body).toMatchObject({ name: 'Tasks', clarification_mode: 'ask', local_only: false })
    expect(sent.body.prompt).toMatch(/to-do list/)
  })
  it('asks for at least 15 characters and shows builds left today', async () => {
    fakeApi({ 'GET /api/users/usage': { limits: { generations_today: { limit: 5, used: 2, remaining: 3 }, projects: { limit: 5, used: 1, remaining: 4 } } } })
    wrap(<BuildBox big />)
    expect(screen.getByText(/Write at least 15 characters/)).toBeInTheDocument()
    expect(await screen.findByText('3 of 5 builds left today')).toBeInTheDocument()
  })
  it('turns the button off with the reason when no builds are left, keeping the text', async () => {
    fakeApi({ 'GET /api/users/usage': { limits: { generations_today: { limit: 5, used: 5, remaining: 0 }, projects: { limit: 5, used: 1, remaining: 4 } } } })
    wrap(<BuildBox big />)
    await userEvent.click(screen.getByRole('button', { name: 'To-do list' }))
    expect(await screen.findByText(/used today's 5 builds/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Build my app →' })).toBeDisabled()
    expect(screen.getByLabelText('Describe your app').value).toMatch(/to-do list/)
  })
  it('has no daily count when builds are unlimited', async () => {
    fakeApi({ 'GET /api/users/usage': { limits: { generations_today: { limit: null, used: 7, remaining: null }, projects: { limit: 5, used: 1, remaining: 4 } } } })
    wrap(<BuildBox big />)
    await userEvent.click(screen.getByRole('button', { name: 'To-do list' }))
    await new Promise((r) => setTimeout(r, 50))
    expect(screen.queryByText(/builds left today|used today's/)).toBeNull()
    expect(screen.getByRole('button', { name: 'Build my app →' })).toBeEnabled()
  })
})

describe('delete', () => {
  it('needs the project name typed before deleting', async () => {
    const calls = fakeApi({ 'DELETE /api/projects/4': { status: 204 } })
    let done = false
    wrap(<DeleteDialog project={{ id: 4, name: 'My app', project_type: 'generated' }} onClose={() => {}} onDone={() => { done = true }} />)
    const button = screen.getByRole('button', { name: 'Delete project' })
    expect(button).toBeDisabled()
    await userEvent.type(screen.getByLabelText(/Type the project name/), 'My app')
    await userEvent.click(button)
    await waitFor(() => expect(done).toBe(true))
    expect(calls[0].url).toBe('/api/projects/4?confirm=My%20app')
  })
})

const execution = (over) => ({
  id: 9, kind: 'test', status: 'failed', duration_ms: 5600, created_at: '2026-12-21T12:00:00Z', finished_at: '2026-12-21T12:00:06Z',
  output: 'raw pytest output', error: null,
  details: { results: { summary: { total: 8, passed: 5, failed: 3, errors: 0, skipped: 0 },
    failures: [{ test: 'tests/test_x.py::test_read_expenses_valid', message: 'AssertionError: 130 != 65' }] },
  analysis: { files: [{ path: 'tests/test_x.py' }, { path: 'expenses/analyzer.py' }] } },
  ...over,
})

describe('test results', () => {
  it('explains a failure in plain words and offers an AI fix', async () => {
    fakeApi({ 'GET /api/projects/1/executions/9': execution() })
    wrap(<TestResult projectId={1} executionId={9} />)
    expect(await screen.findByRole('heading', { name: '3 of 8 checks failed' })).toBeInTheDocument()
    expect(screen.getByText('read expenses valid')).toBeInTheDocument()
    expect(screen.getByText(/seems to be in expenses\/analyzer.py\./)).toBeInTheDocument() // test files are not blamed
    expect(screen.getByRole('button', { name: /Fix it with AI/ })).toBeInTheDocument()
  })
  it('celebrates a pass', async () => {
    fakeApi({ 'GET /api/projects/1/executions/9': execution({ status: 'succeeded', details: { results: { summary: { total: 8, passed: 8, failed: 0, errors: 0, skipped: 0 } } } }) })
    wrap(<TestResult projectId={1} executionId={9} />)
    expect(await screen.findByRole('heading', { name: 'All 8 checks passed' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Fix it with AI/ })).toBeNull()
  })
})

describe('change review', () => {
  it('requires confirmation for risky changes and applies with a test run', async () => {
    const mod = { id: 5, prompt: 'Remove the old module', approval_status: 'pending', summary: 'Deletes legacy.py', options: {},
      requires: ['approve_deletions'], files: [{ path: 'legacy.py', action: 'delete', additions: 0, deletions: 10, diff: '-x', description: '' }] }
    const calls = fakeApi({
      'GET /api/projects/1/changes/5': () => mod,
      'POST /api/projects/1/changes/apply': (body) => { mod.approval_status = 'applied'; return { tests: { error: 'no tests' }, body } },
    })
    wrap(<Review projectId={1} modId={5} />)
    const apply = await screen.findByRole('button', { name: 'Apply this change' })
    expect(apply).toBeDisabled()
    await userEvent.click(screen.getByLabelText(/deletes files/))
    await userEvent.click(apply)
    expect(await screen.findByRole('button', { name: 'Undo this change' })).toBeInTheDocument()
    const sent = calls.find((c) => c.path === '/api/projects/1/changes/apply').body
    expect(sent).toEqual({ modification_id: 5, approve_deletions: true, run_tests: true, allow_host_execution: true })
    expect(await screen.findByText(/Change applied/)).toBeInTheDocument() // toast
  })

  it('says what the check still found and can ask the AI again', async () => {
    const mod = { id: 6, prompt: 'add the option to delete a habit', approval_status: 'pending', summary: 'Adds Delete', options: {},
      requires: ['accept_validation_errors'], warnings: ['The AI stopped answering before it could fix every problem the check found'],
      validation: { passed: false, errors: [{ file: 'app.js', check: 'syntax', message: 'The change introduces a syntax error: line 40: unexpected syntax' }] },
      files: [{ path: 'app.js', action: 'modify', additions: 5, deletions: 1, diff: '+x', description: '' }] }
    const calls = fakeApi({
      'GET /api/projects/1/changes/6': () => mod,
      'POST /api/projects/1/changes/reject': () => ({}),
    })
    const onRetry = vi.fn()
    wrap(<Review projectId={1} modId={6} onRetry={onRetry} />)
    expect(await screen.findByText(/found a problem the AI couldn't fix/)).toBeInTheDocument()
    expect(screen.getByText('app.js: The change introduces a syntax error: line 40: unexpected syntax')).toBeInTheDocument()
    expect(screen.getByText(/stopped answering/)).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(onRetry).toHaveBeenCalledWith('add the option to delete a habit'))
    expect(calls.some((c) => c.path === '/api/projects/1/changes/reject')).toBe(true) // the old one is discarded first
  })
})

describe('what it can do', () => {
  it('ticks only the features whose code was found', () => {
    const { container } = render(<FeatureList ready planned={['Add a habit', 'Delete a habit']}
      checked={[{ text: 'Add a habit', confirmed: true }, { text: 'Delete a habit', confirmed: false }]} />)
    const items = container.querySelectorAll('ul.ticks li')
    expect(items[0].className).toBe('')
    expect(items[1].className).toBe('unconfirmed')
    expect(items[1].textContent).toMatch(/not found in the code/)
    expect(screen.getByText(/couldn't find the code for one of these/)).toBeInTheDocument()
  })

  it('ticks nothing when the code was never checked', () => {
    const { container } = render(<FeatureList ready planned={['Add a habit']} checked={null} />)
    expect(container.querySelector('ul.ticks.planned')).not.toBeNull()
    expect(screen.getByText(/hasn't been checked/)).toBeInTheDocument()
  })
})

describe('AI on your computer', () => {
  it('sends a finished answer again after a network problem, but not when it is no longer wanted', async () => {
    let tries = 0
    fakeApi({ 'POST /api/ai/relay/abc': () => (++tries < 3 ? { status: 502, body: {} } : null) })
    expect(await sendAnswer('abc', { text: 'done' }, [0, 0, 0])).toBe(true)
    expect(tries).toBe(3)
    const calls = fakeApi({ 'POST /api/ai/relay/gone': { status: 404, body: { error: { message: 'no longer waiting' } } } })
    expect(await sendAnswer('gone', { text: 'late' }, [0, 0, 0])).toBe(false)
    expect(calls).toHaveLength(1)
  })
})

describe('settings', () => {
  const STATUS = { providers: [
    { name: 'gemini', display_name: 'Google Gemini', enabled: true, configured: true, available: true, is_local: false, cooldown_seconds: 0 },
    { name: 'together', display_name: 'Together AI', enabled: true, configured: false, available: false, is_local: false, cooldown_seconds: 0 },
    { name: 'ollama', display_name: 'Ollama (local)', enabled: true, configured: true, available: false, is_local: true, cooldown_seconds: 0 },
  ] }
  it('switches to the AI on your computer and saves it', async () => {
    const calls = fakeApi({
      'GET /api/ai/status': STATUS,
      'GET /api/ai/models': { providers: [{ provider: 'gemini', models: [{ id: 'gemini-2.5-flash' }] }] },
      'GET /api/ai/local': { editable: true, reason: null, ollama_url: 'http://localhost:11434', localai_url: 'http://localhost:1234/v1', ollama_enabled: true, localai_enabled: true },
      'GET /api/ai/selection': { provider: null, model: null, allow_external_providers: true },
      'PUT /api/ai/selection': (body) => body,
    })
    wrap(<Settings />, '/settings')
    expect(await screen.findByRole('radio', { name: /Online AI/ })).toHaveAttribute('aria-checked', 'true')
    expect(screen.getByRole('radio', { name: /Google Gemini/ })).toBeInTheDocument()
    await userEvent.click(screen.getByRole('radio', { name: /AI on your computer/ }))
    expect(screen.queryByRole('radio', { name: /Google Gemini/ })).toBeNull()
    expect(screen.getByRole('radio', { name: /Ollama \(local\)/ })).toBeInTheDocument()
    expect(screen.getByText(/No AI was found on your computer yet/)).toBeInTheDocument()
    expect(screen.getByLabelText('Ollama')).toHaveValue('http://localhost:11434')
    await userEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(calls.some((c) => c.method === 'PUT')).toBe(true))
    expect(calls.find((c) => c.method === 'PUT').body).toEqual({ provider: null, model: null, allow_external_providers: false })
  })
  it('on a server, reaches the AI on your computer through this browser', async () => {
    const calls = fakeApi({
      'GET /api/ai/status': { providers: [STATUS.providers[0],
        { name: 'browser', display_name: 'Your computer (through this browser)', enabled: true, configured: true, available: true, is_local: true, cooldown_seconds: 0 }] },
      'GET /api/ai/models': { providers: [{ provider: 'gemini', models: [{ id: 'gemini-2.5-flash' }] }] },
      'GET /api/ai/local': { editable: false, reason: 'server', ollama_url: null, localai_url: null, ollama_enabled: false, localai_enabled: false },
      'GET /api/ai/selection': { provider: null, model: null, allow_external_providers: true },
      'GET http://localhost:11434/api/tags': { models: [{ name: 'qwen2.5-coder:7b' }, { name: 'nomic-embed-text' }] },
      'PUT /api/ai/selection': (body) => body,
    })
    wrap(<Settings />, '/settings')
    const local = await screen.findByRole('radio', { name: /AI on your computer/ })
    expect(local).toBeEnabled()
    expect(screen.queryByText(/Llama 4/)).toBeNull()
    await userEvent.click(local)
    expect(await screen.findByText('Found 1 model.')).toBeInTheDocument() // the embedding model is left out
    expect(screen.getByLabelText('Model')).toHaveValue('qwen2.5-coder:7b')
    expect(screen.getByRole('radio', { name: /Your computer \(through this browser\)/ })).toHaveTextContent('Found on your computer')
    expect(screen.getByText(/setx OLLAMA_ORIGINS/)).toHaveTextContent(window.location.origin)
    expect(calls.some((c) => c.url.startsWith('http://localhost:11434/api/tags'))).toBe(true)
  })
})

describe('sign up', () => {
  it('asks to confirm the email when the server sends confirmation emails', async () => {
    const calls = fakeApi({
      'GET /api/users/auth-options': { email_verification: true, password_reset: true },
      'POST /api/users/register': { status: 201, body: { id: 5, email: 'a@b.co', email_verified: false } },
      'POST /api/users/resend-verification': { status: 202, body: { message: 'We sent it again.' } },
    })
    let signedIn = null
    render(<Login onLogin={(u) => { signedIn = u }} />)
    await userEvent.click(await screen.findByRole('button', { name: 'Create an account' }))
    await userEvent.type(screen.getByLabelText('Email'), 'a@b.co')
    await userEvent.type(screen.getByLabelText('Password'), 'g00d-password!')
    await userEvent.type(screen.getByLabelText('Confirm password'), 'g00d-password!')
    await userEvent.click(screen.getByRole('button', { name: 'Create account' }))
    expect(await screen.findByText(/we sent a confirmation link to a@b.co/)).toBeInTheDocument()
    expect(calls.some((c) => c.path === '/api/users/login')).toBe(false)
    expect(signedIn).toBeNull()
    await userEvent.click(screen.getByRole('button', { name: 'Send the confirmation email again' }))
    expect(await screen.findByText('We sent it again.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Forgot password?' })).toBeInTheDocument()
  })
  it('asks for the password twice and can show it', async () => {
    const calls = fakeApi({
      'POST /api/users/register': { status: 201, body: { id: 5 } },
      'POST /api/users/login': { access_token: 't', user: { id: 5, email: 'a@b.co' } },
    })
    let signedIn = null
    render(<Login onLogin={(u) => { signedIn = u }} />)
    await userEvent.click(screen.getByRole('button', { name: 'Create an account' }))
    await userEvent.type(screen.getByLabelText('Email'), 'a@b.co')
    await userEvent.type(screen.getByLabelText('Password'), 'long-enough-pass-1')
    await userEvent.type(screen.getByLabelText('Confirm password'), 'long-enough-pass-2')
    expect(screen.getByText(/not the same yet/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Create account' })).toBeDisabled()
    expect(screen.getByLabelText('Password')).toHaveAttribute('type', 'password')
    await userEvent.click(screen.getAllByRole('button', { name: 'Show password' })[0])
    expect(screen.getByLabelText('Password')).toHaveAttribute('type', 'text')
    expect(screen.getByLabelText('Confirm password')).toHaveAttribute('type', 'text')
    await userEvent.clear(screen.getByLabelText('Confirm password'))
    await userEvent.type(screen.getByLabelText('Confirm password'), 'long-enough-pass-1')
    expect(screen.getByText(/passwords match/)).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Create account' }))
    await waitFor(() => expect(signedIn?.id).toBe(5))
    expect(calls.find((c) => c.path === '/api/users/register').body).toEqual({ email: 'a@b.co', password: 'long-enough-pass-1' })
  })
})

describe('fixing a crash', () => {
  it('starts a change request with the error already filled in', async () => {
    fakeApi({})
    const request = 'When I start the app, it stops with the error below.\nModuleNotFoundError: No module named x'
    render(<ToastProvider><MemoryRouter initialEntries={[{ pathname: '/projects/1/change', state: { request } }]}>
      <Routes><Route path="/projects/:id/change" element={<ChangeTab projectId={1} />} /></Routes>
    </MemoryRouter></ToastProvider>)
    expect(screen.getByRole('textbox')).toHaveValue(request)
    expect(screen.getByRole('button', { name: 'Suggest the change →' })).toBeEnabled()
  })
})

describe('readme on overview', () => {
  it('shows the README as formatted text, never running HTML from it', async () => {
    const { ReadmeCard } = await import('../components/Markdown.jsx')
    fakeApi({
      'GET /api/projects/7/files/content': (_b, url) => (url.includes('README.md')
        ? { path: 'README.md', size: 1, language: 'markdown',
            content: '# Todo\n\nKeep track of tasks.\n\n## How to use it\n\n1. Type a task in **What needs to be done?**\n2. Press `Add Task`\n\n<img src=x onerror="window.hacked=1">\n\n[docs](javascript:alert(1))' }
        : { status: 404, body: {} }),
    })
    render(<ReadmeCard projectId={7} />)
    expect(await screen.findByRole('heading', { name: 'How to use it' })).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'Guide' })).toBeTruthy()
    expect(screen.getByText('What needs to be done?').tagName).toBe('STRONG')
    expect(screen.getByText('Add Task').tagName).toBe('CODE')
    expect(screen.getAllByRole('listitem')).toHaveLength(2)
    expect(document.querySelector('.readme img')).toBeNull()
    expect(screen.getByText(/<img src=x/)).toBeTruthy()
    expect(document.querySelector('.readme a')).toBeNull() // javascript: links are shown as text
    expect(window.hacked).toBeUndefined()
  })
})

describe('readme code under steps', () => {
  it('keeps code blocks inside numbered steps and the numbering going', async () => {
    const { Markdown } = await import('../components/Markdown.jsx')
    const { container } = render(<Markdown text={'1. Create it:\n   ```bash\n   python -m venv .venv\n   ```\n2. Install:\n\n   ```\n   pip install -r requirements.txt\n   ```\n3. Start it'} />)
    const items = container.querySelectorAll('ol > li')
    expect(items).toHaveLength(3)
    expect(items[0].querySelector('pre').textContent).toBe('python -m venv .venv')
    expect(items[1].querySelector('pre').textContent).toBe('pip install -r requirements.txt')
    expect(items[0].textContent).not.toContain('```')
  })
})

describe('running bar', () => {
  it('says what is running in plain words, without commands', async () => {
    const { BusyBanner } = await import('../components/Busy.jsx')
    fakeApi({
      'GET /api/jobs': [{ id: 'j1', project_id: 3, job_type: 'execution', status: 'running', created_at: new Date().toISOString(),
        message: 'Running: python -m uvicorn main:app --host 0.0.0.0 --port 8100' }],
      'GET /api/projects/3/status': { active: { id: 9, job_id: 'j1', kind: 'run' } },
    })
    render(<BusyBanner projectId={3} />)
    expect(await screen.findByText('Your app is running')).toBeTruthy()
    expect(document.body.textContent).not.toMatch(/uvicorn|--port|python/)
    expect(screen.getByRole('button', { name: /Stop it/ })).toBeTruthy()
  })
})

describe('send to github', () => {
  it('names changes in plain words', () => {
    expect(changeName('AI modification #3: Add a dark mode')).toBe('Add a dark mode')
    expect(changeName('Revert AI modification #3')).toBe('Undo of change #3')
  })
  it('sends only after the person confirms, then shows the live preview link', async () => {
    let pr = null
    const calls = fakeApi({
      'GET /api/github/1/send': () => ({ changes: ['AI modification #1: Add a dark mode'], token_saved: false, can_send: true,
        reason: null, pull_request: pr }),
      'POST /api/github/1/send': () => {
        pr = { number: 7, url: 'https://github.com/acme/shop/pull/7', branch: 'ai-app-builder/changes-1', title: 'Add a dark mode', sent_at: '2026-12-24T10:00:00Z' }
        return { ...pr, updated: false, commits: 1 }
      },
      'GET /api/github/1/preview': () => ({ state: 'ready', preview_url: 'https://shop-pr-7.onrender.com',
        pull_request: { ...pr, state: 'open' }, message: null }),
    })
    wrap(<SendToGitHub projectId={1} />)
    expect(await screen.findByText('Add a dark mode')).toBeInTheDocument()
    const sendButton = screen.getByRole('button', { name: 'Send to GitHub' })
    expect(sendButton).toBeDisabled() // a token is needed first
    await userEvent.type(screen.getByLabelText(/GitHub token/), 'github_pat_' + 'x'.repeat(30))
    expect(screen.getByLabelText(/Remember it/)).not.toBeChecked() // keeping the token is opt-in
    await userEvent.click(sendButton)
    expect(calls.some((c) => c.method === 'POST')).toBe(false) // asks first
    await userEvent.click(screen.getByRole('button', { name: 'Yes, send' }))
    const live = await screen.findByRole('link', { name: /See your change live/ })
    expect(live).toHaveAttribute('href', 'https://shop-pr-7.onrender.com')
    expect(live).toHaveAttribute('rel', 'noopener noreferrer')
    const sent = calls.find((c) => c.method === 'POST').body
    expect(sent).toEqual({ confirm: true, token: 'github_pat_' + 'x'.repeat(30), save_token: false })
    expect(screen.getByRole('link', { name: /Pull request #7/ })).toHaveAttribute('href', 'https://github.com/acme/shop/pull/7')
  })
})

describe('third retest', () => {
  it('"Test it" says at once that another app is running, like the Overview', async () => {
    const env = { backend: { selected: 'host' }, components: [{ path: '', stack: 'python', installed: null, install_required_for: ['run'],
      commands: [{ key: 'web', kind: 'run', label: 'uvicorn web', server: true, accepts_args: false }] }] }
    const calls = fakeApi({
      'GET /api/projects/4/environment': env,
      'GET /api/projects/4/status': {},
      'POST /api/projects/4/install': { status: 409, body: { error: { message: 'BillEasy is running. Stop it to start this one.',
        details: { reason: 'app_running', project_id: 2, project_name: 'BillEasy', execution_id: 31 } } } },
    })
    wrap(<TestTab projectId={4} />)
    await userEvent.click(await screen.findByRole('button', { name: /Start the app/ }))
    expect(await screen.findByText(/is running. Stop it to start this one./)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Stop BillEasy and start this one' })).toBeInTheDocument()
    const sent = calls.find((c) => c.path === '/api/projects/4/install').body
    // the server checks the app slot before the setup; a web app opens inside the page, like on the Overview
    expect(sent.then_run).toEqual({ command: 'web', args: [], preview: true, timeout_seconds: 1800 })
  })
  it('"Test it" shows a started web app inside the page, not a link to the server\'s own address', async () => {
    const env = { backend: { selected: 'host' }, components: [{ path: '', stack: 'node', installed: null, install_required_for: [],
      commands: [{ key: 'npm:start', kind: 'run', label: 'npm run start', server: true, accepts_args: true }] }] }
    let started = false
    const calls = fakeApi({
      'GET /api/projects/4/environment': env,
      'GET /api/projects/4/status': () => (started ? { active: { kind: 'run', status: 'running' }, listening: true,
        url: 'http://127.0.0.1:8100', preview_url: '/preview/tok/' } : {}),
      'POST /api/projects/4/run': () => { started = true; return { execution: { id: 9 }, job_id: 'j1' } },
      'GET /api/jobs/j1': { id: 'j1', status: 'running', progress: 0, events: [] },
    })
    wrap(<TestTab projectId={4} />)
    await userEvent.click(await screen.findByRole('button', { name: /Start the app/ }))
    const frame = await screen.findByTitle('Your app', {}, { timeout: 4000 })
    expect(frame.getAttribute('src')).toBe('/preview/tok/')
    expect(screen.queryByRole('link', { name: /open it/ })).toBeNull()
    const sent = calls.find((c) => c.path === '/api/projects/4/run').body
    expect(sent).toMatchObject({ command: 'npm:start', preview: true, timeout_seconds: 1800 })
    expect(screen.queryByPlaceholderText(/extra words/)).toBeNull() // a web app takes no typed input
    expect(screen.queryByText(/Buy milk/)).toBeNull()
  })
  it('the Overview of a project imported from GitHub has a Start button', async () => {
    const env = { backend: { selected: 'host' }, components: [{ path: '', stack: 'node', installed: null, install_required_for: [],
      commands: [{ key: 'npm:start', kind: 'run', label: 'npm run start', server: true, accepts_args: true }] }] }
    fakeApi({
      'GET /api/github/4/summary': { analysis: {}, repository: { cloned_at: '2026-12-25T10:00:00Z' } },
      'GET /api/projects/4/preview': { static_url: null, web_app: { component: '', stack: 'node', command: 'npm:start', label: 'npm run start' } },
      'GET /api/projects/4/environment': env,
      'GET /api/projects/4/status': {},
    })
    wrap(<Overview project={{ id: 4, project_type: 'github', status: 'ready', name: 'me/board', updated_at: '2026-12-25T10:00:00Z' }} onJob={() => {}} />)
    expect(await screen.findByRole('button', { name: /Start the app/ })).toBeInTheDocument()
    expect(screen.getByText('Try your app')).toBeInTheDocument()
  })
  it('explains quality warnings in plain words', () => {
    expect(plainIssue({ message: "'requests' is only available as an indirect dependency; declare it explicitly" }))
      .toMatch(/only there because another library brings it along/)
    expect(plainIssue({ message: 'style.css styles classes that no page or script uses: card' })).toMatch(/Harmless/)
    expect(plainIssue({ message: 'Something new' })).toBe('Something new')
    render(<QualityNotes validation={{ status: 'passed_with_warnings', issues: [
      { severity: 'warning', check: 'security', file: 'app.py', line: 3, message: 'Possible hardcoded secret; read it from an environment variable' }] }} />)
    expect(screen.getByText(/check passed, but it noticed one thing worth knowing/)).toBeInTheDocument()
    expect(screen.getByText(/A password or key seems to be written in the code/)).toBeInTheDocument()
    expect(screen.getByText(/Safety · app.py, line 3/)).toBeInTheDocument()
  })
  it('shows the choices the AI made for a vague request', () => {
    render(<Choices questions={[
      { index: 0, question: 'What kind of shop?', assumed_default: 'A small online bakery', answer: null },
      { index: 1, question: 'Payments?', assumed_default: 'No payments', answer: 'Cash only' }]} />)
    expect(screen.getByText('Choices the AI made for you')).toBeInTheDocument()
    expect(screen.getByText('A small online bakery')).toBeInTheDocument()
    expect(screen.queryByText('No payments')).toBeNull() // answered by the person: not an AI choice
  })
  it('lists why requests to each AI service failed', () => {
    render(<Problems providers={[{ provider: 'gemini', requests: 7, failed: 7, problems: [
      { reason: 'Its free requests for today (or this hour) are used up.', count: 5, last_at: '2026-12-24T10:00:00Z', message: 'You exceeded your current quota' }] },
    { provider: 'together', requests: 26, failed: 0, problems: [] }]} />)
    expect(screen.getByText('Why some requests failed')).toBeInTheDocument()
    expect(screen.getByText(/Its free requests for today/)).toBeInTheDocument()
    expect(screen.queryByText('You exceeded your current quota')).toBeNull() // the service's own words are not shown
    expect(screen.queryByText('together')).toBeNull()
  })
  it('keeps the technical notes with the code changes', async () => {
    fakeApi({ 'GET /api/projects/1/changes/6': { id: 6, prompt: 'make it faster', approval_status: 'pending', options: {}, requires: [],
      summary: 'The list no longer flickers when you type.',
      files: [{ path: 'src/List.jsx', action: 'modify', additions: 2, deletions: 1, diff: '+x', description: 'Wrap rows in memo; fix useEffect deps' }] } })
    wrap(<Review projectId={1} modId={6} />)
    expect(await screen.findByText('The list no longer flickers when you type.')).toBeInTheDocument()
    expect(screen.getByText(/Wrap rows in memo/).closest('details')).not.toBeNull()
  })
})

describe('connect github', () => {
  const STATUS = { changes: ['AI modification #1: Add a dark mode'], token_saved: false, can_send: true, reason: null, pull_request: null }
  it('asks to connect GitHub instead of a token, then sends with the connected account', async () => {
    let connected = false
    const calls = fakeApi({
      'GET /api/github/1/send': () => ({ ...STATUS, connect_available: true, account_connected: connected, account_login: connected ? 'octo-cat' : null }),
      'POST /api/github/1/send': { number: 7, url: 'https://github.com/acme/shop/pull/7', branch: 'b', title: 't', sent_at: '2026-12-24T10:00:00Z', updated: false, commits: 1 },
      'GET /api/github/1/preview': { state: 'waiting', preview_url: null, pull_request: null, message: null },
    })
    const first = wrap(<SendToGitHub projectId={1} />)
    expect(await screen.findByRole('button', { name: /Connect GitHub/ })).toBeInTheDocument()
    expect(screen.queryByLabelText(/GitHub token/)).toBeNull() // no tokens to copy
    expect(screen.getByRole('button', { name: 'Send to GitHub' })).toBeDisabled()
    first.unmount()
    connected = true
    wrap(<SendToGitHub projectId={1} />)
    expect(await screen.findByText('octo-cat')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Send to GitHub' }))
    await userEvent.click(screen.getByRole('button', { name: 'Yes, send' }))
    await waitFor(() => expect(calls.some((c) => c.method === 'POST')).toBe(true))
    expect(calls.find((c) => c.method === 'POST').body).toEqual({ confirm: true }) // the account is used, no token sent
  })
  it('shows the connected account in Settings and can disconnect it', async () => {
    let connected = true
    const calls = fakeApi({
      'GET /api/github/account': () => ({ available: true, connected, login: connected ? 'octo-cat' : null, connected_at: null }),
      'DELETE /api/github/account': { status: 204 },
    })
    wrap(<GitHubAccount />)
    expect(await screen.findByText('octo-cat')).toBeInTheDocument()
    connected = false
    await userEvent.click(screen.getByRole('button', { name: 'Disconnect GitHub' }))
    expect(await screen.findByRole('button', { name: /Connect GitHub/ })).toBeInTheDocument()
    expect(calls.some((c) => c.method === 'DELETE')).toBe(true)
  })
  it('says in plain words when GitHub was not connected', async () => {
    wrap(<GitHubReturnNotice />, '/settings/github?github=error&message=GitHub%20was%20not%20connected%20(access%20was%20not%20allowed).')
    expect(await screen.findByText(/GitHub was not connected \(access was not allowed\)/)).toBeInTheDocument()
  })
})

describe('AI on your computer', () => {
  const job = { messages: [{ role: 'user', content: 'hi' }], max_tokens: 500, temperature: 0.2 }
  it('asks a thinking model (e.g. Qwen3) for JSON without reasoning, so the answer is not empty', () => {
    const body = chatBody({ ...job, json: true }, 'qwen3:4b', true)
    expect(body.reasoning_effort).toBe('none')
    expect(body.response_format).toEqual({ type: 'json_object' })
    expect(body.max_tokens).toBe(500)
  })
  it('gives a thinking model room to reason before writing code', () => {
    const body = chatBody(job, 'qwen3:4b', true)
    expect(body.reasoning_effort).toBeUndefined()
    expect(body.max_tokens).toBe(500 + THINKING_ROOM)
  })
  it('asks other models as before', () => {
    expect(chatBody({ ...job, json: true }, 'llama3.2', false)).toEqual({ model: 'llama3.2', messages: job.messages,
      max_tokens: 500, temperature: 0.2, stream: false, response_format: { type: 'json_object' } })
  })
})

describe('progress', () => {
  it('a dropped live connection still shows how the job ended', async () => {
    fakeApi({
      'GET /api/jobs/j9/events': () => { throw new TypeError('network error') },
      'GET /api/jobs/j9': { id: 'j9', status: 'failed', progress: 90, events: [] },
    })
    const onDone = vi.fn()
    wrap(<Progress jobId="j9" kind="build" title="Building your app" onDone={onDone} />)
    await waitFor(() => expect(onDone).toHaveBeenCalledWith(expect.objectContaining({ status: 'failed' })))
    expect(screen.queryByText(/network error/)).toBeNull()
  })
})
