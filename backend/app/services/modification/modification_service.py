"""Prompt-based modification of an existing project (generated or cloned from GitHub).

Proposal (background job ``modification``), nothing in the project is written:
  1. preparing   make sure the project is a git repository; re-index the code
  2. retrieving  rank files for the request (context_retriever)
  3. planning    AI plan, checked against the repository (change_planner)
  4. editing     one AI request per file: edit blocks for existing files, full text for new ones
  5. validating  static checks; up to ``max_correction_attempts`` AI correction rounds
  6. diffing     per-file unified diffs, stats and approval flags -> status ``pending``

Apply (``POST /changes/apply``, the user's approval), synchronous:
  conflict check -> checkpoint (HEAD + tag) -> write files -> local commit of only those files
  -> re-index. Any failure restores every file it had written.

Revert: restore the exact pre-change bytes and commit that as a new local commit.
Nothing is pushed here: sending applied changes to GitHub as a pull request is a separate step that the user
confirms (services/github/change_sender.py).
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import logging
import os
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from app.core.config import Settings
from app.core.exceptions import (
    AIResponseError,
    AIUnavailableError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    UsageLimitExceededError,
)
from app.core.logging import redact
from app.core.plain_errors import SOMETHING_WENT_WRONG, ai_problem
from app.database.connection import Database
from app.models._common import utcnow
from app.models.conversation import Conversation
from app.models.execution import Execution
from app.models.jobs import Job
from app.models.modification import ACTIVE_MODIFICATION_STATUSES, Modification
from app.models.project import Project
from app.models.usage import UsageRecord
from app.models.user import User
from app.schemas.modification import ApplyIn, ModifyIn
from app.services.code_analysis.code_indexer import IndexResult, build_index, persist_index
from app.services.code_analysis.context_retriever import Candidate, is_test_path, repository_map, retrieve
from app.services.code_analysis.dependency_analyzer import internal_import_graph, package_mains
from app.services.generation.prompt_analyzer import normalize_prompt
from app.services.github.repository_manager import GitOperationError, RepositoryManager
from app.services.jobs.job_store import INTERRUPTED_MESSAGE, JobStore
from app.services.jobs.runner import JobCancelled, JobContext, JobFailed, JobRunner
from app.services.llm.provider_manager import (
    AIContext,
    ProviderManager,
    end_job_deadline,
    job_out_of_time,
    start_job_deadline,
)
from app.services.llm.selection import context_for_user
from app.services.llm.usage_tracker import start_of_utc_day
from app.services.modification.change_planner import (
    PlanningError,
    PlanTooBig,
    finalize_plan,
    looks_technical,
    narrow_plan,
    plain_summary,
    project_brief,
    request_plan,
)
from app.services.modification.change_validator import problems_by_file, validate_changes
from app.services.modification.diff_manager import change_flags, diff_stats, unified_diff
from app.services.modification.patch_generator import (
    PatchGenerationError,
    create_file,
    detect_format,
    edit_file,
    to_file,
    to_internal,
)
from app.services.modification.rollback_service import GitWorkspace
from app.utils.file_utils import UnsafePathError, resolve_inside

logger = logging.getLogger(__name__)

NO_CHANGE_MESSAGE = ("The AI didn't change anything, so your app may already have this. If it isn't working, describe "
                     "what goes wrong instead, for example: \"pressing Delete doesn't remove anything\".")
MODIFIABLE_STATUSES = {"generated": ("ready", "validation_failed"), "github": ("ready",)}
TESTS_NOTE = ("Tests were identified but not run. Run them with POST /api/projects/{id}/test, or apply with "
              "run_tests=true.")


def ai_failure_message(exc: AIUnavailableError | AIResponseError) -> str:
    """In plain words for the person; what each AI service answered goes to the server log."""
    attempts = (exc.details or {}).get("attempts") or []
    reasons = [f"{a.get('provider', '?')}/{a.get('model') or '-'}: {a.get('error_kind', 'error')}" for a in attempts[:8]]
    logger.warning("Change request failed: %s (%s)", exc.message, "; ".join(reasons) or "no attempts")
    return ai_problem(exc) + " Nothing in your project was changed."


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data, usedforsecurity=False).hexdigest()


def _disk_sha1(path: Path) -> str | None:
    return _sha1(path.read_bytes()) if path.is_file() else None


def _write_bytes(root: Path, rel: str, data: bytes) -> None:
    target = resolve_inside(root, rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.parent.resolve().is_relative_to(root.resolve()):
        raise UnsafePathError("path resolves outside the project directory")
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    tmp.write_bytes(data)
    os.replace(tmp, target)


def _remove(root: Path, rel: str) -> None:
    target = resolve_inside(root, rel)
    if target.is_file():
        target.unlink()


class ModificationService:
    def __init__(self, settings: Settings, db: Database, ai: ProviderManager, store: JobStore, runner: JobRunner,
                 git_manager: RepositoryManager):
        self.settings = settings
        self.db = db
        self.ai = ai
        self.store = store
        self.runner = runner
        self.workspace = GitWorkspace(settings, git_manager)
        self._locks: dict[int, asyncio.Lock] = {}

    # ================================================================ request side
    def start(self, session, user: User, project: Project, body: ModifyIn,
              extra_options: dict[str, Any] | None = None) -> tuple[Modification, str]:
        """``extra_options``: e.g. an AI debugging request (origin, failing execution, files the error names)."""
        prompt = normalize_prompt(body.prompt, self.settings)
        if body.provider is not None and body.provider not in self.ai.all_provider_names():
            raise BadRequestError(f"Unknown AI provider '{body.provider}'")
        allowed = MODIFIABLE_STATUSES.get(project.project_type, ())
        if project.status not in allowed:
            raise ConflictError(f"The project is '{project.status}'; it can be modified when it is "
                                + " or ".join(allowed))
        if not Path(project.path).is_dir():
            raise ConflictError("The project folder does not exist on disk")
        self._ensure_idle(session, project.id)
        today = self.modifications_today(session, user.id)
        if self.settings.max_modifications_per_day and today >= self.settings.max_modifications_per_day:
            raise UsageLimitExceededError(
                f"Daily modification limit reached ({self.settings.max_modifications_per_day}); try again tomorrow (UTC)",
                details={"limit": self.settings.max_modifications_per_day})
        mod = Modification(project_id=project.id, user_id=user.id, prompt=prompt, approval_status="drafting",
                           stage="queued", options={"provider": body.provider, "model": body.model,
                                                    "local_only": body.local_only, **(extra_options or {})})
        session.add(mod)
        session.add(Conversation(project_id=project.id, user_id=user.id, prompt=prompt))
        session.flush()
        job_id = self.store.create(user_id=user.id, job_type="modification", project_id=project.id, session=session)
        mod.job_id = job_id
        return mod, job_id

    def submit(self, modification_id: int, job_id: str) -> None:
        self.runner.submit(job_id, lambda job: self.run(modification_id, job))

    def modifications_today(self, session, user_id: int) -> int:
        return session.scalar(select(func.count(Modification.id)).where(
            Modification.user_id == user_id, Modification.created_at >= start_of_utc_day())) or 0

    @staticmethod
    def _ensure_idle(session, project_id: int) -> None:
        # A running app does not count: it runs from its own copy of the files, so changing the project is safe
        # (restarting the app shows the change).
        running_apps = select(Execution.job_id).where(Execution.project_id == project_id, Execution.kind == "run",
                                                      Execution.job_id.is_not(None))
        if session.scalar(select(Job.id).where(Job.project_id == project_id, Job.status.in_(("queued", "running")),
                                               Job.id.not_in(running_apps)).limit(1)):
            raise ConflictError("A job is already running for this project")

    def recover_interrupted(self) -> int:
        with self.db.session() as session:
            stuck = list(session.scalars(select(Modification).where(
                Modification.approval_status.in_((*ACTIVE_MODIFICATION_STATUSES, "applying")))))
            for mod in stuck:
                if mod.approval_status == "applying":
                    mod.error = ("The server stopped while this change was being applied. Check the project's "
                                 "history and working tree; the checkpoint is " + (mod.checkpoint_commit or "unknown"))
                else:
                    mod.error = INTERRUPTED_MESSAGE
                mod.approval_status = "failed"
        return len(stuck)

    @staticmethod
    def get(session, project_id: int, modification_id: int) -> Modification:
        mod = session.get(Modification, modification_id)
        if mod is None or mod.project_id != project_id:
            raise NotFoundError("Modification not found")
        return mod

    def _lock(self, project_id: int) -> asyncio.Lock:
        return self._locks.setdefault(project_id, asyncio.Lock())

    # ================================================================ pipeline (background job)
    def _update(self, modification_id: int, **fields: Any) -> None:
        with self.db.session() as session:
            mod = session.get(Modification, modification_id)
            for key, value in fields.items():
                setattr(mod, key, value)
            mod.ai_requests = session.scalar(select(func.count(UsageRecord.id)).where(
                UsageRecord.project_id == mod.project_id, UsageRecord.created_at >= mod.created_at)) or 0

    def _load(self, modification_id: int) -> tuple[Modification, Project]:
        with self.db.session() as session:
            mod = session.get(Modification, modification_id)
            if mod is None:
                raise NotFoundError("Modification not found")
            return mod, mod.project

    def _ai_context(self, mod: Modification, project: Project) -> AIContext:
        opts = mod.options or {}
        with self.db.session() as session:
            user = session.get(User, mod.user_id)
            return context_for_user(session, user, purpose="modification", provider=opts.get("provider"),
                                    model=opts.get("model"), local_only=bool(opts.get("local_only")),
                                    project_id=project.id, project_local_only=project.local_only)

    def _local_only(self, modification_id: int) -> bool:
        try:
            with self.db.session() as session:
                mod = session.get(Modification, modification_id)
                project = session.get(Project, mod.project_id) if mod else None
            return bool(mod and project and self._ai_context(mod, project).local_only)
        except Exception:  # noqa: BLE001 - only picks the time limit; the request itself reports real problems
            return False

    def _fail(self, modification_id: int, message: str) -> None:
        self._update(modification_id, approval_status="failed", error=message)
        raise JobFailed(message, result={"modification_id": modification_id, "status": "failed"})

    async def run(self, modification_id: int, job: JobContext) -> dict[str, Any]:
        # One time limit for the whole request (every AI call), counted from now: time in the queue is not counted.
        # AI on this computer is much slower, so a request that only uses it gets a longer limit.
        limit = (self.settings.ai_local_job_deadline_seconds if self._local_only(modification_id)
                 else self.settings.ai_job_deadline_seconds)
        deadline = start_job_deadline(limit)
        try:
            return await self._run(modification_id, job)
        except (asyncio.CancelledError, JobCancelled):
            self._update(modification_id, approval_status="cancelled", error="Cancelled by the user")
            raise
        except (AIUnavailableError, AIResponseError) as exc:
            self._fail(modification_id, ai_failure_message(exc))
        except (PlanningError, PatchGenerationError, UnsafePathError, GitOperationError) as exc:
            self._fail(modification_id, getattr(exc, "message", None) or str(exc))
        except JobFailed:
            raise
        except Exception as exc:
            logger.exception("Modification %s crashed", modification_id)
            self._fail(modification_id, SOMETHING_WENT_WRONG + " Nothing in your project was changed.")
        finally:
            end_job_deadline(deadline)
        raise AssertionError("unreachable")

    async def _run(self, modification_id: int, job: JobContext) -> dict[str, Any]:
        s = self.settings
        mod, project = self._load(modification_id)
        root = Path(project.path)
        ctx = self._ai_context(mod, project)
        code_ctx = dataclasses.replace(ctx, purpose="modification.code", prefer_paid=True)  # writing the edits
        warnings: list[str] = []

        # ---- 1. preparing
        self._update(modification_id, stage="preparing")
        job.progress(3, "Preparing the repository")
        if await asyncio.to_thread(self.workspace.ensure_repository, root):
            job.log("Initialised a local git repository with the current files, so changes can be checkpointed "
                    "and rolled back")
        head = await asyncio.to_thread(self.workspace.head, root)
        index: IndexResult = await asyncio.to_thread(
            build_index, root, max_files=s.github_max_files, max_parse_bytes=s.analysis_max_file_bytes)
        await asyncio.to_thread(persist_index, self.db, project.id, index)
        job.log(f"Indexed {len(index.files)} files at {head.branch or 'detached HEAD'} {(head.commit or '')[:10]}")
        if ctx.local_only:
            job.log("This project is restricted to local AI", level="warning")
        job.raise_if_cancelled()

        # ---- 2. retrieving
        self._update(modification_id, stage="retrieving", branch=head.branch, base_commit=head.commit)
        job.progress(10, "Finding the relevant code")
        texts = {f.path: to_internal(f.text) for f in index.files if f.text is not None
                 and f.category not in ("binary", "asset")}
        entries = [e["path"] for e in index.summary.get("entry_points", [])]
        candidates = retrieve(mod.prompt, index.files, index.analyses, entry_points=entries,
                              limit=s.modification_candidate_files)
        focus = [p for p in (mod.options or {}).get("focus_files") or [] if p in texts]
        if focus:  # files named by a failing run's error output come first
            by_path = {c.path: c for c in candidates}
            known = {f.path: f for f in index.files}
            first = []
            for path in focus:
                cand = by_path.pop(path, None) or Candidate(path, 0.0, known[path].category, known[path].language, [])
                cand.reasons = ["named in the error output", *cand.reasons]
                first.append(cand)
            candidates = (first + list(by_path.values()))[:s.modification_candidate_files]
        repo_map = repository_map(index.files, index.analyses, priority=[c.path for c in candidates],
                                  max_files=s.modification_map_files)
        context = {"files_indexed": len(index.files), "candidates": [c.as_dict() for c in candidates]}
        self._update(modification_id, context=context)
        job.log("Most relevant: " + ", ".join(c.path for c in candidates[:5]) if candidates
                else "No file matched the request's words; the AI gets the repository map", level="info")

        # ---- 3. planning
        self._update(modification_id, stage="planning")
        job.progress(20, "Planning the change")
        candidate_texts = {c.path: texts[c.path] for c in candidates if c.path in texts}
        out, shown, rounds = await request_plan(
            self.ai, ctx, prompt=mod.prompt, brief=project_brief(index.summary), repo_map=repo_map,
            contents=candidate_texts, read_file=texts.get, budget_chars=s.modification_context_chars,
            on_shrink=lambda chars: job.log(f"The AI providers refused the request as too large; retrying with "
                                            f"{chars} characters of code context", level="warning"),
            max_files=s.modification_max_files)
        existing = {f.path: {"category": f.category, "size": f.size, "text": texts.get(f.path)} for f in index.files}
        try:
            final = finalize_plan(out.data, existing=existing, max_files=s.modification_max_files,
                                  max_file_bytes=s.analysis_max_file_bytes)
        except PlanTooBig as big:  # re-plan with only the most important files instead of failing
            job.log(f"The plan touched {big.count} files (the limit is {big.limit}); asking the AI to keep only the "
                    "most important ones", level="warning")
            out = await narrow_plan(self.ai, ctx, prompt=mod.prompt, plan=out.data, limit=big.limit)
            final = finalize_plan(out.data, existing=existing, max_files=s.modification_max_files,
                                  max_file_bytes=s.analysis_max_file_bytes, trim=True)
            warnings.append(f"The first plan changed {big.count} files; it was narrowed to the {len(final.changes)} "
                            "that matter most. Ask again for the rest.")
        warnings += final.warnings
        if looks_technical(out.data.summary):  # the summary is for the person, the details are in the code view
            out.data.summary = await plain_summary(self.ai, ctx, prompt=mod.prompt, summary=out.data.summary)
        plan = out.data.model_dump() | {"changes": [c.model_dump() for c in final.changes],
                                        "provider": out.result.provider, "model": out.result.model,
                                        "planning_rounds": rounds}
        context["shown_in_full"] = shown
        self._update(modification_id, plan=plan, summary=out.data.summary[:4000] or None, context=context,
                     warnings=warnings)
        with self.db.session() as session:
            conversation = session.scalar(select(Conversation).where(
                Conversation.project_id == project.id, Conversation.prompt == mod.prompt)
                .order_by(Conversation.id.desc()).limit(1))
            if conversation is not None:
                conversation.ai_response = out.data.summary
                conversation.provider, conversation.model = out.result.provider, out.result.model
        job.log(f"Plan by {out.result.provider}/{out.result.model} ({rounds} round(s)): "
                + ", ".join(f"{c.action} {c.path}" for c in final.changes))
        job.raise_if_cancelled()

        # Exact bytes of every file the plan touches (for conflict detection and exact rollback).
        base_bytes: dict[str, bytes] = {}
        for change in final.changes:
            if change.action == "create":
                continue
            data = resolve_inside(root, change.path).read_bytes()
            if _sha1(data) != next(f.sha1 for f in index.files if f.path == change.path):
                raise PlanningError(f"'{change.path}' changed while the modification was being prepared; try again")
            if change.action == "modify":
                try:
                    data.decode("utf-8")
                except UnicodeDecodeError:
                    raise PlanningError(f"'{change.path}' is not UTF-8 text and cannot be edited safely") from None
            base_bytes[change.path] = data

        # ---- 4. editing
        self._update(modification_id, stage="editing")
        plan_text = "\n".join([f"Summary: {out.data.summary}", f"Approach: {out.data.approach}"]
                              + [f"- {c.action} {c.path}: {c.description}" for c in final.changes]
                              + ([f"Conventions: {'; '.join(out.data.conventions)}"] if out.data.conventions else []))
        originals: dict[str, str | None] = {}
        proposed: dict[str, str | None] = {}
        descriptions = {c.path: c.description for c in final.changes}
        actions = {c.path: c.action for c in final.changes}
        related_order = [c.path for c in final.changes if c.path in texts] + [p for p in shown if p in texts]
        related = {p: texts[p] for p in dict.fromkeys(related_order)}
        total = len(final.changes)
        for number, change in enumerate(final.changes, start=1):
            job.progress(30 + int(45 * (number - 1) / total), f"{change.action.capitalize()} {change.path} "
                                                              f"({number}/{total})")
            if change.action == "delete":
                originals[change.path], proposed[change.path] = texts.get(change.path, ""), None
                continue
            if change.action == "create":
                result = await create_file(
                    self.ai, code_ctx, request=mod.prompt, plan_text=plan_text, path=change.path,
                    description=change.description, related=related, context_chars=s.modification_context_chars // 2,
                    max_output_tokens=s.generation_max_output_tokens)
                originals[change.path], proposed[change.path] = None, result.content
            else:
                current = texts[change.path]
                result = await edit_file(
                    self.ai, code_ctx, request=mod.prompt, plan_text=plan_text, path=change.path,
                    description=change.description, current=current, related=related,
                    context_chars=s.modification_context_chars // 2, max_output_tokens=s.modification_edit_output_tokens,
                    retries=s.modification_edit_retries, updated=set(proposed))
                if result.content == current:
                    warnings.append(f"The AI's edits left '{change.path}' unchanged; it is not part of the proposal")
                    continue
                originals[change.path], proposed[change.path] = current, result.content
            # Later files see this file as it will be after the change (e.g. tests see new functions).
            related[change.path] = proposed[change.path]
            last = result.results[-1]
            job.log(f"{change.action} {change.path}: {last.provider}/{last.model}"
                    + (f" after {result.attempts} attempts" if result.attempts > 1 else ""))
            self._update(modification_id, warnings=warnings)
            job.raise_if_cancelled()
        if not proposed:
            raise PlanningError(NO_CHANGE_MESSAGE)

        # ---- 5. validating (+ bounded corrections)
        self._update(modification_id, stage="validating")
        job.progress(78, "Validating the proposed changes")
        report = await asyncio.to_thread(validate_changes, index, originals, proposed)
        attempts = 0
        best_proposed, best_report = dict(proposed), report  # a correction can make things worse: keep the best
        ai_stopped = False
        while not report["passed"] and attempts < s.max_correction_attempts and not job_out_of_time() and not ai_stopped:
            fixable = {p: probs for p, probs in problems_by_file(report, proposed).items() if proposed.get(p) is not None}
            if not fixable:
                break
            attempts += 1
            self._update(modification_id, stage="correcting", correction_attempts=attempts)
            job.progress(80 + attempts * 3, f"Correction round {attempts}: {len(fixable)} file(s)")
            for path, problems in fixable.items():
                try:
                    result = await edit_file(
                        self.ai, code_ctx, request=mod.prompt, plan_text=plan_text, path=path,
                        description=descriptions.get(path, ""), current=proposed[path], related=related,
                        context_chars=s.modification_context_chars // 2,
                        max_output_tokens=s.modification_edit_output_tokens, retries=s.modification_edit_retries,
                        problems=problems, updated=set(proposed))
                    proposed[path] = related[path] = result.content
                except PatchGenerationError as exc:
                    job.log(f"Correction of {path} failed: {exc}", level="warning")
                except AIUnavailableError as exc:
                    # The change is already made: show it with what is still wrong instead of throwing it away.
                    if not job_out_of_time():
                        job.log(f"The AI stopped answering during the corrections: {exc}", level="warning")
                        warnings.append("The AI stopped answering before it could fix every problem the check found")
                    ai_stopped = True
                    break
            report = await asyncio.to_thread(validate_changes, index, originals, proposed)
            if len(report["errors"]) < len(best_report["errors"]):
                best_proposed, best_report = dict(proposed), report
        if len(report["errors"]) > len(best_report["errors"]):
            job.log(f"The corrections made it worse ({len(report['errors'])} problems instead of "
                    f"{len(best_report['errors'])}); keeping the better version", level="warning")
            proposed.update(best_proposed)
            related.update({p: t for p, t in best_proposed.items() if t is not None})
            report = best_report
        if not report["passed"] and job_out_of_time():
            job.log("The time limit was reached; the remaining corrections were skipped", level="warning")
            warnings.append("The time limit was reached before every problem could be corrected")
        job.log("Validation passed" if report["passed"] else
                f"Validation found {len(report['errors'])} error(s) the corrections did not resolve",
                level="info" if report["passed"] else "warning")

        # ---- 6. diffing
        self._update(modification_id, stage="diffing")
        proposal: list[dict[str, Any]] = []
        for path, new in proposed.items():
            action = actions[path]
            raw = base_bytes.get(path)
            fmt = detect_format(raw.decode("utf-8", errors="replace")) if raw is not None else None
            old = originals.get(path)
            diff = unified_diff(path, old, new)
            additions, deletions = diff_stats(diff)
            entry: dict[str, Any] = {
                "path": path, "action": action, "description": descriptions.get(path, ""),
                "base_sha1": _sha1(raw) if raw is not None else None,
                "base_b64": base64.b64encode(raw).decode() if raw is not None else None,
                "diff": diff, "additions": additions, "deletions": deletions,
                "flags": change_flags(action, old, deletions, replace_ratio=s.modification_replace_ratio),
            }
            if new is not None:
                file_text = to_file(new, fmt) if fmt else new
                entry["new_content"] = file_text
                entry["new_sha1"] = _sha1(file_text.encode("utf-8"))
            proposal.append(entry)
        dirty = await asyncio.to_thread(self.workspace.changed_paths, root,
                                        [e["path"] for e in proposal if e["action"] != "create"])
        for path in dirty:
            warnings.append(f"'{path}' has uncommitted changes; commit or discard them before applying")
        flags = sorted({f for e in proposal for f in e["flags"]})
        self._update(
            modification_id, stage="done", approval_status="pending", proposal=proposal, validation=report,
            warnings=warnings, changed_files=[e["path"] for e in proposal],
            diff="".join(e["diff"] for e in proposal), error=None)
        job.progress(100, "Proposal ready for review")
        return {"modification_id": modification_id, "status": "pending", "files": len(proposal),
                "additions": sum(e["additions"] for e in proposal), "deletions": sum(e["deletions"] for e in proposal),
                "validation_passed": report["passed"], "needs_approval_for": flags}

    # ================================================================ approval
    @staticmethod
    def requirements(mod: Modification) -> list[str]:
        needs = set()
        for entry in mod.proposal or []:
            if "delete" in entry["flags"]:
                needs.add("approve_deletions")
            if "replace" in entry["flags"]:
                needs.add("approve_replacements")
        if mod.validation and not mod.validation.get("passed", True):
            needs.add("accept_validation_errors")
        return sorted(needs)

    def reject(self, session, project_id: int, modification_id: int) -> Modification:
        mod = self.get(session, project_id, modification_id)
        if mod.approval_status != "pending":
            raise ConflictError(f"Only a pending proposal can be rejected (this one is '{mod.approval_status}')")
        mod.approval_status = "rejected"
        return mod

    async def apply(self, project_id: int, body: ApplyIn) -> dict[str, Any]:
        async with self._lock(project_id):
            with self.db.session() as session:
                mod = self.get(session, project_id, body.modification_id)
                if mod.approval_status != "pending":
                    raise ConflictError(f"Only a pending proposal can be applied (this one is '{mod.approval_status}')")
                self._ensure_idle(session, project_id)
                missing = [flag for flag in self.requirements(mod) if not getattr(body, flag)]
                if missing:
                    details = {"files": {e["path"]: e["flags"] for e in mod.proposal or [] if e["flags"]},
                               "required": missing}
                    raise BadRequestError("This proposal needs explicit approval: set " + ", ".join(missing)
                                          + " to true after reviewing the diff", details=details)
            return await asyncio.to_thread(self._apply_sync, project_id, body.modification_id)

    def _apply_sync(self, project_id: int, modification_id: int) -> dict[str, Any]:
        mod, project = self._load(modification_id)
        root = Path(project.path)
        proposal = mod.proposal or []
        paths = [e["path"] for e in proposal]
        conflicts = []
        for e in proposal:
            current = _disk_sha1(resolve_inside(root, e["path"]))
            if current != e["base_sha1"]:
                conflicts.append(e["path"])
        if conflicts:
            raise ConflictError("These files changed after the proposal was made; ask for a new modification: "
                                + ", ".join(conflicts), details={"files": conflicts})
        dirty = self.workspace.changed_paths(root, [e["path"] for e in proposal if e["action"] != "create"])
        if dirty:
            raise ConflictError("These files have uncommitted changes; commit or discard them first: "
                                + ", ".join(dirty), details={"files": dirty})
        head = self.workspace.head(root)
        tag = self.workspace.tag_checkpoint(root, f"ai-checkpoint-{mod.id}", head.commit) if head.commit else None
        self._update(modification_id, approval_status="applying", checkpoint_commit=head.commit, branch=head.branch)

        written: list[dict[str, Any]] = []
        try:
            for e in proposal:
                written.append(e)
                if e["action"] == "delete":
                    _remove(root, e["path"])
                else:
                    data = e["new_content"].encode("utf-8")
                    if len(data) > self.settings.analysis_max_file_bytes:
                        raise UnsafePathError(f"{e['path']} would be {len(data)} bytes")
                    _write_bytes(root, e["path"], data)
            first_line = mod.prompt.strip().splitlines()[0][:72]
            message = (f"AI modification #{mod.id}: {first_line}\n\n{(mod.summary or '').strip()}\n\n"
                       f"Checkpoint before this change: {head.commit}\nFiles:\n"
                       + "\n".join(f"  {e['action']} {e['path']}" for e in proposal))
            commit = self.workspace.commit_paths(root, paths, message)
        except Exception as exc:
            restore_errors = self._restore(root, written)
            self.workspace.unstage(root, paths)
            detail = getattr(exc, "message", None) or str(exc)
            logger.warning("Applying change %s failed: %s", modification_id, redact(detail))
            if restore_errors:
                self._update(modification_id, approval_status="failed",
                             error=f"Applying failed ({detail}) and restoring failed for: {', '.join(restore_errors)}")
                raise ConflictError(f"Applying failed and some files could not be restored: {restore_errors}. "
                                    f"Checkpoint: {head.commit}") from None
            self._update(modification_id, approval_status="pending",
                         error="Applying the change failed, so every file was put back as it was. Please try again.")
            raise ConflictError("Applying the change failed, so every file was put back as it was. "
                                "Please try again.") from None

        self._update(modification_id, approval_status="applied", applied_commit=commit, applied_at=utcnow(), error=None)
        index = self._reindex(project)
        tests = self._related_tests(mod, index, paths)
        return {"commit": commit, "checkpoint_commit": head.commit, "checkpoint_tag": tag,
                "tests": tests | {"executed": False, "note": TESTS_NOTE.replace("{id}", str(project_id))}}

    def _restore(self, root: Path, entries: list[dict[str, Any]]) -> list[str]:
        """Put the pre-change bytes back for ``entries``. Returns paths that could not be restored."""
        failed = []
        for e in reversed(entries):
            try:
                if e["action"] == "create":
                    _remove(root, e["path"])
                else:
                    _write_bytes(root, e["path"], base64.b64decode(e["base_b64"]))
            except Exception:  # noqa: BLE001 - keep restoring the others
                logger.exception("Could not restore %s", e["path"])
                failed.append(e["path"])
        return failed

    def _reindex(self, project: Project) -> IndexResult | None:
        try:
            index = build_index(Path(project.path), max_files=self.settings.github_max_files,
                                max_parse_bytes=self.settings.analysis_max_file_bytes)
            persist_index(self.db, project.id, index)
        except Exception:  # noqa: BLE001 - the change is committed; a stale index is not fatal
            logger.exception("Re-indexing project %s failed", project.id)
            return None
        with self.db.session() as session:
            p = session.get(Project, project.id)
            if p.repository is not None:
                analysis = dict(index.summary)
                if p.repository.analysis and "repository" in p.repository.analysis:
                    analysis["repository"] = p.repository.analysis["repository"]
                p.repository.analysis = analysis
                p.repository.file_count = analysis["stats"]["files"]
                p.repository.analyzed_at = utcnow()
        return index

    @staticmethod
    def _related_tests(mod: Modification, index: IndexResult | None, paths: list[str]) -> dict[str, list[str]]:
        """``identified``: existing test files touched by or importing the changed files (or named by the
        plan); ``suggested``: the AI's other notes about tests to add or update."""
        existing = {f.path for f in index.files} if index is not None else set()
        found = [p for p in paths if is_test_path(p)]
        if index is not None:
            graph = internal_import_graph(index.analyses, package_mains(index.files))
            changed = set(paths)
            found += [src for src, targets in graph.items() if is_test_path(src) and changed & set(targets)]
        suggested = []
        for note in (mod.plan or {}).get("tests", []):
            if isinstance(note, str):
                (found if note.strip() in existing else suggested).append(note.strip())
        return {"identified": list(dict.fromkeys(found))[:30], "suggested": suggested[:15]}

    # ================================================================ rollback
    async def revert(self, project_id: int, modification_id: int) -> dict[str, Any]:
        async with self._lock(project_id):
            with self.db.session() as session:
                mod = self.get(session, project_id, modification_id)
                if mod.approval_status != "applied":
                    raise ConflictError(f"Only an applied modification can be reverted (this one is "
                                        f"'{mod.approval_status}')")
                self._ensure_idle(session, project_id)
            return await asyncio.to_thread(self._revert_sync, modification_id)

    def _revert_sync(self, modification_id: int) -> dict[str, Any]:
        mod, project = self._load(modification_id)
        root = Path(project.path)
        proposal = mod.proposal or []
        changed_since = []
        for e in proposal:
            current = _disk_sha1(resolve_inside(root, e["path"]))
            if current != e.get("new_sha1"):  # None for deleted files: must still be absent
                changed_since.append(e["path"])
        if changed_since:
            raise ConflictError("These files changed after the modification was applied (by you or a later "
                                "modification); revert or undo those changes first: " + ", ".join(changed_since),
                                details={"files": changed_since})
        dirty = self.workspace.changed_paths(root, [e["path"] for e in proposal])
        if dirty:
            raise ConflictError("These files have uncommitted changes; commit or discard them first: "
                                + ", ".join(dirty), details={"files": dirty})
        paths = [e["path"] for e in proposal]
        try:
            for e in proposal:
                if e["action"] == "create":
                    _remove(root, e["path"])
                else:
                    _write_bytes(root, e["path"], base64.b64decode(e["base_b64"]))
            commit = self.workspace.commit_paths(
                root, paths, f"Revert AI modification #{mod.id}\n\nRestores the files to checkpoint "
                             f"{mod.checkpoint_commit}.\nReverted commit: {mod.applied_commit}")
        except Exception as exc:
            # Put the applied versions back, so the project is exactly as before the attempt.
            for e in proposal:
                try:
                    if e["action"] == "delete":
                        _remove(root, e["path"])
                    else:
                        _write_bytes(root, e["path"], e["new_content"].encode("utf-8"))
                except Exception:  # noqa: BLE001
                    logger.exception("Could not re-apply %s after a failed revert", e["path"])
            self.workspace.unstage(root, paths)
            logger.warning("Undoing change %s failed: %s", modification_id,
                           redact(getattr(exc, "message", None) or str(exc)))
            raise ConflictError("The change could not be undone, so the files were left as they were. "
                                "Please try again.") from None
        self._update(modification_id, approval_status="reverted", revert_commit=commit, reverted_at=utcnow())
        self._reindex(project)
        return {"commit": commit}

    # ================================================================ history
    def history(self, session, project: Project, limit: int) -> dict[str, Any]:
        root = Path(project.path)
        mods = list(session.scalars(select(Modification).where(Modification.project_id == project.id)
                                    .order_by(Modification.id.desc())))
        if not self.workspace.is_repository(root):
            return {"branch": None, "head": None, "working_tree": None, "commits": [], "modifications": mods}
        head = self.workspace.head(root)
        by_commit = {}
        for m in mods:
            if m.applied_commit:
                by_commit[m.applied_commit] = m.id
            if m.revert_commit:
                by_commit[m.revert_commit] = m.id
        commits = self.workspace.log(root, limit) if head.commit else []
        for c in commits:
            c["modification_id"] = by_commit.get(c["commit"])
        tree = self.workspace.git.status(root)
        return {"branch": head.branch, "head": head.commit, "working_tree": tree, "commits": commits,
                "modifications": mods}
