# 🏗️ AI App Builder

![Python](https://img.shields.io/badge/Python-blue?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![React](https://img.shields.io/badge/React-20232A?logo=react&logoColor=white)
![Vite](https://img.shields.io/badge/Vite-646CFF?logo=vite&logoColor=white)
![Gemini](https://img.shields.io/badge/Gemini-8E75B2?logo=googlegemini&logoColor=white)
![Groq](https://img.shields.io/badge/Groq-f55036)
![Ollama](https://img.shields.io/badge/Ollama-black?logo=ollama&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-2496ED?logo=docker&logoColor=white)

Generates new applications from plain-language prompts and modifies existing GitHub repositories. It runs locally and uses free-tier AI providers (Gemini, Groq, NVIDIA, OpenRouter `:free` models), with local Ollama as a fallback.

---

## ✨ Features

- **Build an app** from a description: requirements, architecture, code and tests, with optional clarifying questions
- **Improve an existing project**: paste a GitHub link, describe the change, and review it as a diff before it is applied
- **Undo anything**: every applied change is a local git commit with a checkpoint
- **Test and run** projects in a sandbox copy, with *Fix it with AI* when something fails
- **Try your app** in a live preview inside the page
- **Private by choice**: keep everything on your computer with Ollama, LM Studio or another local server
- **Never pushes**: changes stay local, and the GitHub repository is not modified
- **Interface**: dark and light themes, Ctrl+K quick search, resizable sidebar and a phone layout

---

## 📸 Screenshots

![App home](docs/screenshots/44-light-app.png)

![Introduction page](docs/screenshots/43-light-hero.png)

---

## 🧠 How It Works

1. **Generate**: prompt analysis → requirements → architecture → file plan → code → static validation. Generated code is never executed during generation.
2. **Connect**: a GitHub repository is cloned locally and analysed (languages, frameworks, entry points, routes, models). Private repositories are local-AI only unless you allow cloud AI.
3. **Modify**: propose → review → apply → (optionally) revert. Nothing changes until you apply.
4. **Run and debug**: failures are analysed, and a fix is proposed for you to review.

**Rules the engine enforces**

- Existing files are changed with small targeted edits, never regenerated.
- Deleting a file, or rewriting most of one, needs explicit approval.
- Applying is refused if a target file changed since the proposal, or has uncommitted changes.
- Every apply creates a checkpoint tag `ai-checkpoint-<id>` and one local commit, and touches only
  the proposed files.
- Tests related to the change are identified; they run only when you apply with
  `"run_tests": true` (or call `POST /api/projects/{id}/test`).
- Limit: `MAX_MODIFICATIONS_PER_DAY` (15) per user.

**Sandbox**

Code is always executed in a **sandbox copy** (`workspaces/execution/p<id>/work`), never in the
project folder. Two backends:

- **Docker** (preferred, used automatically when Docker Desktop is running): no network (except
  during an approved install), read-only root filesystem, non-root user, all capabilities dropped,
  memory/CPU/process limits, no Docker socket.
- **Host** (fallback when Docker is not running): a restricted process inside a Windows Job Object
  (memory and process-count limits, whole tree killed on timeout) with a minimal environment that
  contains no secrets. It has **no network or filesystem isolation**, so every request must say
  `"allow_host_execution": true`. Set `EXECUTION_ALLOW_HOST=false` to forbid it.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full design.

---

## 💡 Example

Generate an application through the API with PowerShell, or use http://localhost:8000/docs:

```powershell
$B = "http://127.0.0.1:8000"
Invoke-RestMethod "$B/api/users/register" -Method Post -ContentType application/json -Body '{"email":"me@example.com","password":"choose-a-passw0rd"}'
$t = (Invoke-RestMethod "$B/api/users/login" -Method Post -ContentType application/json -Body '{"email":"me@example.com","password":"choose-a-passw0rd"}').access_token
$H = @{ Authorization = "Bearer $t" }

$body = '{"prompt":"A Python command-line to-do manager with add, list, done and delete commands, JSON storage and pytest tests","clarification_mode":"ask"}'
$g = Invoke-RestMethod "$B/api/projects/generate" -Method Post -Headers $H -ContentType application/json -Body $body
Invoke-RestMethod "$B/api/jobs/$($g.job_id)" -Headers $H          # status/progress (repeat until finished)
Invoke-RestMethod "$B/api/jobs/$($g.job_id)/logs" -Headers $H     # progress log
Invoke-RestMethod "$B/api/projects/$($g.project.id)/generation" -Headers $H   # spec, plan, files, validation
```

**Connect a GitHub repository**

```powershell
# public repository (no token needed)
$c = Invoke-RestMethod "$B/api/github/connect" -Method Post -Headers $H -ContentType application/json `
      -Body '{"repository_url":"https://github.com/pallets/itsdangerous"}'
Invoke-RestMethod "$B/api/jobs/$($c.job_id)" -Headers $H                 # repeat until finished
Invoke-RestMethod "$B/api/github/$($c.project.id)/summary" -Headers $H    # languages, frameworks, entry points, routes, models, AI overview

# private repository: fine-grained read-only token; cloud AI only with explicit consent
$body = '{"repository_url":"https://github.com/me/private-app","token":"github_pat_...","save_token":false,"allow_external_ai":false}'
```

**Modify a project** (nothing is sent to GitHub unless you approve a pull request)

```powershell
$m = Invoke-RestMethod "$B/api/projects/4/modify" -Method Post -Headers $H -ContentType application/json `
      -Body '{"prompt":"Throw a TypeError when the maxAge option is negative"}'
Invoke-RestMethod "$B/api/jobs/$($m.job_id)" -Headers $H                          # repeat until finished
$c = Invoke-RestMethod "$B/api/projects/4/changes/$($m.modification.id)" -Headers $H   # plan, files, diffs, validation, requires
Invoke-RestMethod "$B/api/projects/4/changes/apply" -Method Post -Headers $H -ContentType application/json `
      -Body "{`"modification_id`":$($m.modification.id)}"                            # add approve_* flags listed in requires
Invoke-RestMethod "$B/api/projects/4/changes/revert" -Method Post -Headers $H -ContentType application/json `
      -Body "{`"modification_id`":$($m.modification.id)}"
```

**Install, test, run and debug**

```powershell
Invoke-RestMethod "$B/api/projects/1/environment" -Headers $H        # backend, components, commands, install steps
# 1. install dependencies (explicit approval; the response lists the steps if approve is missing)
$i = Invoke-RestMethod "$B/api/projects/1/install" -Method Post -Headers $H -ContentType application/json -Body '{"approve":true}'
# 2. tests / lint / run
$t = Invoke-RestMethod "$B/api/projects/1/test" -Method Post -Headers $H -ContentType application/json -Body '{}'
Invoke-RestMethod "$B/api/projects/1/executions/$($t.execution.id)" -Headers $H   # status, exit code, stdout/stderr, results, analysis
Invoke-RestMethod "$B/api/projects/1/run" -Method Post -Headers $H -ContentType application/json -Body '{"command":"python:todo.py","args":["list"],"timeout_seconds":60}'   # command keys come from /environment
# 3. AI-assisted fix for a failed execution -> a normal modification proposal to review
$d = Invoke-RestMethod "$B/api/projects/1/debug" -Method Post -Headers $H -ContentType application/json -Body "{`"execution_id`":$($t.execution.id)}"
# review GET /changes/<id>, then apply and re-run the failing command:
Invoke-RestMethod "$B/api/projects/1/changes/apply" -Method Post -Headers $H -ContentType application/json -Body "{`"modification_id`":$($d.modification.id),`"run_tests`":true}"
```

---

## 📁 Project Structure

```
backend/
  app/
    main.py            app factory (wiring only)
    api/               HTTP routers: health, users, ai, generation, projects, jobs, github, modifications,
                       execution (+ deps)
    core/              config, security, credentials (token encryption), exceptions, logging (secret redaction),
                       frontend (serves the built app when SERVE_FRONTEND=true)
    database/          engine/session, Alembic migrations
    models/            SQLAlchemy models (users, projects, generations, repositories + code index,
                       conversations, modifications, executions, usage, jobs + job events, AI preferences)
    schemas/           Pydantic request/response models
    services/llm/      provider abstraction + Gemini/Groq/Ollama/OpenRouter, manager, registry, usage
    services/generation/  prompt analysis, requirements, architecture, file planning,
                       code generation, static validator, pipeline orchestration
    services/github/   URL/branch validation, GitHub API client, hardened git runner, connect workflow
    services/code_analysis/  scanner, Python (ast) + JS/TS (tree-sitter) analyzers, dependency and
                       framework detection, code index + structured summary, context retrieval
    services/modification/  planner, edit-block patch generator, change validator, diffs,
                       git checkpoints/commits/rollback, request-size budgeting, orchestration
    services/execution/  project detection, sandbox copy, Docker manager, Windows Job Object process
                       runner, test/lint result parsers, error analyzer, execution + debug orchestration
    services/jobs/     SQLite-backed job store + in-process job runner
    utils/             safe file operations, language detection, system tool detection
  tests/unit/          mocked tests      tests/integration/  live provider tests
frontend/              React + Vite app (src/pages, src/components, src/api.js, src/test)
scripts/               setup_backend.ps1, start.ps1, export_api_docs.py (regenerates docs/API.md)
workspaces/            generated_projects/, github_projects/, execution/
Dockerfile, docker-compose.yml   local-only container (127.0.0.1); see docs/DEPLOYMENT.md
docs/                  PROGRESS.md, ARCHITECTURE.md, API.md, openapi.json, DEPLOYMENT.md,
                       BACKEND_TEST_REPORT.md, KNOWN_LIMITATIONS.md
```

---

## 🚀 Run Locally

### Requirements (Windows)

| Tool | Needed for | Install |
|---|---|---|
| Python 3.11+ | backend (required) | https://www.python.org/downloads/windows/ (tick *Add to PATH*) |
| Git | GitHub features (Phase 3) | https://git-scm.com/download/win |
| Node.js 20+ | frontend; running Node projects without Docker | https://nodejs.org/ |
| Docker Desktop | isolated execution of generated/cloned code (recommended) | https://docs.docker.com/desktop/setup/install/windows-install/ |
| Ollama (optional) | local/private AI | https://ollama.com/download |
| Redis | not needed: jobs run in the backend's built-in local worker | — |

At least one AI provider is needed for AI features. Everything else works without one.

### Setup

```powershell
git clone https://github.com/nishi-0212/ai-app-builder.git
cd ai-app-builder
```

```powershell
# from the project root
powershell -ExecutionPolicy Bypass -File scripts\setup_backend.ps1 -RunTests
```

This creates `backend\.venv`, installs `backend\requirements.txt`, copies
`backend\.env.example` to `backend\.env` (only if missing), migrates the SQLite
database and runs the unit tests.

### Start

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start.ps1
```

The script checks Python/Node/Git/Docker, starts the backend in a new window, waits for
`/api/health`, prints each AI provider's live status, installs the frontend dependencies on first
start (`npm install`), starts the Vite dev server in a second window and shows the URLs.
Background jobs (generation, cloning, modification, execution) run in the backend's built-in
local worker, so there is no separate worker window. Use `-NoFrontend` to start only the backend,
and `-Port 8010` if port 8000 is taken.

| URL | What |
|---|---|
| http://localhost:5173 | The app (development mode; `-Production`: http://localhost:8000) |
| http://localhost:8000 | Backend API |
| http://localhost:8000/docs | Interactive API docs |

Frontend only (manual, backend must be running):

```powershell
cd frontend
npm install      # first time
npm run dev      # http://localhost:5173, proxies /api to 127.0.0.1:8000
```

Backend only (manual):

```powershell
cd backend
.venv\Scripts\python -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000 --reload
```

- API: http://localhost:8000
- Interactive API docs: http://localhost:8000/docs (click **Authorize** and paste a token from `/api/users/login`)

### Database migrations

```powershell
cd backend
.venv\Scripts\python -m alembic upgrade head                               # apply
.venv\Scripts\python -m alembic revision --autogenerate -m "describe change"  # after editing models
```

The backend also applies pending migrations at startup (`AUTO_MIGRATE=true`).

---

## ⚙️ Configuration

Settings live in `backend\.env`. Add at least one AI provider for the AI features:

| Variable | Where to get it |
|---|---|
| `GEMINI_API_KEY` | https://aistudio.google.com/apikey (a project **without billing** stays on the free tier) |
| `GROQ_API_KEY` | https://console.groq.com/keys |
| `OPENROUTER_API_KEY` | https://openrouter.ai/keys (only zero-priced `:free` models are used) |
| `NVIDIA_API_KEY` | https://build.nvidia.com (free for development and testing, with rate limits) |
| `TOGETHER_API_KEY` | https://api.together.ai/settings/api-keys (can be **paid**, see below) |

**Together can cost money.** `TOGETHER_PAID_MODELS` lists the paid models that may be used, and by default it contains one, which is tried first for writing and changing code. Set it empty to use free models only, or set `AI_PAID_FIRST_FOR_CODE=false` to make it the last resort. Usage is capped by the daily request budget.

The provider order is set by `AI_PROVIDER_PRIORITY`, and `AI_PREFERRED_MODEL_PATTERNS` picks which models are tried first.

**AI on your computer.** In Settings, under *Where should the AI run?*, choose *Online AI* (the
connected cloud services) or *AI on your computer*. With *AI on your computer*, no text or code
leaves your machine. Two kinds are supported:
- Ollama, at `OLLAMA_BASE_URL`, default http://localhost:11434.
- Any OpenAI-compatible local server, at `LOCALAI_BASE_URL`, default http://localhost:1234/v1. Examples: LM Studio,
  llama.cpp's `llama-server` (http://localhost:8080/v1), Jan or vLLM.

Both addresses can be changed from Settings. They must be on this computer or the local network
(loopback, private ranges, `*.local`, `host.docker.internal`). Internet and link-local addresses are
refused. Changing them from Settings is switched off on a hosted server (`ENVIRONMENT=production`;
override with `ALLOW_LOCAL_AI_SETTINGS`). A server on the internet can't reach your computer anyway,
so on Render this option is shown as unavailable, with the reason.

```powershell
# after installing Ollama; on 8 GB RAM prefer a small coding model
ollama pull qwen2.5-coder:3b
```

Keys stay in `backend\.env`. They are never returned by the API, never sent to
the frontend and are redacted from logs.

### AI on your computer, from the online app

A server on the internet can't reach `localhost` on a visitor's computer, but the visitor's browser can. When
"AI on your computer" is chosen on a server (`BROWSER_AI_ENABLED`, on by default in production), the open tab
collects that user's AI requests from the server, passes each one to Ollama or LM Studio on their computer, and
sends the answer back. Requests go only to the user they belong to. The local AI must allow the site: for Ollama,
set `OLLAMA_ORIGINS` to the site's address and restart it; for LM Studio, turn on "Enable CORS". The steps are in
Settings → AI assistant. Keep the tab open while an app is built or changed. Safari doesn't allow this; Chrome,
Edge and Firefox do (Chrome may ask to allow access to devices on your local network).

**What the AI on your computer builds.** A small local model can't reliably write a server, a database and tests,
so when only the AI on your computer builds, a new app is one simple page (index.html, style.css, app.js and a
README) that keeps its data in the browser and opens in the preview straight away. A description that asks for a
server, a database, sign-in or an API still gets the full web app. A description that asks for one page ("one
page", "single file", "no server", "localStorage") gets a simple page whichever AI builds it. Each answer from
the AI on your computer may take up to 30 minutes (`BROWSER_AI_TIMEOUT_SECONDS`, default 1800). On a laptop with
8 GB of memory, `qwen2.5-coder:3b` was about 7 times faster than `qwen3:4b`, because it doesn't reason before
answering; keep the laptop on its charger, as it is much slower on battery.
When the AI on your computer changes a file of up to 250 lines, it writes the whole updated file instead of edit
blocks: small models can't keep to the edit-block format (one wrote the same blocks over and over until it was cut
off). You still see only the difference before anything is applied. If it sends back only the function it changed,
that function is put in place of the one with the same name (only when that is clearly safe; otherwise it is asked
again).

When the automatic check finds a problem in a change, the AI is shown the code around the line in question (small
models can't count lines) and gets up to 3 tries to fix it. A try that makes things worse is not kept. If problems
remain, or the AI stops answering partway, you still get the change: the page lists what the check found, and you
can press Try again or apply it anyway.

The automatic check also looks for two mistakes small models make that parse but stop a page when it runs: a
`const` that is changed later, and `classList.add('')` (an empty class name). If the AI on your computer loses touch
with this app for a moment (a dropped connection, a reload), a request waits up to 2 minutes for the tab to come back
(`BROWSER_AI_RECONNECT_SECONDS`) before it fails, and a finished answer is sent again if sending it fails.

The check also finds inline handlers such as `onclick="deleteHabit(1)"` (in HTML, or in HTML built inside a
JavaScript string) that call a function defined inside another function, such as a `DOMContentLoaded` callback, or
in a module script: the page can't reach it, so the click does nothing. It reports both lines, and the AI is told
to use addEventListener instead (every prompt that writes code says so). For a change, this counts in every file
the change writes, also when the mistake was already there.

"What it can do" on a project page ticks a feature only when its code was found: after a build, the AI names the
file and the function, element id or route that does each feature (one extra request), and the app checks that
the name really is in that file, again each time the page is opened. Features it can't confirm are shown without
a tick, as "not found in the code"; if the check couldn't run, nothing is ticked.

### Email confirmation and password reset (Brevo)

Set `BREVO_API_KEY` and `EMAIL_FROM_ADDRESS` (a sender address confirmed in Brevo; free plan: 300 emails a day).
Then a new account gets a "Confirm your email" link and can sign in only after opening it (it works for 24 hours;
"Send the confirmation email again" is on the sign-in page), and "Forgot password?" emails a one-time link that
works for 60 minutes. The answers never reveal whether an email has an account. Without these settings, sign-up
works as before, with no email step. Accounts that existed before this was added count as confirmed.

### Connect GitHub

People connect their own GitHub account (Settings → GitHub, or the button in "Send your changes to GitHub"). Then
they can open their private projects and send the AI's changes to GitHub, always as a new branch with a pull
request, after they confirm. Set it up once:

1. On GitHub: Settings → Developer settings → OAuth Apps → New OAuth App.
2. Homepage URL: your app's address, e.g. `https://ai-app-builder.onrender.com`.
   Authorization callback URL: the same address followed by `/api/github/oauth/callback`.
3. Register it, then "Generate a new client secret".
4. Set `GITHUB_OAUTH_CLIENT_ID` and `GITHUB_OAUTH_CLIENT_SECRET` (on Render: the service's Environment page).

The access token is stored encrypted with the person's account and is never shown, logged or given to the AI.
"Disconnect GitHub" deletes it and withdraws the permission on GitHub. Without these settings, the button is
hidden and a personal access token can be pasted instead.

### Demo mode

With `DEMO_AUTO_LOGIN=true`, the app uses a built-in demo user with no sign-in. This works on your own computer only.

---

## 🔌 API

Interactive docs: http://localhost:8000/docs. Full reference: [docs/API.md](docs/API.md).

### Generate

| Endpoint | Purpose |
|---|---|
| `POST /api/projects/generate` | Start a generation (returns `job_id` immediately) |
| `POST /api/projects/{id}/generate/clarify` | Answer clarification questions and continue |
| `POST /api/projects/{id}/generate/retry` | Resume a failed/cancelled run from its last completed stage |
| `GET /api/projects/{id}/generation` | Requirements, architecture, file plan, per-file status, validation report, run/test instructions |
| `GET /api/projects`, `GET /api/projects/{id}` | List / inspect projects |
| `GET /api/projects/{id}/files`, `.../files/content?path=` | Browse generated files |
| `GET /api/projects/{id}/conversations` | Prompt history |
| `DELETE /api/projects/{id}?confirm=<project name>` | Delete project and its files (explicit confirmation) |
| `GET /api/jobs`, `GET /api/jobs/{id}`, `GET /api/jobs/{id}/logs` | Job status and progress log |
| `GET /api/jobs/{id}/events` | Live progress (Server-Sent Events) |
| `POST /api/jobs/{id}/cancel` | Cancel a running job |

### GitHub

| Endpoint | Purpose |
|---|---|
| `POST /api/github/connect` | Validate URL, check access, choose branch, clone, analyse (background job). Body: `repository_url` (https or SSH, `/tree/<branch>` accepted), `branch`, `token`, `save_token`, `name`, `allow_external_ai`, `local_only`, `ai_summary` |
| `GET /api/github/{id}/status?check_remote=true` | Clone state, HEAD, local changes, recent commits; optionally whether GitHub has newer commits |
| `GET /api/github/{id}/structure?path=&max_depth=` | Directory tree with language and category per file |
| `GET /api/github/{id}/summary` | Structured analysis + AI narrative |
| `GET /api/github/{id}/file?path=` | Index entry for one file: functions, classes, components, imports, routes, models |
| `POST /api/github/{id}/reanalyze` | Re-scan the local clone (no network) |
| `DELETE /api/github/{id}/token` | Forget a saved token |

### Modify

| Endpoint | Purpose |
|---|---|
| `POST /api/projects/{id}/modify` | Start a modification (background job). Body: `prompt`, optional `provider`, `model`, `local_only` |
| `GET /api/projects/{id}/changes?status=` | List modifications |
| `GET /api/projects/{id}/changes/{mid}` | Plan, relevant files, per-file diffs and flags, validation report, warnings, `requires` |
| `GET /api/projects/{id}/changes/{mid}/diff` | The whole proposal as one unified diff (`text/x-diff`) |
| `POST /api/projects/{id}/changes/apply` | Apply a pending proposal: checkpoint tag + local commit. Body: `modification_id`, and `approve_deletions` / `approve_replacements` / `accept_validation_errors` when listed in `requires` |
| `POST /api/projects/{id}/changes/reject` | Discard a pending proposal |
| `POST /api/projects/{id}/changes/revert` | Restore the exact previous file contents, as a new local commit |
| `GET /api/projects/{id}/history?limit=` | Local git history, with the modification id of AI commits |
| `GET /api/projects/{id}/history/{commit}/diff` | Diff of one commit |

### Run, test and debug

| Endpoint | Purpose |
|---|---|
| `GET /api/projects/{id}/environment` | Execution backend status, detected components (Python/Node), commands, install steps |
| `POST /api/projects/{id}/install` | Install dependencies; needs `"approve": true` |
| `POST /api/projects/{id}/run` | Run the app or a script. Body: `command`, `args`, `port`, `timeout_seconds`, `component` |
| `POST /api/projects/{id}/test` | Run tests (`"kind": "lint"` runs the linter instead) |
| `GET /api/projects/{id}/status` | Active execution and the latest of each kind |
| `GET /api/projects/{id}/logs` | Execution history |
| `GET /api/projects/{id}/executions/{eid}` | One execution: output, exit code, parsed test results, error analysis |
| `GET /api/projects/{id}/executions/{eid}/log` | Full log file |
| `POST /api/projects/{id}/executions/{eid}/stop` | Stop it (kills the whole process tree / container) |
| `POST /api/projects/{id}/debug` | AI analyses a failed execution and proposes a fix (not applied) |

---

## 🧪 Testing

```powershell
cd backend
.venv\Scripts\python -m pytest              # unit tests (mocked AI, no network)
.venv\Scripts\python -m pytest -m integration -v -s   # LIVE tests against your configured providers
.venv\Scripts\python -m pytest -m integration -k live_generation -v -s   # LIVE end-to-end app generation (~10-25 AI requests)
.venv\Scripts\python -m pytest -m integration -k live_github -v -s       # LIVE clone + analysis of real public GitHub repositories
.venv\Scripts\python -m pytest -m integration -k live_modification -v -s # LIVE modify + apply + revert of a cloned repo (~10 AI requests)
.venv\Scripts\python -m pytest -m integration -k live_execution -v -s    # LIVE Docker + host execution, cloned repo tests, AI debug loop (~10 min)
```

Frontend tests (Vitest + Testing Library; the backend is faked, no network):

```powershell
cd frontend
npm test
```

Unit tests mock the provider HTTP APIs using their real response shapes.
Integration tests call the real providers and skip any that aren't configured.
GitHub unit tests clone a local fixture repository with real git (git's `insteadOf` maps the
github.com URL to it) and mock only the GitHub REST API.

---

## ☁️ Deployment

**Production mode** (one process, one address):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start.ps1 -Production
```

This builds the web app once (`npm run build`) and starts the backend with `SERVE_FRONTEND=true`,
so http://localhost:8000 serves the app, the API and the API docs together. The container form
(`docker compose up --build`, published on 127.0.0.1 only) is described in
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

`render.yaml` is included for Render: the Starter plan ($7, 512 MB), no disk, so accounts and projects are lost on
every restart and deploy (add a disk to keep them). Building big Next.js apps needs the Standard plan (2 GB).

---

## 🔧 Tech Stack

### 🧩 Languages
![Python](https://img.shields.io/badge/Python-blue?logo=python&logoColor=white)
![JavaScript](https://img.shields.io/badge/JavaScript-F7DF1E?logo=javascript&logoColor=white)

### ⚙️ Backend
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![Uvicorn](https://img.shields.io/badge/Uvicorn-499848)
![Pydantic](https://img.shields.io/badge/Pydantic-E92063?logo=pydantic&logoColor=white)
![SQLAlchemy](https://img.shields.io/badge/SQLAlchemy-D71F00?logo=sqlalchemy&logoColor=white)

### 🎨 Frontend
![React](https://img.shields.io/badge/React-20232A?logo=react&logoColor=white)
![Vite](https://img.shields.io/badge/Vite-646CFF?logo=vite&logoColor=white)

### 🧠 AI & LLMs
![Gemini](https://img.shields.io/badge/Gemini-8E75B2?logo=googlegemini&logoColor=white)
![Groq](https://img.shields.io/badge/Groq-f55036)
![Ollama](https://img.shields.io/badge/Ollama-black?logo=ollama&logoColor=white)
![OpenRouter](https://img.shields.io/badge/OpenRouter-6467F2)

### 🔍 Code Analysis
![Tree-sitter](https://img.shields.io/badge/Tree--sitter-green)
![GitPython](https://img.shields.io/badge/GitPython-F05032?logo=git&logoColor=white)

### 📊 Data & Storage
![SQLite](https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white)

### 🧰 Tools & Deployment
![Docker](https://img.shields.io/badge/Docker-2496ED?logo=docker&logoColor=white)
![Pytest](https://img.shields.io/badge/Pytest-0A9EDC?logo=pytest&logoColor=white)
![Vitest](https://img.shields.io/badge/Vitest-6E9F18?logo=vitest&logoColor=white)
![Render](https://img.shields.io/badge/Render-46E3B7?logo=render&logoColor=white)

---

## ⚠️ Limitations

- Output quality and speed depend on free-tier models and their daily quotas.
- Generated code is checked statically, which doesn't prove it works. Run its tests before relying on it.
- Without Docker, code runs with no network or filesystem isolation, so it needs explicit approval.
- One modification per project at a time, with at most 12 files each.
- The API, job worker and execution runner share one process on a single machine.

The full list is in [docs/KNOWN_LIMITATIONS.md](docs/KNOWN_LIMITATIONS.md).
