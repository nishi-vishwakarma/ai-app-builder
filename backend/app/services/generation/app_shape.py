"""The shapes a new application takes: a web app with a backend and a frontend, or one simple page.

Shared by the requirement, architecture, file-planning and code-writing prompts, so they all agree.
The web app is chosen because it starts with one command, opens in the preview frame, and needs no build step.
The simple page opens in the preview straight away and is small enough for the AI on a person's own computer.
"""

import re

WEB_APP_SHAPE = """Every application is a complete web application with a backend AND a frontend, used in a browser.
Never build a command-line tool, a script that only prints, or an API without pages: if the description asks for
one (e.g. "for the command line", "a Python tool", "a web API"), build the same features as a web app instead,
with pages and buttons for everything the user would have typed.
The shape (keep to it exactly):
- Backend: Python FastAPI in main.py at the project root, with `app = FastAPI(...)`. It is started as
  `uvicorn main:app` with the host and port given to it; never hardcode a port and never call uvicorn.run
  outside an `if __name__ == "__main__":` block.
- JSON API under /api/... (e.g. GET /api/tasks, POST /api/tasks, PATCH /api/tasks/{id}, DELETE /api/tasks/{id}),
  with Pydantic models for request bodies and proper HTTP status codes and error messages.
- Data is stored on the server in SQLite (the standard library sqlite3 module, a file such as data.db next to
  main.py, created at startup), never only in the browser. The browser's localStorage may not be kept.
- Frontend: plain HTML, CSS and JavaScript (no build step, no React, no npm) in static/index.html,
  static/style.css and static/app.js. main.py serves static/index.html at GET / (FileResponse) and mounts
  StaticFiles at /static. Pages refer to "/static/style.css" and "/static/app.js".
- Keep every file small enough to write in one answer (about 300 lines at most). If the frontend script would
  be longer, split it into several files (e.g. static/api.js for the API calls and static/app.js for the page),
  each loaded with its own <script> tag in order; split long CSS the same way.
- static/app.js calls the API with fetch("/api/...") and JSON, updates the page without reloading, shows
  loading, empty and error states, and validates input before sending it.
- The page looks finished and modern: a clear layout, readable typography, spacing, hover and focus states,
  and it works on a phone (responsive CSS). Every feature in the requirements has a visible control.
- requirements.txt lists fastapi, uvicorn, and every other package used; tests use pytest with
  fastapi.testclient.TestClient, which needs httpx in requirements.txt.
- Tests (tests/test_main.py) call the API through TestClient and check that GET / returns the page; they use
  a temporary database (e.g. an environment variable for the database path, set in the test) so they never
  touch the real data.
- README.md is shown to the user on the app's overview page, so write it for a person using the app, not a
  developer. Start with one sentence on what the app is for, then "## How to use it": short numbered steps
  naming the actual buttons, fields and pages (e.g. "Type a task in **What needs to be done?** and press
  **Add Task**"), covering every feature. Then "## Good to know" (where data is kept, limits). Only then
  "## Run it yourself" with the install and start commands and "## Tests" with the test command.
  In the file plan README.md is written LAST: it depends_on static/index.html, static/app.js and main.py and
  has the highest generation_order, so it describes the finished pages."""

# The second shape: one simple page that runs entirely in the browser. Used when the description asks for it, or
# when only the AI on the person's computer builds (small local models cannot reliably write a server, a database
# and tests, but can write a page). It is stated AFTER each stage's own rules and overrides them where they differ.
WEB_APP = "web_app"
SIMPLE_PAGE = "simple_page"

SIMPLE_PAGE_SHAPE = """Every application is ONE simple web page that runs entirely in the browser: no server, no
database, nothing to install. This shape overrides any rule above about servers, backends, dependency files, tests,
entry points or run commands.
The shape (keep to it exactly):
- Files at the project root, and only these: index.html, style.css, app.js and README.md. A very small app may
  put its CSS and JavaScript inside index.html instead. Never main.py, requirements.txt, package.json, a tests
  folder or any backend code. No dependencies (Python or Node) and no automated tests.
- index.html links "style.css" and "app.js" with relative paths (never starting with "/") and loads app.js with
  <script src="app.js" defer></script>.
- Plain HTML, CSS and JavaScript only: no frameworks, no libraries, no CDN links, no build step, no import or
  export statements, and no fetch() to a server.
- Data is saved in the browser with localStorage (JSON.stringify / JSON.parse inside try/catch, with a safe default
  when nothing is saved yet or the saved data cannot be read).
- If the description asks for things that need a server (accounts, sign-in, sharing data between people or
  devices, email), keep the data in this browser instead and say so in the README under "## Good to know".
- Every feature in the requirements has a visible control. Validate input before using it and show messages on
  the page (never alert()); show an empty state when there is nothing to list.
- Use addEventListener, never inline onclick: attach every event handler in app.js, also for elements app.js
  creates (attach it right after creating the element), never with an onclick (or other on...) attribute.
- The page looks finished and modern: a clear layout, readable typography, spacing, hover and focus states, and
  it works on a phone (responsive CSS).
- Keep every file small enough to write in one answer (about 300 lines at most).
- The entry point is index.html. run_instructions: ["Open index.html in a web browser"]; test_instructions: [].
  The architecture has no backend_modules, no database_schema and no api_endpoints; stack.backend is "none" and
  stack.database is "localStorage".
- README.md is shown to the user on the app's overview page, so write it for a person using the app: one sentence
  on what the app is for, then "## How to use it": short numbered steps naming the actual buttons and fields,
  covering every feature, then "## Good to know" (the data is kept in this browser only; clearing the browser's
  data removes it). In the file plan README.md is written LAST: it depends_on index.html (and app.js) and has
  the highest generation_order."""

SIMPLE_PAGE_FILES = (".html", ".htm", ".css", ".js", ".md")

_ASKS_SIMPLE = re.compile(
    r"\b(?:single|one)[- ](?:file|page|html)\b|\bindex\.html\b|\bno (?:server|backend|back-end|database)\b|"
    r"\bwithout (?:a |any )?(?:server|backend|back-end|database)\b|\blocalstorage\b|\bstatic (?:page|site|website)\b|"
    r"\bplain html\b|\bonly html\b|\bhtml,? css(?:,? and| &)? (?:js|javascript)\b(?! *(?:frontend|front-end|front end))",
    re.I)
_ASKS_SERVER = re.compile(
    r"\b(?:fastapi|flask|django|express|node\.?js|python|backend|back-end|server|database|sqlite|postgres\w*|mysql|"
    r"mongo\w*|api|sign[- ]?in|log[- ]?in|accounts?|users? can register)\b", re.I)
_NEGATED_SERVER = re.compile(r"\b(?:no|without(?: a| any)?|not need(?:s|ing)?(?: a| any)?)\s+(?:a |any )?"
                             r"(?:server|backend|back-end|database|api)\b", re.I)


def choose_shape(prompt: str, *, local_only: bool) -> str:
    """The shape of a new app: a simple page when the description asks for one, or when only the AI on the person's
    computer builds and the description does not ask for a server; otherwise the full web app."""
    if _ASKS_SIMPLE.search(prompt):
        return SIMPLE_PAGE
    if local_only and not _ASKS_SERVER.search(_NEGATED_SERVER.sub(" ", prompt)):
        return SIMPLE_PAGE
    return WEB_APP


def shape_rules(shape: str | None) -> str:
    return SIMPLE_PAGE_SHAPE if shape == SIMPLE_PAGE else WEB_APP_SHAPE
