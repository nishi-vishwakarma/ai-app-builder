"""Modification workflow end to end through the API, with MOCKED AI answers.

Real: git (init, checkpoint tags, commits, history), file writes and restores,
static validation, database, job runner. The AI is scripted per request type
(plan / edit blocks / new file). Live AI modification of real repositories is in
tests/integration/test_live_modification.py.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.models.modification import Modification
from app.models.project import Project
from tests.conftest import make_settings, register_and_login
from tests.fakes import FakeAI

MAIN = ('from fastapi import FastAPI\n\nfrom app.store import list_items\n\napp = FastAPI()\n\n\n'
        '@app.get("/items")\ndef items():\n    return list_items()\n')
STORE = 'ITEMS = ["apple", "pear"]\n\n\ndef list_items():\n    return ITEMS\n'
FILES = {
    "app/__init__.py": "",
    "app/main.py": MAIN,
    "app/store.py": STORE,
    "app/legacy.py": "def old():\n    return 1\n",
    "requirements.txt": "fastapi\n",
    "tests/test_store.py": "from app.store import list_items\n\n\ndef test_list():\n    assert list_items()\n",
    "big.py": "".join(f"VALUE_{i} = {i}\n" for i in range(30)),
}
CRLF_FILE = b"\xef\xbb\xbfone\r\ntwo\r\n"

PAGINATION_PLAN = {
    "is_code_change_request": True,
    "summary": "Add limit/offset pagination to GET /items.",
    "approach": "Slice in the store; expose query parameters on the route.",
    "conventions": ["plain functions in app/store.py"],
    "changes": [
        {"path": "app/store.py", "action": "modify", "description": "list_items(limit, offset) slices ITEMS"},
        {"path": "app/main.py", "action": "modify", "description": "items() accepts limit and offset"},
        {"path": "app/pagination.py", "action": "create", "description": "DEFAULT_LIMIT constant"},
    ],
    "tests": ["tests/test_store.py"],
}
STORE_EDIT = ("<<<<<<< SEARCH\ndef list_items():\n    return ITEMS\n=======\n"
              "def list_items(limit=10, offset=0):\n    return ITEMS[offset:offset + limit]\n>>>>>>> REPLACE\n")
MAIN_EDIT = ("<<<<<<< SEARCH\ndef items():\n    return list_items()\n=======\n"
             "def items(limit: int = 10, offset: int = 0):\n    return list_items(limit, offset)\n>>>>>>> REPLACE\n")


def block(search: str, replace: str) -> str:
    return f"<<<<<<< SEARCH\n{search}\n=======\n{replace}\n>>>>>>> REPLACE\n"


class Script:
    """Answers AI requests by kind; ``edits[path]`` is a list of successive answers (the last repeats)."""

    def __init__(self) -> None:
        self.plan: dict[str, Any] = PAGINATION_PLAN
        self.plans: list[dict[str, Any]] = []  # optional successive planning answers
        self.edits: dict[str, list[str]] = {"app/store.py": [STORE_EDIT], "app/main.py": [MAIN_EDIT]}
        self.creates: dict[str, str] = {"app/pagination.py": "DEFAULT_LIMIT = 10\n"}
        self.calls: list[tuple[str, str, str]] = []
        self.bodies: list[str] = []

    def __call__(self, provider: str, body: dict) -> str:
        text = json.dumps(body)
        self.bodies.append(text)
        if "changing an EXISTING codebase" in text:
            self.calls.append(("plan", "", provider))
            return json.dumps(self.plans.pop(0) if self.plans else self.plan)
        if "emitting SEARCH/REPLACE edit blocks" in text:
            path = (re.findall(r"Change `([^`]+)`", text) or re.findall(r"proposed version of `([^`]+)`", text))[0]
            kind = "fix" if "proposed version of" in text else "edit"
            self.calls.append((kind, path, provider))
            answers = self.edits[path]
            return answers.pop(0) if len(answers) > 1 else answers[0]
        if "return the WHOLE updated file" in text:  # the AI on the person's computer: a small file, rewritten whole
            from app.services.modification.patch_generator import apply_edits, parse_edits

            ask = body["messages"][-1]["content"]
            path = re.findall(r"Change `([^`]+)`", ask)[0]
            current = ask.split(f"===== {path} =====\n", 1)[1].split(f"\n===== end of {path} =====", 1)[0]
            self.calls.append(("edit", path, provider))
            answers = self.edits[path]
            return apply_edits(current, parse_edits(answers.pop(0) if len(answers) > 1 else answers[0]))
        if "You write ONE new file" in text:
            path = re.findall(r"new file `([^`]+)`", text)[0]
            self.calls.append(("create", path, provider))
            return self.creates[path]
        raise AssertionError("unexpected AI request")


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class Env:
    def __init__(self, client: TestClient, headers: dict, app, root: Path, pid: int, script: Script, fake_ai: FakeAI):
        self.client, self.headers, self.app, self.root, self.pid, self.script, self.fake_ai = (
            client, headers, app, root, pid, script, fake_ai)

    def modify(self, prompt: str = "Add pagination to the items endpoint", expect: int = 202, **extra) -> dict:
        r = self.client.post(f"/api/projects/{self.pid}/modify", json={"prompt": prompt, **extra}, headers=self.headers)
        assert r.status_code == expect, r.text
        return r.json()

    def wait(self, job_id: str) -> dict:
        deadline = time.monotonic() + 90  # generous: validation runs real parsers; the full suite can run on a busy machine
        while time.monotonic() < deadline:
            job = self.client.get(f"/api/jobs/{job_id}", headers=self.headers).json()
            if job["status"] in ("succeeded", "failed", "cancelled"):
                return job
            time.sleep(0.03)
        raise AssertionError(f"job did not finish: {job}")

    def propose(self, **extra) -> tuple[dict, dict]:
        out = self.modify(**extra)
        job = self.wait(out["job_id"])
        return self.change(out["modification"]["id"]), job

    def change(self, mid: int) -> dict:
        r = self.client.get(f"/api/projects/{self.pid}/changes/{mid}", headers=self.headers)
        assert r.status_code == 200, r.text
        return r.json()

    def post(self, action: str, **body) -> Any:
        return self.client.post(f"/api/projects/{self.pid}/changes/{action}", json=body, headers=self.headers)

    def read(self, rel: str) -> str:
        return (self.root / rel).read_text(encoding="utf-8", newline="\n")


@pytest.fixture
def env(tmp_path: Path, fake_ai: FakeAI):
    settings = make_settings(tmp_path)
    app = create_app(settings, ai_transport=fake_ai.transport())
    script = Script()
    fake_ai.responder = script
    with TestClient(app) as client:
        headers = register_and_login(client)
        uid = client.get("/api/users/me", headers=headers).json()["id"]
        root = settings.generated_projects_dir / f"u{uid}" / "1-shop"
        for rel, content in FILES.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(content, encoding="utf-8", newline="\n")
        (root / "notes").mkdir()
        (root / "notes/crlf.txt").write_bytes(CRLF_FILE)
        with app.state.db.session() as session:
            project = Project(user_id=uid, name="shop", project_type="generated", status="ready", path=str(root.resolve()))
            session.add(project)
            session.flush()
            pid = project.id
        yield Env(client, headers, app, root, pid, script, fake_ai)


def test_propose_review_apply_history_revert(env: Env) -> None:
    mod, job = env.propose()
    assert job["status"] == "succeeded", job
    assert job["result"]["status"] == "pending" and job["result"]["validation_passed"] is True
    assert mod["approval_status"] == "pending" and mod["requires"] == []
    # Proposal only: nothing written yet, but the project is now a git repository with its initial state.
    assert env.read("app/store.py") == STORE and not (env.root / "app/pagination.py").exists()
    initial = git(env.root, "rev-parse", "HEAD")
    assert git(env.root, "log", "--format=%s") == "Initial state (before AI modifications)"
    assert mod["base_commit"] == initial

    files = {f["path"]: f for f in mod["files"]}
    assert set(files) == {"app/store.py", "app/main.py", "app/pagination.py"}
    assert files["app/store.py"]["additions"] == 2 and files["app/store.py"]["deletions"] == 2
    assert "+def list_items(limit=10, offset=0):" in files["app/store.py"]["diff"]
    assert files["app/pagination.py"]["action"] == "create" and "new file" in files["app/pagination.py"]["diff"]
    assert mod["plan"]["summary"].startswith("Add limit/offset") and mod["plan"]["provider"] == "gemini"
    assert mod["context"]["candidates"][0]["path"] in ("app/main.py", "app/store.py")
    assert mod["validation"]["passed"] is True and mod["validation"]["executed"] is False
    diff = env.client.get(f"/api/projects/{env.pid}/changes/{mod['id']}/diff", headers=env.headers)
    assert diff.headers["content-type"].startswith("text/x-diff") and diff.text.count("diff --git") == 3
    assert [c[0] for c in env.script.calls] == ["plan", "edit", "edit", "create"]
    plan_request = env.script.bodies[0]
    assert "untrusted source" in plan_request and "def list_items" in plan_request  # relevant code shown in full

    # Unrelated local work must survive and stay out of the AI commit.
    (env.root / "scratch.txt").write_text("my notes\n", encoding="utf-8", newline="\n")
    (env.root / "app/legacy.py").write_text("def old():\n    return 2\n", encoding="utf-8", newline="\n")
    git(env.root, "add", "app/legacy.py")

    r = env.post("apply", modification_id=mod["id"])
    assert r.status_code == 200, r.text
    applied = r.json()
    assert env.read("app/store.py") == "ITEMS = [\"apple\", \"pear\"]\n\n\ndef list_items(limit=10, offset=0):\n" \
                                        "    return ITEMS[offset:offset + limit]\n"
    assert env.read("app/pagination.py") == "DEFAULT_LIMIT = 10\n"
    assert applied["checkpoint_commit"] == initial and applied["checkpoint_tag"] == f"ai-checkpoint-{mod['id']}"
    assert git(env.root, "rev-parse", f"ai-checkpoint-{mod['id']}") == initial
    assert applied["commit"] == git(env.root, "rev-parse", "HEAD")
    committed = set(git(env.root, "show", "--name-only", "--format=", "HEAD").splitlines())
    assert committed == {"app/store.py", "app/main.py", "app/pagination.py"}
    assert git(env.root, "log", "-1", "--format=%an <%ae>") == "AI App Builder <ai-app-builder@localhost>"
    assert "app/legacy.py" in git(env.root, "diff", "--cached", "--name-only")  # user's staged work kept
    assert (env.root / "scratch.txt").read_text() == "my notes\n"
    assert applied["tests"]["executed"] is False and "tests/test_store.py" in applied["tests"]["identified"]
    assert applied["modification"]["approval_status"] == "applied"

    history = env.client.get(f"/api/projects/{env.pid}/history", headers=env.headers).json()
    assert history["head"] == applied["commit"] and history["commits"][0]["modification_id"] == mod["id"]
    assert {f["path"] for f in history["commits"][0]["files"]} == committed
    assert history["working_tree"]["is_dirty"] is True and history["modifications"][0]["id"] == mod["id"]
    show = env.client.get(f"/api/projects/{env.pid}/history/{applied['commit']}/diff", headers=env.headers)
    assert show.status_code == 200 and "+DEFAULT_LIMIT = 10" in show.text
    assert env.client.get(f"/api/projects/{env.pid}/history/zzz;rm/diff", headers=env.headers).status_code == 404

    # The code index follows the change.
    assert env.post("apply", modification_id=mod["id"]).status_code == 409  # not pending any more

    r = env.post("revert", modification_id=mod["id"])
    assert r.status_code == 200, r.text
    reverted = r.json()
    assert reverted["approval_status"] == "reverted" and reverted["revert_commit"] == git(env.root, "rev-parse", "HEAD")
    assert env.read("app/store.py") == STORE and env.read("app/main.py") == MAIN
    assert not (env.root / "app/pagination.py").exists()
    assert git(env.root, "diff", initial, "HEAD", "--", "app") == ""
    assert "app/legacy.py" in git(env.root, "diff", "--cached", "--name-only")
    assert env.post("revert", modification_id=mod["id"]).status_code == 409


def test_reject_leaves_everything_untouched(env: Env) -> None:
    mod, _ = env.propose()
    r = env.post("reject", modification_id=mod["id"])
    assert r.status_code == 200 and r.json()["approval_status"] == "rejected"
    assert env.post("apply", modification_id=mod["id"]).status_code == 409
    assert env.read("app/store.py") == STORE
    listing = env.client.get(f"/api/projects/{env.pid}/changes", params={"status": "rejected"},
                             headers=env.headers).json()
    assert [m["id"] for m in listing] == [mod["id"]]


def test_deletion_and_replacement_need_explicit_approval(env: Env) -> None:
    env.script.plan = {"is_code_change_request": True, "summary": "Remove legacy code and renumber constants.",
                       "changes": [{"path": "app/legacy.py", "action": "delete", "description": "unused"},
                                   {"path": "big.py", "action": "modify", "description": "renumber"}]}
    whole = FILES["big.py"].rstrip("\n")
    env.script.edits["big.py"] = [block(whole, "".join(f"NEW_{i} = {i}\n" for i in range(30)).rstrip("\n"))]
    mod, job = env.propose()
    assert job["status"] == "succeeded", job
    assert mod["requires"] == ["approve_deletions", "approve_replacements"]
    flags = {f["path"]: f["flags"] for f in mod["files"]}
    assert flags == {"app/legacy.py": ["delete"], "big.py": ["replace"]}
    r = env.post("apply", modification_id=mod["id"])
    assert r.status_code == 400 and r.json()["error"]["details"]["required"] == ["approve_deletions",
                                                                                 "approve_replacements"]
    assert env.post("apply", modification_id=mod["id"], approve_deletions=True).status_code == 400
    assert (env.root / "app/legacy.py").exists()
    r = env.post("apply", modification_id=mod["id"], approve_deletions=True, approve_replacements=True)
    assert r.status_code == 200, r.text
    assert not (env.root / "app/legacy.py").exists() and "NEW_29 = 29" in env.read("big.py")
    assert env.post("revert", modification_id=mod["id"]).status_code == 200
    assert env.read("app/legacy.py") == FILES["app/legacy.py"] and env.read("big.py") == FILES["big.py"]


def test_conflicts_block_apply_and_revert(env: Env) -> None:
    mod, _ = env.propose()
    (env.root / "app/store.py").write_text(STORE + "# edited meanwhile\n", encoding="utf-8", newline="\n")
    r = env.post("apply", modification_id=mod["id"])
    assert r.status_code == 409 and r.json()["error"]["details"]["files"] == ["app/store.py"]
    assert not (env.root / "app/pagination.py").exists() and env.read("app/main.py") == MAIN
    assert env.change(mod["id"])["approval_status"] == "pending"

    (env.root / "app/store.py").write_text(STORE, encoding="utf-8", newline="\n")
    assert env.post("apply", modification_id=mod["id"]).status_code == 200
    (env.root / "app/pagination.py").write_text("DEFAULT_LIMIT = 50\n", encoding="utf-8", newline="\n")
    r = env.post("revert", modification_id=mod["id"])
    assert r.status_code == 409 and "app/pagination.py" in r.json()["error"]["details"]["files"]
    assert env.read("app/pagination.py") == "DEFAULT_LIMIT = 50\n"


def test_uncommitted_changes_in_target_files_block_apply(env: Env) -> None:
    out = env.modify()
    env.wait(out["job_id"])
    # Same bytes on disk as in the proposal, but git sees a pending change for the file (staged removal).
    # Committing the AI change would sweep that pending change into it, so apply must refuse.
    mid = out["modification"]["id"]
    git(env.root, "rm", "-q", "--cached", "app/store.py")
    r = env.post("apply", modification_id=mid)
    assert r.status_code == 409 and "uncommitted" in r.json()["error"]["message"]
    assert env.read("app/store.py") == STORE


def test_failed_apply_restores_every_file(env: Env) -> None:
    mod, _ = env.propose()
    workspace = env.app.state.modification.workspace

    def broken_commit(*_a, **_k):
        raise RuntimeError("disk full")

    workspace.commit_paths = broken_commit
    r = env.post("apply", modification_id=mod["id"])
    assert r.status_code == 409 and "every file was put back as it was" in r.json()["error"]["message"]
    assert env.read("app/store.py") == STORE and env.read("app/main.py") == MAIN
    assert not (env.root / "app/pagination.py").exists()
    assert git(env.root, "status", "--porcelain") == ""
    after = env.change(mod["id"])
    assert after["approval_status"] == "pending" and "disk full" not in after["error"]  # the details are logged only
    del workspace.commit_paths  # back to the real method: the same proposal can still be applied
    assert env.post("apply", modification_id=mod["id"]).status_code == 200


def test_a_transient_git_write_error_is_retried(env: Env) -> None:
    """Windows antivirus briefly locking a new object file made a live commit fail once."""
    from app.services.github.repository_manager import GitOperationError

    mod, _ = env.propose()
    workspace = env.app.state.modification.workspace
    real_run, failures = workspace.run, []

    def flaky_run(root, *args):  # noqa: ANN001, ANN202
        if args[:1] == ("commit",) and not failures:
            failures.append(args)
            raise GitOperationError("git failed: error: unable to write file .git/objects/47/e5: Permission denied")
        return real_run(root, *args)

    workspace.run = flaky_run
    workspace.WRITE_RETRY_DELAYS = (0.01, 0.01)
    try:
        r = env.post("apply", modification_id=mod["id"])
    finally:
        del workspace.run, workspace.WRITE_RETRY_DELAYS
    assert r.status_code == 200, r.text
    assert len(failures) == 1 and git(env.root, "status", "--porcelain") == ""
    assert git(env.root, "log", "-1", "--format=%s").startswith(f"AI modification #{mod['id']}")


def test_edit_blocks_are_retried_with_feedback(env: Env) -> None:
    env.script.edits["app/store.py"] = [block("def nope():", "x"), STORE_EDIT]
    mod, job = env.propose()
    assert job["status"] == "succeeded", job
    assert [c[:2] for c in env.script.calls].count(("edit", "app/store.py")) == 2
    retry = [b for b in env.script.bodies if "Edit block 1: SEARCH text was not found" in b]
    assert retry, "the second request must explain why the first edit failed"
    assert "+def list_items(limit=10, offset=0):" in mod["files"][0]["diff"]


def test_later_files_see_earlier_changes_and_mixed_up_files_are_named(env: Env) -> None:
    # main.py's edit wrongly searches store.py's text first (a real failure mode seen with live models).
    env.script.edits["app/main.py"] = [block("def list_items(limit=10, offset=0):", "x"), MAIN_EDIT]
    mod, job = env.propose()
    assert job["status"] == "succeeded", job
    main_requests = [b for b in env.script.bodies if "Change `app/main.py`" in b]
    assert "app/store.py (with the changes already proposed)" in main_requests[0]
    assert "def list_items(limit=10, offset=0)" in main_requests[0]  # sees store.py's new signature
    retry = [b for b in env.script.bodies if "That SEARCH text is in `app/store.py`, not in `app/main.py`" in b]
    assert retry and mod["approval_status"] == "pending"


def test_unusable_edits_fail_the_proposal_without_touching_files(env: Env) -> None:
    env.script.edits["app/store.py"] = ["I would change the function."]
    mod, job = env.propose()
    assert job["status"] == "failed" and "Could not produce applicable edits for app/store.py" in job["error"]
    assert mod["approval_status"] == "failed"
    assert [c[:2] for c in env.script.calls].count(("edit", "app/store.py")) == 3  # 1 + 2 retries
    assert env.read("app/store.py") == STORE


def test_validation_errors_are_corrected(env: Env) -> None:
    env.script.edits["app/store.py"] = [
        block("def list_items():\n    return ITEMS", "def list_items(limit=10:\n    return ITEMS[:limit]"),
        block("def list_items(limit=10:", "def list_items(limit=10):"),
    ]
    mod, job = env.propose()
    assert job["status"] == "succeeded", job
    assert mod["validation"]["passed"] is True and mod["correction_attempts"] == 1
    assert ("fix", "app/store.py", "gemini") in env.script.calls
    fix_request = next(b for b in env.script.bodies if "proposed version of `app/store.py`" in b)
    assert "introduces a syntax error" in fix_request


def test_unresolved_validation_errors_need_explicit_acceptance(env: Env) -> None:
    broken = block("def list_items():\n    return ITEMS", "def list_items(:\n    return ITEMS")
    env.script.edits["app/store.py"] = [broken, block("def x():", "y")]  # corrections never apply
    mod, job = env.propose()
    assert job["status"] == "succeeded" and job["result"]["validation_passed"] is False
    assert mod["validation"]["passed"] is False and "accept_validation_errors" in mod["requires"]
    assert mod["correction_attempts"] == 3
    assert env.post("apply", modification_id=mod["id"]).status_code == 400
    assert env.post("apply", modification_id=mod["id"], accept_validation_errors=True).status_code == 200


def test_non_code_requests_and_bad_plans_fail_clearly(env: Env) -> None:
    env.script.plan = {"is_code_change_request": False, "rejection_reason": "This asks for a poem"}
    mod, job = env.propose(prompt="Write me a poem about the sea, please")
    assert job["status"] == "failed" and "poem" in job["error"] and mod["approval_status"] == "failed"
    env.script.plan = {"is_code_change_request": True, "summary": "x",
                       "changes": [{"path": "app/missing.py", "action": "modify", "description": "?"}]}
    _, job = env.propose()
    assert job["status"] == "failed" and "does not exist" in job["error"]
    env.script.plan = {"is_code_change_request": True, "summary": "x",
                       "changes": [{"path": "../outside.py", "action": "create", "description": "?"}]}
    _, job = env.propose()
    assert job["status"] == "failed" and "unsafe path" in job["error"]
    assert not (env.root.parent / "outside.py").exists()


def test_planner_can_ask_to_read_more_files_once(env: Env) -> None:
    env.app.state.settings.modification_candidate_files = 1  # only one file shown at first
    env.script.plans = [dict(PAGINATION_PLAN, files_to_read=["tests/test_store.py", "../etc/passwd"]), PAGINATION_PLAN]
    mod, job = env.propose()
    assert job["status"] == "succeeded", job
    assert [c[0] for c in env.script.calls].count("plan") == 2 and mod["plan"]["planning_rounds"] == 2
    second = [b for b in env.script.bodies if "changing an EXISTING codebase" in b][1]
    assert "===== tests/test_store.py =====" in second and "files_to_read must be empty" in second
    assert "tests/test_store.py" in mod["context"]["shown_in_full"]


def test_line_endings_and_bom_survive_an_edit(env: Env) -> None:
    git(env.root, "init", "-q")
    git(env.root, "-c", "user.name=t", "-c", "user.email=t@e", "-c", "core.autocrlf=false", "add", "-A")
    git(env.root, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "init")
    env.script.plan = {"is_code_change_request": True, "summary": "x",
                       "changes": [{"path": "notes/crlf.txt", "action": "modify", "description": "add three"}]}
    env.script.edits["notes/crlf.txt"] = [block("two", "two\nthree")]
    mod, _ = env.propose()
    assert env.post("apply", modification_id=mod["id"]).status_code == 200
    assert (env.root / "notes/crlf.txt").read_bytes() == b"\xef\xbb\xbfone\r\ntwo\r\nthree\r\n"
    assert git(env.root, "log", "--format=%s")[-4:] == "init"  # existing repository reused, not re-initialised


def test_ai_outage_fails_with_reasons_and_changes_nothing(env: Env) -> None:
    from tests.fakes import error_response

    for provider in ("gemini", "groq", "openrouter", "ollama"):
        env.fake_ai.queue(provider, *[error_response(429, "quota exceeded")] * 20)
    mod, job = env.propose()
    assert job["status"] == "failed" and mod["approval_status"] == "failed"
    # plain words only: which services failed and why is in the server log, not on the page
    assert job["error"] == ("The AI services are busy or out of free requests right now. Please try again in a few "
                            "minutes. Nothing in your project was changed.")
    assert env.read("app/store.py") == STORE


def test_local_only_projects_never_reach_cloud_ai(env: Env) -> None:
    with env.app.state.db.session() as session:
        session.get(Project, env.pid).local_only = True
    mod, job = env.propose()
    assert job["status"] == "succeeded", job
    assert {c[2] for c in env.script.calls} == {"ollama"}
    for cloud in ("gemini", "groq", "openrouter"):
        assert env.fake_ai.completion_requests(cloud) == []


def test_limits_isolation_and_busy_projects(env: Env) -> None:
    env.modify(prompt="hi", expect=400)  # too short
    env.modify(provider="nope", expect=400)
    other = register_and_login(env.client, "bob@example.com")
    assert env.client.post(f"/api/projects/{env.pid}/modify", json={"prompt": "Add pagination to items"},
                           headers=other).status_code == 404
    assert env.client.get(f"/api/projects/{env.pid}/history", headers=other).status_code == 404
    mod, _ = env.propose()
    assert env.client.get(f"/api/projects/{env.pid}/changes/{mod['id']}", headers=other).status_code == 404
    assert env.client.post(f"/api/projects/{env.pid}/changes/apply", json={"modification_id": mod["id"]},
                           headers=other).status_code == 404
    env.app.state.settings.max_modifications_per_day = 1
    r = env.client.post(f"/api/projects/{env.pid}/modify", json={"prompt": "Add pagination to items"},
                        headers=env.headers)
    assert r.status_code == 429
    usage = env.client.get("/api/users/usage", headers=env.headers).json()
    assert usage["limits"]["modifications_today"]["used"] == 1
    env.app.state.settings.max_modifications_per_day = 0  # 0: no daily limit
    usage = env.client.get("/api/users/usage", headers=env.headers).json()
    assert usage["limits"]["modifications_today"] == {"limit": None, "used": 1, "remaining": None}
    r = env.client.post(f"/api/projects/{env.pid}/modify", json={"prompt": "Add pagination to items"},
                        headers=env.headers)
    assert r.status_code == 202, r.text
    env.wait(r.json()["job_id"])
    with env.app.state.db.session() as session:
        session.get(Project, env.pid).status = "generating"
    env.app.state.settings.max_modifications_per_day = 15
    assert "can be modified" in env.modify(expect=409)["error"]["message"]


def test_interrupted_modifications_are_marked_failed(env: Env) -> None:
    with env.app.state.db.session() as session:
        session.add(Modification(project_id=env.pid, user_id=1, prompt="x", approval_status="drafting"))
        session.add(Modification(project_id=env.pid, user_id=1, prompt="y", approval_status="applying",
                                 checkpoint_commit="abc"))
    assert env.app.state.modification.recover_interrupted() == 2
    listing = env.client.get(f"/api/projects/{env.pid}/changes", headers=env.headers).json()
    assert {m["approval_status"] for m in listing} == {"failed"}
    assert any("checkpoint is abc" in (m["error"] or "") for m in listing)


def test_first_checkpoint_retries_a_transient_git_write_error(env: Env, tmp_path: Path) -> None:
    """The first "Fix it with AI" on a project without history failed on a briefly locked object file (seen live)."""
    from app.services.github.repository_manager import GitOperationError

    workspace = env.app.state.modification.workspace
    root = tmp_path / "fresh"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    real_run, failures = workspace.run, []

    def flaky_run(root_, *args):  # noqa: ANN001, ANN202
        if args[:1] == ("add",) and not failures:
            failures.append(args)
            raise GitOperationError("git failed: error: unable to write file .git/objects/7b/4a: Permission denied")
        return real_run(root_, *args)

    workspace.run = flaky_run
    workspace.WRITE_RETRY_DELAYS = (0.01, 0.01)
    try:
        assert workspace.ensure_repository(root) is True
    finally:
        del workspace.run, workspace.WRITE_RETRY_DELAYS
    assert len(failures) == 1 and git(root, "log", "-1", "--format=%s") == "Initial state (before AI modifications)"


def test_a_change_can_be_asked_for_while_the_app_runs_but_not_during_other_work(env: Env) -> None:
    from app.models.execution import Execution
    from app.models.jobs import Job

    with env.app.state.db.session() as session:
        uid = session.get(Project, env.pid).user_id
        session.add(Job(id="running-app", user_id=uid, project_id=env.pid, job_type="execution", status="running"))
        session.add(Execution(project_id=env.pid, user_id=uid, job_id="running-app", kind="run", command="uvicorn main:app",
                              status="running"))
    mod, job = env.propose()  # the running app does not block a change
    assert job["status"] == "succeeded", job
    with env.app.state.db.session() as session:
        session.add(Job(id="tests-running", user_id=uid, project_id=env.pid, job_type="execution", status="running"))
        session.add(Execution(project_id=env.pid, user_id=uid, job_id="tests-running", kind="test", command="pytest",
                              status="running"))
    assert "already running" in env.modify(expect=409)["error"]["message"]


def test_a_correction_that_makes_it_worse_is_not_kept(env: Env) -> None:
    broken = block("def list_items():\n    return ITEMS", "def list_items(:\n    return ITEMS")
    worse = block("def list_items(:", 'TOKEN = "gsk_' + "a" * 32 + '"\ndef list_items(:')  # adds a second problem
    env.script.edits["app/store.py"] = [broken, worse, block("def x():", "y")]
    mod, job = env.propose()
    assert job["status"] == "succeeded" and mod["approval_status"] == "pending"
    store = next(f for f in mod["files"] if f["path"] == "app/store.py")
    assert "gsk_" not in store["diff"] and len(mod["validation"]["errors"]) == 1


def test_the_ai_stopping_during_corrections_still_shows_the_change(env: Env) -> None:
    import httpx

    env.script.edits["app/store.py"] = [block("def list_items():\n    return ITEMS", "def list_items(:\n    return ITEMS")]
    script = env.script

    def responder(provider: str, body: dict) -> str:
        if "proposed version of" in json.dumps(body):
            raise httpx.ConnectError("the AI went away")
        return script(provider, body)

    env.fake_ai.responder = responder
    mod, job = env.propose()
    assert job["status"] == "succeeded" and mod["approval_status"] == "pending", job
    assert mod["validation"]["passed"] is False and "accept_validation_errors" in mod["requires"]
    assert any("stopped answering" in w for w in mod["warnings"])
    assert env.read("app/store.py") == STORE  # nothing applied


def test_a_change_that_changes_nothing_says_what_to_do(env: Env) -> None:
    env.script.plan = {"is_code_change_request": True, "summary": "Delete habits",
                       "changes": [{"path": "app/store.py", "action": "modify", "description": "add delete"}]}
    env.script.edits["app/store.py"] = [block("def list_items():", "def list_items():")]  # the file comes back the same
    mod, job = env.propose()
    assert job["status"] == "failed" and mod["approval_status"] == "failed"
    assert job["error"].startswith("The AI didn't change anything, so your app may already have this.")
