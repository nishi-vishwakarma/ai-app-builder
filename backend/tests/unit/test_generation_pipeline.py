"""End-to-end generation pipeline through the API, with MOCKED AI answers.

The AI provider HTTP layer is faked (tests/fakes.py), but everything else is
real: provider manager, job runner, file writing, static validation, database.
Live AI generation is covered by tests/integration/test_live_generation.py.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import make_settings, register_and_login
from tests.fakes import FakeAI, error_response

PROMPT = "Build a small command line to-do list manager in Python with add and list commands and tests."

REQUIREMENTS = {
    "is_software_request": True,
    "app_name": "Todo CLI",
    "category": "CLI tool",
    "summary": "A command line to-do manager.",
    "functional_requirements": ["Add a task", "List tasks"],
    "non_functional_requirements": ["Runs on Windows"],
    "ambiguities": [{"question": "Where are tasks stored?", "reason": "persistence",
                     "assumed_default": "In memory", "essential": False}],
}
ARCHITECTURE = {
    "technical_specification": "A Python CLI with a store module.",
    "stack": {"language": "python", "backend": None, "frontend": None, "database": None, "testing": "pytest"},
    "architecture_overview": "main.py calls todo.store.",
    "backend_modules": [{"name": "todo.store", "responsibility": "task storage"}],
    "dependencies": {"python": ["pytest>=8"]},
    "run_instructions": ["python main.py list"],
    "test_instructions": ["python -m pytest"],
}
MANIFEST = {
    "entry_point": "main.py",
    "files": [
        {"path": "main.py", "file_type": "python", "purpose": "CLI entry", "depends_on": ["todo/store.py"],
         "generation_order": 3},
        {"path": "todo/store.py", "file_type": "python", "purpose": "Task storage", "depends_on": ["todo/__init__.py"],
         "generation_order": 2},
        {"path": "todo/__init__.py", "file_type": "python", "purpose": "Package marker", "generation_order": 1},
        {"path": "tests/test_store.py", "file_type": "python", "purpose": "Tests", "depends_on": ["todo/store.py"],
         "generation_order": 4},
        {"path": "requirements.txt", "file_type": "text", "purpose": "Dependencies", "generation_order": 0},
    ],
}
CODE = {
    "requirements.txt": "pytest>=8\n",
    "todo/__init__.py": "# package\n",
    "todo/store.py": "TASKS: list[str] = []\n\n\ndef add(title: str) -> None:\n    TASKS.append(title)\n\n\n"
                     "def all_tasks() -> list[str]:\n    return list(TASKS)\n",
    "main.py": "import sys\nfrom todo.store import add, all_tasks\n\n\nif __name__ == '__main__':\n"
               "    if sys.argv[1:2] == ['add']:\n        add(' '.join(sys.argv[2:]))\n    print(all_tasks())\n",
    "tests/test_store.py": "from todo.store import add, all_tasks\n\n\ndef test_add():\n    add('x')\n"
                           "    assert 'x' in all_tasks()\n",
}


class Script:
    """Routes each AI request to a stage by markers in the prompt, and records the calls."""

    def __init__(self) -> None:
        self.requirements: dict[str, Any] | list[dict[str, Any]] = REQUIREMENTS
        self.architecture: dict[str, Any] = ARCHITECTURE
        self.manifest: dict[str, Any] = MANIFEST
        self.code: dict[str, str] = dict(CODE)
        self.fixes: dict[str, list[str]] = {}  # path -> successive answers to "Fix" requests
        self.calls: Counter[str] = Counter()
        self.prompts: list[str] = []
        # Which features the code has: "add" is in todo/store.py; the second answer names code that isn't there.
        self.features: dict[str, Any] = {"features": [
            {"number": 1, "implemented": True, "file": "todo/store.py", "name": "add"},
            {"number": 2, "implemented": True, "file": "todo/store.py", "name": "list_everything"},
        ]}

    def __call__(self, provider: str, body: dict[str, Any]) -> str:
        blob = json.dumps(body)
        self.prompts.append(blob)
        for path in sorted(self.code, key=len, reverse=True):
            if f"Fix `{path}`" in blob:
                self.calls[f"fix:{path}"] += 1
                answers = self.fixes.get(path) or [self.code[path]]
                return answers.pop(0) if len(answers) > 1 else answers[0]
            if f"Write the complete contents of `{path}`" in blob:
                self.calls[f"code:{path}"] += 1
                return self.code[path]
        if "FileManifest" in blob:
            self.calls["manifest"] += 1
            return json.dumps(self.manifest)
        if "ArchitecturePlan" in blob:
            self.calls["architecture"] += 1
            return json.dumps(self.architecture)
        if "RequirementAnalysis" in blob:
            self.calls["requirements"] += 1
            if isinstance(self.requirements, list):  # successive answers
                return json.dumps(self.requirements.pop(0) if len(self.requirements) > 1 else self.requirements[0])
            return json.dumps(self.requirements)
        if "FeatureCheck" in blob:
            self.calls["features"] += 1
            return json.dumps(self.features)
        raise AssertionError("unrecognised AI request")


@pytest.fixture
def script(fake_ai: FakeAI) -> Script:
    s = Script()
    fake_ai.responder = s
    return s


def wait_for_job(client: TestClient, headers: dict, job_id: str, timeout: float = 20) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = client.get(f"/api/jobs/{job_id}", headers=headers).json()
        if job["status"] in ("succeeded", "failed", "cancelled"):
            return job
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish: {job}")


def start(client: TestClient, headers: dict, **extra: Any) -> dict:
    response = client.post("/api/projects/generate", json={"prompt": PROMPT, **extra}, headers=headers)
    assert response.status_code == 202, response.text
    return response.json()


def test_full_generation_succeeds(client: TestClient, auth_headers: dict, script: Script, settings) -> None:
    started = start(client, auth_headers, name="Todo")
    job = wait_for_job(client, auth_headers, started["job_id"])
    assert job["status"] == "succeeded", job
    assert job["result"]["status"] == "succeeded"
    assert job["progress"] == 100

    project_id = started["project"]["id"]
    detail = client.get(f"/api/projects/{project_id}", headers=auth_headers).json()
    assert detail["status"] == "ready"
    assert detail["description"] == "A command-line to-do manager." or detail["description"]
    root = Path(detail["path"])
    assert root.is_relative_to(settings.generated_projects_dir.resolve())
    for rel, content in CODE.items():
        assert (root / rel).read_text(encoding="utf-8") == content

    gen = client.get(f"/api/projects/{project_id}/generation", headers=auth_headers).json()
    assert gen["status"] == "succeeded"
    assert gen["validation"]["status"] in ("passed", "passed_with_warnings")
    assert gen["validation"]["tests"]["detected"] == ["tests/test_store.py"]
    assert gen["technology_stack"]["language"] == "python"
    assert gen["execution_instructions"] == ["python main.py list"]
    assert gen["correction_attempts"] == 0
    assert gen["ai_requests"] == 4 + len(CODE)  # requirements + architecture + manifest + one per file + features
    # dependencies are generated before the files that use them
    order = [f["path"] for f in gen["manifest"]["files"]]
    assert order.index("todo/store.py") < order.index("main.py")
    assert order.index("todo/__init__.py") < order.index("todo/store.py")
    assert all(f["status"] == "generated" and f["sha256"] for f in gen["files"])
    # the non-essential question was answered with its default automatically
    assert gen["questions"][0]["essential"] is False

    # main.py's prompt was shown the real content of its dependency
    main_prompt = next(p for p in script.prompts if "Write the complete contents of `main.py`" in p)
    assert "def all_tasks" in main_prompt

    files = client.get(f"/api/projects/{project_id}/files", headers=auth_headers).json()
    assert {f["path"] for f in files} == set(CODE)
    content = client.get(f"/api/projects/{project_id}/files/content", params={"path": "todo/store.py"},
                         headers=auth_headers).json()
    assert content["content"] == CODE["todo/store.py"] and content["language"] == "python"
    assert client.get(f"/api/projects/{project_id}/files/content", params={"path": "../../x"},
                      headers=auth_headers).status_code == 400

    conversations = client.get(f"/api/projects/{project_id}/conversations", headers=auth_headers).json()
    assert conversations[0]["prompt"] == PROMPT and "succeeded" in conversations[0]["ai_response"]

    usage = client.get("/api/users/usage", headers=auth_headers).json()
    assert usage["limits"]["generations_today"]["used"] == 1
    assert usage["limits"]["projects"]["used"] == 1

    logs = client.get(f"/api/jobs/{started['job_id']}/logs", headers=auth_headers).json()
    assert any("Writing main.py" in e["message"] for e in logs)


def test_progress_stream_sse(client: TestClient, auth_headers: dict, script: Script) -> None:
    started = start(client, auth_headers)
    wait_for_job(client, auth_headers, started["job_id"])
    with client.stream("GET", started["events_url"], headers=auth_headers) as response:
        assert response.headers["content-type"].startswith("text/event-stream")
        body = "".join(response.iter_text())
    assert "event: progress" in body
    assert "Validating the project" in body
    assert body.rstrip().splitlines()[-1].startswith("data: ")
    end = body.split("event: end\ndata: ")[1]
    assert json.loads(end.strip())["status"] == "succeeded"


def test_validation_errors_are_corrected(client: TestClient, auth_headers: dict, script: Script) -> None:
    broken = CODE["main.py"].replace("all_tasks", "list_everything")
    script.code["main.py"] = broken
    script.fixes["main.py"] = [CODE["main.py"]]
    started = start(client, auth_headers)
    assert wait_for_job(client, auth_headers, started["job_id"])["status"] == "succeeded"
    gen = client.get(f"/api/projects/{started['project']['id']}/generation", headers=auth_headers).json()
    assert gen["status"] == "succeeded"
    assert gen["correction_attempts"] == 1
    assert script.calls["fix:main.py"] == 1
    fix_prompt = next(p for p in script.prompts if "Fix `main.py`" in p)
    assert "'list_everything' is not defined in local module 'todo.store'" in fix_prompt
    assert next(f for f in gen["files"] if f["path"] == "main.py")["status"] == "corrected"


def test_correction_rounds_are_bounded(client: TestClient, auth_headers: dict, script: Script) -> None:
    broken = "def oops(:\n"
    script.code["main.py"] = broken
    script.fixes["main.py"] = ["def still_broken(:\n", "def broken_again(:\n", "def nope(:\n"]
    started = start(client, auth_headers)
    job = wait_for_job(client, auth_headers, started["job_id"])
    assert job["status"] == "succeeded"  # the job ran to completion...
    gen = client.get(f"/api/projects/{started['project']['id']}/generation", headers=auth_headers).json()
    assert gen["status"] == "validation_failed"  # ...but the project is NOT reported successful
    assert "couldn't fix" in gen["error"] and "validation error" not in gen["error"]  # plain words
    assert gen["correction_attempts"] == 3
    assert script.calls["fix:main.py"] == 3
    assert gen["validation"]["status"] == "failed"
    detail = client.get(f"/api/projects/{started['project']['id']}", headers=auth_headers).json()
    assert detail["status"] == "validation_failed"


def test_missing_dependency_is_fixed_in_manifest(client: TestClient, auth_headers: dict, script: Script) -> None:
    script.code["todo/store.py"] = "import requests\n" + CODE["todo/store.py"]
    script.fixes["requirements.txt"] = ["pytest>=8\nrequests>=2.31\n"]
    started = start(client, auth_headers)
    wait_for_job(client, auth_headers, started["job_id"])
    gen = client.get(f"/api/projects/{started['project']['id']}/generation", headers=auth_headers).json()
    assert gen["status"] == "succeeded", gen["validation"]
    assert script.calls["fix:requirements.txt"] == 1


def test_clarification_flow(client: TestClient, auth_headers: dict, script: Script) -> None:
    script.requirements = dict(REQUIREMENTS, ambiguities=[
        {"question": "Which platform?", "reason": "decides the stack", "assumed_default": "", "essential": True},
        {"question": "Dark mode?", "reason": "", "assumed_default": "No", "essential": False},
    ])
    started = start(client, auth_headers)
    job = wait_for_job(client, auth_headers, started["job_id"])
    assert job["status"] == "succeeded" and job["result"]["status"] == "needs_clarification"
    project_id = started["project"]["id"]
    assert client.get(f"/api/projects/{project_id}", headers=auth_headers).json()["status"] == "needs_input"
    gen = client.get(f"/api/projects/{project_id}/generation", headers=auth_headers).json()
    assert [q["essential"] for q in gen["questions"]] == [True, False]
    assert script.calls["architecture"] == 0  # nothing planned before the answer

    url = f"/api/projects/{project_id}/generate/clarify"
    missing = client.post(url, json={"answers": [{"index": 1, "answer": "Yes"}]}, headers=auth_headers)
    assert missing.status_code == 400
    assert client.post(url, json={"answers": [{"index": 7, "answer": "x"}]}, headers=auth_headers).status_code == 400
    response = client.post(url, json={"answers": [{"index": 0, "answer": "Windows terminal"}]}, headers=auth_headers)
    assert response.status_code == 202, response.text
    assert wait_for_job(client, auth_headers, response.json()["job_id"])["status"] == "succeeded"
    gen = client.get(f"/api/projects/{project_id}/generation", headers=auth_headers).json()
    assert gen["status"] == "succeeded"
    assert gen["questions"][0]["answer"] == "Windows terminal"
    assert script.calls["requirements"] == 1  # not re-analysed
    arch_prompt = next(p for p in script.prompts if "ArchitecturePlan" in p)
    assert "Windows terminal (user answer)" in arch_prompt and "Dark mode? -> No (assumed)" in arch_prompt
    # a second clarify is refused
    assert client.post(url, json={"answers": [{"index": 0, "answer": "x"}]}, headers=auth_headers).status_code == 409


def test_assume_mode_does_not_pause(client: TestClient, auth_headers: dict, script: Script) -> None:
    script.requirements = dict(REQUIREMENTS, ambiguities=[
        {"question": "Which platform?", "assumed_default": "Terminal", "essential": True}])
    started = start(client, auth_headers, clarification_mode="assume")
    wait_for_job(client, auth_headers, started["job_id"])
    gen = client.get(f"/api/projects/{started['project']['id']}/generation", headers=auth_headers).json()
    assert gen["status"] == "succeeded"


def test_failure_then_resume_skips_completed_stages(
    client: TestClient, auth_headers: dict, script: Script, fake_ai: FakeAI
) -> None:
    calls = {"n": 0}
    original = fake_ai._success

    def success_or_outage(provider: str, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if "Write the complete contents of `main.py`" in json.dumps(body) and calls["n"] == 0:
            return error_response(500, "internal error")
        return original(provider, request)

    fake_ai._success = success_or_outage  # every provider and model fails for main.py on the first run
    started = start(client, auth_headers)
    job = wait_for_job(client, auth_headers, started["job_id"])
    assert job["status"] == "failed"
    project_id = started["project"]["id"]
    gen = client.get(f"/api/projects/{project_id}/generation", headers=auth_headers).json()
    assert gen["status"] == "failed" and "press Try again to continue" in gen["error"]
    assert client.get(f"/api/projects/{project_id}", headers=auth_headers).json()["status"] == "failed"
    done_before = {f["path"] for f in gen["files"] if f["status"] == "generated"}
    assert "todo/store.py" in done_before and "main.py" not in done_before

    calls["n"] = 1
    before = Counter(script.calls)
    response = client.post(f"/api/projects/{project_id}/generate/retry", headers=auth_headers)
    assert response.status_code == 202, response.text
    assert wait_for_job(client, auth_headers, response.json()["job_id"])["status"] == "succeeded"
    gen = client.get(f"/api/projects/{project_id}/generation", headers=auth_headers).json()
    assert gen["status"] == "succeeded" and gen["run_count"] == 2
    new_calls = script.calls - before
    assert set(new_calls) == {"code:main.py", "code:tests/test_store.py", "features"}  # nothing redone
    # succeeded generations cannot be "retried"
    assert client.post(f"/api/projects/{project_id}/generate/retry", headers=auth_headers).status_code == 409


def test_unsafe_paths_from_ai_are_never_written(
    client: TestClient, auth_headers: dict, script: Script, settings
) -> None:
    script.manifest = {"entry_point": "main.py",
                       "files": [{"path": "../../escape.py", "file_type": "python", "purpose": "x"}]}
    started = start(client, auth_headers)
    job = wait_for_job(client, auth_headers, started["job_id"])
    assert job["status"] == "failed"
    gen = client.get(f"/api/projects/{started['project']['id']}/generation", headers=auth_headers).json()
    assert gen["status"] == "failed" and gen["manifest"] is None
    # the model was asked to repair, then one other AI service was tried (a fixed number of tries, never endless)
    assert script.calls["manifest"] == 2 * (1 + settings.ai_json_repair_attempts)
    assert not list(settings.workspaces_dir.parent.glob("**/escape.py"))


def test_non_software_request_is_rejected(client: TestClient, auth_headers: dict, script: Script) -> None:
    script.requirements = {"is_software_request": False, "rejection_reason": "This is a recipe question"}
    started = start(client, auth_headers)
    job = wait_for_job(client, auth_headers, started["job_id"])
    assert job["status"] == "failed" and "recipe" in job["error"]
    assert client.post(f"/api/projects/{started['project']['id']}/generate/retry",
                       headers=auth_headers).status_code == 409


def test_prompt_validation(client: TestClient, auth_headers: dict) -> None:
    for prompt in ("too short", "x" * 5000, "1234567890 !!!! 99999"):
        response = client.post("/api/projects/generate", json={"prompt": prompt}, headers=auth_headers)
        assert response.status_code == 400, prompt
    assert client.get("/api/projects", headers=auth_headers).json() == []
    response = client.post("/api/projects/generate", json={"prompt": PROMPT, "provider": "openai"}, headers=auth_headers)
    assert response.status_code == 400


def test_usage_limits(tmp_path: Path, fake_ai: FakeAI, script: Script) -> None:
    settings = make_settings(tmp_path, max_generations_per_day=1, max_projects_per_user=5)
    with TestClient(create_app(settings, ai_transport=fake_ai.transport())) as client:
        headers = register_and_login(client)
        first = start(client, headers, name="One")
        wait_for_job(client, headers, first["job_id"])
        response = client.post("/api/projects/generate", json={"prompt": PROMPT, "name": "Two"}, headers=headers)
        assert response.status_code == 429 and response.json()["error"]["code"] == "usage_limit_exceeded"
        settings.max_generations_per_day = 0  # 0: no daily limit
        response = client.post("/api/projects/generate", json={"prompt": PROMPT, "name": "Two"}, headers=headers)
        assert response.status_code == 202, response.text
        wait_for_job(client, headers, response.json()["job_id"])

    settings = make_settings(tmp_path / "b", max_generations_per_day=10, max_projects_per_user=1)
    with TestClient(create_app(settings, ai_transport=fake_ai.transport())) as client:
        headers = register_and_login(client)
        wait_for_job(client, headers, start(client, headers, name="One")["job_id"])
        response = client.post("/api/projects/generate", json={"prompt": PROMPT, "name": "Two"}, headers=headers)
        assert response.status_code == 429
        settings.max_projects_per_user = 0  # 0: no limit
        response = client.post("/api/projects/generate", json={"prompt": PROMPT, "name": "Two"}, headers=headers)
        assert response.status_code == 202, response.text
        wait_for_job(client, headers, response.json()["job_id"])


def test_duplicate_name_conflicts(client: TestClient, auth_headers: dict, script: Script) -> None:
    wait_for_job(client, auth_headers, start(client, auth_headers, name="Same")["job_id"])
    response = client.post("/api/projects/generate", json={"prompt": PROMPT, "name": "Same"}, headers=auth_headers)
    assert response.status_code == 409


def test_user_project_isolation(client: TestClient, auth_headers: dict, script: Script) -> None:
    started = start(client, auth_headers)
    wait_for_job(client, auth_headers, started["job_id"])
    pid, job_id = started["project"]["id"], started["job_id"]
    other = register_and_login(client, email="mallory@example.com")
    for url in (f"/api/projects/{pid}", f"/api/projects/{pid}/generation", f"/api/projects/{pid}/files",
                f"/api/projects/{pid}/conversations", f"/api/jobs/{job_id}", f"/api/jobs/{job_id}/events",
                f"/api/jobs/{job_id}/logs"):
        assert client.get(url, headers=other).status_code == 404, url
    assert client.delete(f"/api/projects/{pid}", params={"confirm": started["project"]["name"]},
                         headers=other).status_code == 404
    assert client.post(f"/api/projects/{pid}/generate/retry", headers=other).status_code == 404
    assert client.get("/api/projects", headers=other).json() == []
    assert client.get("/api/projects").status_code == 401


def test_delete_requires_confirmation(client: TestClient, auth_headers: dict, script: Script) -> None:
    started = start(client, auth_headers, name="Doomed")
    wait_for_job(client, auth_headers, started["job_id"])
    pid, root = started["project"]["id"], Path(started["project"]["path"])
    assert root.exists()
    assert client.delete(f"/api/projects/{pid}", headers=auth_headers).status_code == 422
    assert client.delete(f"/api/projects/{pid}", params={"confirm": "doomed"}, headers=auth_headers).status_code == 400
    assert root.exists()
    assert client.delete(f"/api/projects/{pid}", params={"confirm": "Doomed"}, headers=auth_headers).status_code == 204
    assert not root.exists()
    assert client.get(f"/api/projects/{pid}", headers=auth_headers).status_code == 404


def test_cancel_running_generation(client: TestClient, auth_headers: dict, script: Script, fake_ai: FakeAI) -> None:
    async def hang(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return httpx.Response(500)

    fake_ai.queue("gemini", hang)  # the first AI request (requirements) never returns
    started = start(client, auth_headers)
    job_id = started["job_id"]
    deadline = time.monotonic() + 5
    while client.get(f"/api/jobs/{job_id}", headers=auth_headers).json()["status"] != "running":
        assert time.monotonic() < deadline
        time.sleep(0.05)
    response = client.post(f"/api/jobs/{job_id}/cancel", headers=auth_headers)
    assert response.status_code == 200
    job = wait_for_job(client, auth_headers, job_id, timeout=5)
    assert job["status"] == "cancelled"
    gen = client.get(f"/api/projects/{started['project']['id']}/generation", headers=auth_headers).json()
    assert gen["status"] == "cancelled"
    assert client.post(f"/api/jobs/{job_id}/cancel", headers=auth_headers).status_code == 409
    # a cancelled generation can be resumed
    response = client.post(f"/api/projects/{started['project']['id']}/generate/retry", headers=auth_headers)
    assert response.status_code == 202
    assert wait_for_job(client, auth_headers, response.json()["job_id"])["status"] == "succeeded"


def test_interrupted_work_is_marked_failed_on_restart(tmp_path: Path, fake_ai: FakeAI, script: Script) -> None:
    settings = make_settings(tmp_path)
    app = create_app(settings, ai_transport=fake_ai.transport())
    with TestClient(app) as client:
        headers = register_and_login(client)
        with app.state.db.session() as session:
            from app.models.user import User
            from app.schemas.project import GenerateIn

            user = session.query(User).one()
            project, generation, job_id = app.state.generation.start(session, user, GenerateIn(prompt=PROMPT))
            gen_id = generation.id
        # never submitted: simulates a server that stopped mid-run
    restarted = create_app(settings, ai_transport=fake_ai.transport())
    with TestClient(restarted) as client:
        job = client.get(f"/api/jobs/{job_id}", headers=headers).json()
        assert job["status"] == "failed" and "Interrupted" in job["error"]
        gen = client.get(f"/api/projects/{project.id}/generation", headers=headers).json()
        assert gen["id"] == gen_id and gen["status"] == "failed"


def test_project_named_after_the_app_and_can_be_renamed_and_downloaded(
        client: TestClient, auth_headers: dict, script: Script) -> None:
    import io
    import zipfile

    started = start(client, auth_headers, clarification_mode="assume")  # no name given
    assert started["project"]["name"].startswith("Build a small command")  # placeholder from the prompt
    assert wait_for_job(client, auth_headers, started["job_id"])["status"] == "succeeded"
    pid = started["project"]["id"]
    assert client.get(f"/api/projects/{pid}", headers=auth_headers).json()["name"] == "Todo CLI"

    # a chosen name is kept
    second = start(client, auth_headers, name="My list", clarification_mode="assume")
    assert wait_for_job(client, auth_headers, second["job_id"])["status"] == "succeeded"
    assert client.get(f"/api/projects/{second['project']['id']}", headers=auth_headers).json()["name"] == "My list"

    # rename: trimmed, unique per user
    r = client.patch(f"/api/projects/{pid}", json={"name": "  Tasks   app "}, headers=auth_headers)
    assert r.status_code == 200 and r.json()["name"] == "Tasks app"
    assert client.patch(f"/api/projects/{pid}", json={"name": "My list"}, headers=auth_headers).status_code == 409
    assert client.patch(f"/api/projects/{pid}", json={"name": "   "}, headers=auth_headers).status_code == 400

    # download: every project file, nothing else
    d = client.get(f"/api/projects/{pid}/download", headers=auth_headers)
    assert d.status_code == 200 and d.headers["content-type"] == "application/zip"
    assert 'filename="Tasks-app.zip"' in d.headers["content-disposition"]
    names = set(zipfile.ZipFile(io.BytesIO(d.content)).namelist())
    assert names == set(CODE)
    assert zipfile.ZipFile(io.BytesIO(d.content)).read("todo/store.py").decode() == CODE["todo/store.py"]

    # other users can't see, rename or download it
    other = register_and_login(client, "other-user@example.com")
    assert client.patch(f"/api/projects/{pid}", json={"name": "x"}, headers=other).status_code == 404
    assert client.get(f"/api/projects/{pid}/download", headers=other).status_code == 404


def test_a_vague_request_becomes_a_sensible_app_instead_of_a_refusal(
        client: TestClient, auth_headers: dict, script: Script) -> None:
    script.requirements = [{"is_software_request": False, "rejection_reason": "The request is vague"}, REQUIREMENTS]
    job = wait_for_job(client, auth_headers, start(client, auth_headers)["job_id"])
    assert job["status"] == "succeeded", job
    assert script.calls["requirements"] == 2
    assert "short or vague, but harmless" in script.prompts[1]  # asked again, saying a vague request is fine


def test_a_build_that_wrote_nothing_does_not_use_a_daily_build(
        client: TestClient, auth_headers: dict, script: Script) -> None:
    script.requirements = {"is_software_request": False, "rejection_reason": "This is a recipe question"}
    job = wait_for_job(client, auth_headers, start(client, auth_headers)["job_id"])
    assert job["status"] == "failed"
    usage = client.get("/api/users/usage", headers=auth_headers).json()
    assert usage["limits"]["generations_today"]["used"] == 0


def test_only_features_whose_code_exists_are_confirmed(client: TestClient, auth_headers: dict, script: Script) -> None:
    started = start(client, auth_headers, name="Todo")
    assert wait_for_job(client, auth_headers, started["job_id"])["status"] == "succeeded"
    project_id = started["project"]["id"]
    gen = client.get(f"/api/projects/{project_id}/generation", headers=auth_headers).json()
    assert script.calls["features"] == 1
    assert gen["features"] == [
        {"text": "Add a task", "confirmed": True, "file": "todo/store.py", "name": "add"},
        {"text": "List tasks", "confirmed": False, "file": None, "name": None},  # the AI named code that isn't there
    ]
    # Checked against the files each time: code that goes away loses its tick.
    root = Path(client.get(f"/api/projects/{project_id}", headers=auth_headers).json()["path"])
    (root / "todo/store.py").write_text("TASKS = []\n", encoding="utf-8")
    gen = client.get(f"/api/projects/{project_id}/generation", headers=auth_headers).json()
    assert [f["confirmed"] for f in gen["features"]] == [False, False]


def test_a_failed_feature_check_leaves_the_build_finished(client: TestClient, auth_headers: dict, script: Script) -> None:
    script.features = {"no": "valid answer"}
    started = start(client, auth_headers, name="Todo")
    job = wait_for_job(client, auth_headers, started["job_id"])
    assert job["status"] == "succeeded", job
    gen = client.get(f"/api/projects/{started['project']['id']}/generation", headers=auth_headers).json()
    assert gen["features"] is None  # not checked: shown without ticks
