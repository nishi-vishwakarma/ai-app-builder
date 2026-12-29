"""The "simple page" kind of app: one page that runs in the browser, for descriptions that ask for it and for builds
by the AI on the person's own computer (small models cannot reliably write a server, a database and tests)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.services.generation.app_shape import SIMPLE_PAGE, WEB_APP, choose_shape
from app.services.generation.file_planner import finalize_manifest
from app.schemas.generation import ArchitecturePlan, FileManifest
from tests.fakes import FakeAI
from tests.unit.test_generation_pipeline import Script, wait_for_job

SIMPLE_MARK = "ONE simple web page"

PAGE_PROMPT = "Build a Daily Water Tracker. One single file, plain HTML, CSS and JavaScript, no server, saved in localStorage."

PAGE_REQUIREMENTS = {
    "is_software_request": True, "app_name": "Water Tracker", "category": "web application",
    "summary": "Counts the glasses of water drunk today.", "functional_requirements": ["Add a glass", "Reset today"],
    "non_functional_requirements": [], "ambiguities": [],
}
# A small model may still design (and plan) a server: the plan keeps only the page's files.
PAGE_ARCHITECTURE = {
    "technical_specification": "A page.", "architecture_overview": "index.html with app.js",
    "stack": {"language": "javascript", "backend": "fastapi", "frontend": "html", "database": "sqlite", "testing": "pytest"},
    "dependencies": {"python": ["fastapi>=0.110"]}, "run_instructions": [], "test_instructions": [],
}
PAGE_MANIFEST = {
    "entry_point": "main.py",
    "files": [
        {"path": "main.py", "file_type": "python", "purpose": "server", "generation_order": 0},
        {"path": "requirements.txt", "file_type": "text", "purpose": "deps", "generation_order": 0},
        {"path": "tests/test_main.py", "file_type": "python", "purpose": "tests", "generation_order": 5},
        {"path": "index.html", "file_type": "html", "purpose": "the page", "generation_order": 1},
        {"path": "style.css", "file_type": "css", "purpose": "looks", "generation_order": 2},
        {"path": "app.js", "file_type": "javascript", "purpose": "behaviour", "generation_order": 3},
        {"path": "README.md", "file_type": "markdown", "purpose": "how to use it", "generation_order": 9,
         "depends_on": ["index.html", "app.js"]},
    ],
}
PAGE_CODE = {
    "index.html": '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<title>Water</title>\n'
                  '<link rel="stylesheet" href="style.css">\n<script src="app.js" defer></script>\n</head>\n<body>\n'
                  '<h1>Daily Water Tracker</h1>\n<p id="count">0</p>\n<button id="add">+1 glass</button>\n'
                  '</body>\n</html>\n',
    "style.css": "body { font-family: sans-serif; }\n#count { font-size: 2rem; }\n",
    "app.js": "const count = document.getElementById('count');\nconst add = document.getElementById('add');\n"
              "let n = Number(localStorage.getItem('glasses') || 0);\ncount.textContent = String(n);\n"
              "add.addEventListener('click', () => {\n  n += 1;\n  localStorage.setItem('glasses', String(n));\n"
              "  count.textContent = String(n);\n});\n",
    "README.md": "Counts your glasses of water.\n\n## How to use it\n\n1. Press **+1 glass**.\n",
    # never asked for: the server and its tests are left out of the plan
    "main.py": "raise SystemExit('not wanted')\n", "requirements.txt": "fastapi\n", "tests/test_main.py": "x = 1\n",
}


@pytest.fixture
def page_script(fake_ai: FakeAI) -> Script:
    s = Script()
    s.requirements, s.architecture, s.manifest, s.code = PAGE_REQUIREMENTS, PAGE_ARCHITECTURE, PAGE_MANIFEST, dict(PAGE_CODE)
    fake_ai.responder = s
    return s


def test_a_one_page_request_builds_only_the_page(client: TestClient, auth_headers: dict, page_script: Script) -> None:
    response = client.post("/api/projects/generate", json={"prompt": PAGE_PROMPT}, headers=auth_headers)
    assert response.status_code == 202, response.text
    started = response.json()
    job = wait_for_job(client, auth_headers, started["job_id"])
    assert job["status"] == "succeeded", job

    # every step was told to build one simple page
    assert page_script.prompts and all(SIMPLE_MARK in p for p in page_script.prompts if "FeatureCheck" not in p)
    # the server, its dependencies and its tests were never written
    assert not any(k in page_script.calls for k in ("code:main.py", "code:requirements.txt", "code:tests/test_main.py"))
    pid = started["project"]["id"]
    gen = client.get(f"/api/projects/{pid}/generation", headers=auth_headers).json()
    assert sorted(f["path"] for f in gen["files"]) == ["README.md", "app.js", "index.html", "style.css"]
    detail = client.get(f"/api/projects/{pid}", headers=auth_headers).json()
    root = Path(detail["path"]) if detail.get("path") else None
    if root is not None:
        assert (root / "index.html").is_file() and not (root / "main.py").exists()
    # it opens in the preview straight away, with nothing to start
    preview = client.get(f"/api/projects/{pid}/preview", headers=auth_headers).json()
    assert preview["static_url"] and preview["web_app"] is None


def test_an_ordinary_request_is_still_a_full_web_app(client: TestClient, auth_headers: dict, fake_ai: FakeAI) -> None:
    s = Script()
    fake_ai.responder = s
    started = client.post("/api/projects/generate", json={"prompt": "A to-do list app with a FastAPI backend and tests."},
                          headers=auth_headers).json()
    wait_for_job(client, auth_headers, started["job_id"])
    assert s.prompts and not any(SIMPLE_MARK in p for p in s.prompts)


@pytest.mark.parametrize(("prompt", "local_only", "shape"), [
    (PAGE_PROMPT, False, SIMPLE_PAGE),                                  # asked for in words
    ("A quiz page, no server needed, nothing to install", False, SIMPLE_PAGE),
    ("A habit tracker for my family", True, SIMPLE_PAGE),               # the AI on the person's computer builds
    ("A habit tracker for my family", False, WEB_APP),                  # a cloud AI builds: the full app
    ("A todo app with a FastAPI backend and SQLite", True, WEB_APP),     # a server asked for: kept, even locally
    ("A shop where customers can sign in and see their orders", True, WEB_APP),
    ("A notes app with a React frontend and a Node.js API", True, WEB_APP),
])
def test_which_kind_of_app(prompt: str, local_only: bool, shape: str) -> None:
    assert choose_shape(prompt, local_only=local_only) == shape


def test_a_page_plan_without_a_page_is_refused() -> None:
    from app.services.generation.file_planner import PlanningError

    manifest = FileManifest.model_validate({"entry_point": "main.py", "files": [
        {"path": "main.py", "file_type": "python", "purpose": "server"}]})
    with pytest.raises(PlanningError):
        finalize_manifest(manifest, ArchitecturePlan.model_validate(PAGE_ARCHITECTURE), max_files=10, shape=SIMPLE_PAGE)


def test_page_plan_drops_dependencies() -> None:
    files, warnings = finalize_manifest(FileManifest.model_validate(PAGE_MANIFEST),
                                        ArchitecturePlan.model_validate(PAGE_ARCHITECTURE), max_files=10, shape=SIMPLE_PAGE)
    assert [f.path for f in files][-1] == "README.md"  # written last, after the page
    assert {f.path for f in files} == {"index.html", "style.css", "app.js", "README.md"}  # no requirements.txt added back
    assert any("Left out" in w for w in warnings)
    assert json.dumps(warnings)  # plain strings
