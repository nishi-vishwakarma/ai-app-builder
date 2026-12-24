# Deployment readiness (Phase 9)

**Status: ready to deploy, not deployed.** As the spec requires, nothing in this repository
publishes the app. There is no cloud configuration, no public tunnel, and no public port. Every
way of running the app below listens on **this computer only** (127.0.0.1).

This guide covers the three ways to run the app today, and what a future hosted deployment would
change. The core backend does not need rewriting for that.

## 1. Three ways to run it

| Mode | Command | Address | When to use it |
|---|---|---|---|
| Development | `scripts\start.ps1` | app on http://localhost:5173, API on :8000 | Changing the code (Vite reloads the page on save) |
| Production, single process | `scripts\start.ps1 -Production` | everything on http://localhost:8000 | Demos and everyday use: one process, one address |
| Container | `docker compose up --build` | everything on http://localhost:8000 | Trying the packaged form a server would run |

Add `-Port 8010` (script) or set `AIAB_PORT=8010` (compose) if port 8000 is already in use.

### Production, single process

`start.ps1 -Production` does four things:

1. Runs `npm run build` in `frontend\`, which writes `frontend\dist`.
2. Starts the backend with `SERVE_FRONTEND=true`.
3. Lets the backend answer `/api/...` (the API), `/docs` (the API docs), `/assets/...` (the built
   files), and every other path with the app page. The app does its own page routing, so a
   link like `/projects/3` works after a reload.
4. Leaves an unknown `/api/...` path as a real 404, so it never turns into the app page.

The code is in `backend/app/core/frontend.py`, and the tests in
`backend/tests/unit/test_serve_frontend.py`.

### Container

- `Dockerfile` makes the image in two stages: Node builds the web app, then a slim Python image
  holds the backend and the built app. It also includes `git` (for GitHub projects and change
  checkpoints) and Node.js (for running Node projects).
- The process runs as an unprivileged user (uid 10001).
- `docker-compose.yml`:
  - publishes the port as `127.0.0.1:8000:8000`, so other machines cannot reach it;
  - keeps all state (database, projects, generated secrets) in the `aiab-data` volume;
  - reads AI keys from `backend/.env` when the container starts. They are never copied into the
    image, because `.dockerignore` excludes every `.env`.
- **The Docker socket is deliberately not mounted.** Generated or imported code must never be
  able to control Docker. So in the container, project code runs with the restricted runner
  inside the container itself (`EXECUTION_BACKEND=host`). The app still asks for consent before
  each run, and the container is the isolation boundary.
- Demo auto sign-in is off in the container. It only trusts requests from the server's own
  machine, and inside a container no request looks like that. Create an account in the app.
- To use Ollama running on this computer from the container, the compose file points
  `OLLAMA_BASE_URL` at `http://host.docker.internal:11434`.

Useful commands:

```powershell
docker compose up --build -d      # build and start in the background
docker compose logs -f app        # follow the logs
docker compose down               # stop (the data volume is kept)
docker compose down -v            # stop AND delete all app data (asks nothing, so be sure)
```

## 2. Settings that matter for a real deployment

All settings are environment variables (see `backend/.env.example`).

| Setting | Development default | For a hosted deployment |
|---|---|---|
| `ENVIRONMENT` | `development` | `production`. The app then refuses to start without the two secrets below, and turns demo sign-in off whatever `DEMO_AUTO_LOGIN` says. |
| `JWT_SECRET_KEY` | generated into `data/.jwt_secret` | a long random value from a secret store |
| `CREDENTIAL_ENCRYPTION_KEY` | generated into `data/.credential_key` | a Fernet key from a secret store; it encrypts saved GitHub tokens |
| `DEMO_AUTO_LOGIN` | `true` in this computer's `.env` | `false` |
| `SERVE_FRONTEND` | `false` | `true` (or serve `frontend/dist` from the reverse proxy instead) |
| `CORS_ORIGINS` | the Vite addresses | only the real site address |
| `DATA_DIR`, `WORKSPACES_DIR` | under the project folder | a persistent disk |
| AI keys (`GEMINI_API_KEY`, `GROQ_API_KEY`, …) | `backend/.env` | the host's secret store; never in the image or the frontend |

The free-model rules are the same in every environment: paid endpoints are never used
automatically, and no request retries forever.

## 3. What a future hosted deployment would add (not done)

None of these steps are done here. Each one changes configuration or adds a piece next to the
current code; the backend's services stay as they are.

1. **HTTPS reverse proxy.** Put a proxy (for example nginx or Caddy on your own server) in front
   of the container for TLS. Keep the container port private and point the proxy at it.
2. **Separate worker processes.** Background work (building, importing, changes, test runs)
   runs today in the backend's built-in worker (`LocalJobRunner`), with job state in SQLite
   (`JobStore`). Every service submits work through that runner interface. A Redis/RQ runner
   with the same interface can replace it so that workers run in their own processes, and no
   service code changes. Until then, run **one** backend process: two would each run their own
   worker over the same SQLite database.
3. **Database.** SQLite suits a single server. Several app servers would need a server
   database. Access goes through SQLAlchemy and Alembic, but the migrations have only been
   tested on SQLite, so test them on the new database first.
4. **Sandbox host for project code.** In production, run user projects on a separate, isolated
   execution host or VM, or in a rootless container runtime. Never give the web process the host
   Docker socket. The Docker settings already harden each container (no network by default,
   read-only root, dropped capabilities, memory/CPU/PID limits); see `docs/ARCHITECTURE.md`.
5. **Accounts.** Keep demo mode off. Add email verification and password reset before
   opening sign-up to the public.
6. **Backups.** Back up `DATA_DIR`, which holds the database and the generated secrets, and
   `WORKSPACES_DIR`, which holds the projects.

## 4. Checklist before any public deployment

- [ ] `ENVIRONMENT=production`, with both secrets set from a secret store
- [ ] `DEMO_AUTO_LOGIN=false`
- [ ] HTTPS only; the container port is not exposed directly
- [ ] `CORS_ORIGINS` is the real site only
- [ ] One backend process, or a worker split (section 3.2)
- [ ] Project code runs on an isolated execution host; no Docker socket in the web container
- [ ] Backups scheduled for the data and workspaces volumes
- [ ] The paid-endpoint and consent rules re-checked against the provider terms in force at the time

## Hosting on Render (added 2026-12-22, at the user's request)

The user chose to put the app online on Render, overriding the original "local only" rule. It started on the
free plan; since 2026-12-24 `render.yaml` describes one **Starter** web service (0.5 CPU, 512 MB, $7/month) without a disk,
built from the `Dockerfile`.

**Steps (done once, by the account owner):**
1. Sign in at https://dashboard.render.com with GitHub and allow access to the private repository
   `nishi-0212/ai-app-builder`.
2. **New → Blueprint**, pick the repository, and confirm. Render reads `render.yaml`.
3. When asked, paste `GEMINI_API_KEY` and `GROQ_API_KEY` (they live only in Render's dashboard).
   `JWT_SECRET_KEY` and `CREDENTIAL_ENCRYPTION_KEY` are generated by Render.
4. Wait for the first build (several minutes). The link looks like `https://ai-app-builder.onrender.com`.
   Every push to `main` redeploys.

**What is different online:**
- `ENVIRONMENT=production`, demo sign-in off: visitors create an account (sign-up is open).
- No Docker inside Render, so project code runs with the restricted runner (each run asks first).
- Starter plan: no sleeping, but no disk (the user chose not to pay for one), so accounts, projects and
  connected GitHub accounts are lost on every restart and deploy; 512 MB of memory, so one job and one running
  app at a time, and no Next.js builds (those need the Standard plan, 2 GB).
- Anyone who signs up uses the owner's Gemini/Groq free quota (the per-user daily limits in
  `MAX_GENERATIONS_PER_DAY` and `MAX_MODIFICATIONS_PER_DAY` still apply).

**Keeping accounts and projects after a restart (needs a paid plan and a disk, about $0.25 per GB a month):**
Render's free plan has no persistent disk: everything the app stores in `/data` (database, projects,
saved AI pauses) is lost on every restart and deploy. The app now says so in its log at start-up
(`DATA WILL BE LOST ON RESTART: ...`) and in `/api/health` (`storage.persistent`).
To keep the data:
1. In the Render dashboard, open the service → **Settings → Instance Type**, and pick a paid type.
   A persistent disk needs at least the 512 MB paid type; building Next.js projects needs the 2 GB type
   (see "Memory" below).
2. **Disks → Add Disk**: name `data`, mount path **`/data`** (exactly this path: the app stores everything
   there), size 1 GB is plenty to start. Render bills disks at $0.25 per GB per month.
3. Save. Render redeploys; after that, restarts and deploys keep accounts and projects.
   Or uncomment the `disk:` block in `render.yaml` and change `plan:` there instead.
Check the current prices at https://render.com/pricing before choosing.

**Memory:** the server and the projects it builds and runs share one instance. On 512 MB a small
Python or plain JavaScript app runs, but `next build` (Next.js) needs roughly 1 to 1.5 GB more. The app
now stops a build that would use up the server's memory ("This project needs more memory than this
server has") instead of letting the whole server crash. For Next.js projects, use the 2 GB instance type.
