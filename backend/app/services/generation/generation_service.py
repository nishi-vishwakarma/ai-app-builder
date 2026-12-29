"""Prompt-to-application pipeline.

Stages (each result is persisted on the ``Generation`` row as soon as it exists):

1. requirements   -> may pause for clarification ("ask" mode)
2. architecture
3. file manifest  -> ordered so dependencies are written first
4. code, one file per AI request, written safely under the project folder
5. static validation (nothing is executed)
6. up to ``max_correction_attempts`` AI correction rounds, re-validating each time

A run that fails (e.g. no AI available) or is cancelled can be resumed: stages
and files already completed are not requested again.
"""

from __future__ import annotations

import dataclasses

import asyncio
import logging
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
from app.core.plain_errors import SOMETHING_WENT_WRONG, ai_problem
from app.database.connection import Database
from app.models._common import utcnow
from app.models.conversation import Conversation
from app.models.generation import ACTIVE_GENERATION_STATUSES, Generation
from app.models.jobs import Job
from app.models.project import Project
from app.services.project_count import counted_projects
from app.models.usage import UsageRecord
from app.models.user import User
from app.schemas.generation import ArchitecturePlan, PlannedFile, RequirementAnalysis, ValidationReport
from app.schemas.project import ClarificationAnswer, GenerateIn
from app.services.generation.app_shape import WEB_APP, choose_shape
from app.services.generation.architecture_generator import generate_architecture, requirements_brief
from app.services.generation.code_generator import CodeGenerationError, generate_file
from app.services.generation.feature_check import ask_which_features
from app.services.generation.file_planner import PlanningError, finalize_manifest, request_manifest
from app.services.generation.project_validator import validate_project
from app.services.generation.prompt_analyzer import normalize_prompt
from app.services.generation.requirement_extractor import (
    VAGUE_NOTE,
    essential_questions,
    extract_requirements,
    refused_as_vague,
)
from app.services.jobs.job_store import INTERRUPTED_MESSAGE, JobStore
from app.services.jobs.runner import JobCancelled, JobContext, JobFailed, JobRunner
from app.services.llm.provider_manager import AIContext, ProviderManager
from app.services.llm.selection import context_for_user
from app.services.llm.usage_tracker import start_of_utc_day
from app.utils.file_utils import UnsafePathError, read_text_file, slugify, write_text_file
from app.utils.language_detector import detect_language

logger = logging.getLogger(__name__)

PROJECT_STATUS_FOR = {
    "queued": "generating", "analyzing": "generating", "planning": "generating", "generating": "generating",
    "validating": "generating", "correcting": "generating", "needs_clarification": "needs_input",
    "succeeded": "ready", "validation_failed": "validation_failed", "failed": "failed", "cancelled": "cancelled",
}


# The steps that write code: the best model (the owner's allowed paid one) goes first for these.
CODE_WRITING_PURPOSES = ("generation.code", "generation.correction")


def _wrote_files(files: list[dict] | None) -> bool:
    return any(f.get("status") in ("generated", "corrected") for f in files or [])


def _unfixed_message(problems: int, tries: int) -> str:
    """Why a build stopped with problems left in its code, in plain words (shown after "The build didn't finish: ")."""
    what = "1 problem" if problems == 1 else f"{problems} problems"
    after = "after 1 try" if tries == 1 else f"after {tries} tries" if tries else "and had no tries left"
    listed = "It is" if problems == 1 else "They are"
    return (f"the AI couldn't fix {what} in the code {after}. {listed} listed under \"What the check found\". "
            "Press Try again, or choose a stronger AI in Settings.")


class GenerationService:
    def __init__(
        self, settings: Settings, db: Database, ai: ProviderManager, store: JobStore, runner: JobRunner
    ):
        self.settings = settings
        self.db = db
        self.ai = ai
        self.store = store
        self.runner = runner

    # ================================================================== requests (sync, in API session)
    def start(self, session, user: User, body: GenerateIn) -> tuple[Project, Generation, str]:
        prompt = normalize_prompt(body.prompt, self.settings)
        self._check_provider(body.provider)
        projects = counted_projects(session, user.id)
        if self.settings.max_projects_per_user and projects >= self.settings.max_projects_per_user:
            raise UsageLimitExceededError(
                f"Project limit reached ({self.settings.max_projects_per_user}); delete a project first",
                details={"limit": self.settings.max_projects_per_user},
            )
        today = self.generations_today(session, user.id)
        if self.settings.max_generations_per_day and today >= self.settings.max_generations_per_day:
            raise UsageLimitExceededError(
                f"Daily generation limit reached ({self.settings.max_generations_per_day}); try again tomorrow (UTC)",
                details={"limit": self.settings.max_generations_per_day},
            )

        name = body.name or self._default_name(session, user.id, prompt)
        if session.scalar(select(Project.id).where(Project.user_id == user.id, Project.name == name)):
            raise ConflictError(f"You already have a project named '{name}'")

        project = Project(
            user_id=user.id, name=name, project_type="generated", status="generating",
            path=f"pending-{utcnow().timestamp()}-{user.id}", local_only=body.local_only,
        )
        session.add(project)
        session.flush()
        folder = self.settings.generated_projects_dir / f"u{user.id}" / f"{project.id}-{slugify(name)}"
        if folder.exists() and any(folder.iterdir()):
            raise ConflictError("The project folder already exists and is not empty; it was not overwritten")
        folder.mkdir(parents=True, exist_ok=True)
        project.path = str(folder.resolve())

        generation = Generation(
            project_id=project.id, user_id=user.id, prompt=prompt, status="queued", stage="queued",
            options={"provider": body.provider, "model": body.model, "local_only": body.local_only,
                     "clarification_mode": body.clarification_mode, "auto_named": not body.name},
            run_count=1,
        )
        session.add(generation)
        session.add(Conversation(project_id=project.id, user_id=user.id, prompt=prompt))
        session.flush()
        job_id = self.store.create(user_id=user.id, job_type="generation", project_id=project.id, session=session)
        generation.job_id = job_id
        return project, generation, job_id

    def clarify(self, session, user: User, project: Project, answers: list[ClarificationAnswer]) -> tuple[Generation, str]:
        generation = self.latest(session, project.id)
        if generation is None or generation.status != "needs_clarification":
            raise ConflictError("This project is not waiting for clarification")
        self._ensure_idle(session, project.id)
        analysis = RequirementAnalysis.model_validate(generation.requirements)
        by_index = {a.index: a.answer.strip() for a in answers}
        bad = [i for i in by_index if i >= len(analysis.ambiguities)]
        if bad:
            raise BadRequestError(f"Unknown question index(es): {bad}")
        missing = [i for i in essential_questions(analysis) if i not in by_index]
        if missing:
            raise BadRequestError("Every essential question must be answered", details={"unanswered": missing})
        generation.clarifications = self._clarifications(analysis, by_index)
        generation.status, generation.stage, generation.error = "queued", "queued", None
        project.status = "generating"
        text = "\n".join(f"Q: {c['question']}\nA: {c['answer']}" for c in generation.clarifications if c["source"] == "user")
        session.add(Conversation(project_id=project.id, user_id=user.id, prompt=text))
        job_id = self.store.create(user_id=user.id, job_type="generation", project_id=project.id, session=session)
        generation.job_id = job_id
        return generation, job_id

    def retry(self, session, user: User, project: Project) -> tuple[Generation, str]:
        generation = self.latest(session, project.id)
        if generation is None or generation.status not in ("failed", "cancelled"):
            raise ConflictError("Only a failed or cancelled generation can be resumed")
        self._ensure_idle(session, project.id)
        if generation.requirements is not None and not generation.requirements.get("is_software_request", True):
            raise ConflictError("This request was rejected during analysis; start a new generation instead")
        if generation.run_count > self.settings.generation_max_resumes:
            raise UsageLimitExceededError(
                f"This generation was already resumed {self.settings.generation_max_resumes} times"
            )
        generation.run_count += 1
        generation.status, generation.stage, generation.error = "queued", "queued", None
        project.status = "generating"
        job_id = self.store.create(user_id=user.id, job_type="generation", project_id=project.id,
                                   message="Queued (resuming)", session=session)
        generation.job_id = job_id
        return generation, job_id

    def submit(self, generation_id: int, job_id: str) -> None:
        self.runner.submit(job_id, lambda job: self.run(generation_id, job))

    # ================================================================== helpers
    def generations_today(self, session, user_id: int) -> int:
        """Builds started today. A build that failed before writing any file (e.g. refused, or the AI services
        were down) is not counted: it gave the person nothing."""
        rows = session.execute(
            select(Generation.status, Generation.files).where(
                Generation.user_id == user_id, Generation.created_at >= start_of_utc_day()
            )
        ).all()
        return sum(1 for status, files in rows if not (status in ("failed", "cancelled") and not _wrote_files(files)))

    @staticmethod
    def latest(session, project_id: int) -> Generation | None:
        return session.scalar(
            select(Generation).where(Generation.project_id == project_id).order_by(Generation.id.desc()).limit(1)
        )

    @staticmethod
    def _ensure_idle(session, project_id: int) -> None:
        active = session.scalar(
            select(Job.id).where(Job.project_id == project_id, Job.status.in_(("queued", "running"))).limit(1)
        )
        if active:
            raise ConflictError("A job is already running for this project")

    def _check_provider(self, provider: str | None) -> None:
        if provider is not None and provider not in self.ai.all_provider_names():
            raise BadRequestError(f"Unknown AI provider '{provider}'")

    @staticmethod
    def _default_name(session, user_id: int, prompt: str) -> str:
        words = [w for w in prompt.replace("\n", " ").split(" ") if w][:6]
        base = " ".join(words)[:80].strip(" .,;:") or "Generated app"
        existing = set(session.scalars(select(Project.name).where(Project.user_id == user_id)))
        name, n = base, 2
        while name in existing:
            name, n = f"{base} ({n})", n + 1
        return name

    @staticmethod
    def _clarifications(analysis: RequirementAnalysis, answers: dict[int, str]) -> list[dict[str, Any]]:
        result = []
        for i, amb in enumerate(analysis.ambiguities):
            if i in answers:
                result.append({"index": i, "question": amb.question, "answer": answers[i], "source": "user"})
            elif amb.assumed_default:
                result.append({"index": i, "question": amb.question, "answer": amb.assumed_default, "source": "assumed"})
        return result

    def _update(self, generation_id: int, **fields: Any) -> None:
        with self.db.session() as session:
            generation = session.get(Generation, generation_id)
            for key, value in fields.items():
                setattr(generation, key, value)
            if "status" in fields:
                generation.project.status = PROJECT_STATUS_FOR[fields["status"]]
            generation.ai_requests = session.scalar(
                select(func.count(UsageRecord.id)).where(
                    UsageRecord.project_id == generation.project_id, UsageRecord.created_at >= generation.created_at
                )
            ) or 0

    def _ai_context(self, generation: Generation, purpose: str) -> AIContext:
        with self.db.session() as session:
            user = session.get(User, generation.user_id)
            project = session.get(Project, generation.project_id)
            opts = generation.options or {}
            ctx = context_for_user(
                session, user, purpose=purpose, provider=opts.get("provider"), model=opts.get("model"),
                local_only=bool(opts.get("local_only")), project_id=project.id, project_local_only=project.local_only,
            )
            return dataclasses.replace(ctx, prefer_paid=purpose in CODE_WRITING_PURPOSES)

    def _shape(self, generation_id: int, gen: Generation) -> str:
        """The kind of app this build makes, chosen once and kept with the build so every step (and Try again)
        agrees: a simple page when the description asks for one or only the AI on the person's computer builds.
        A build that already has a design from before the choice existed stays a full web app."""
        opts = dict(gen.options or {})
        if opts.get("shape"):
            return opts["shape"]
        local = self._ai_context(gen, "generation.requirements").local_only
        opts["shape"] = WEB_APP if gen.architecture is not None else choose_shape(gen.prompt, local_only=local)
        self._update(generation_id, options=opts)
        gen.options = opts  # this copy is used again later in the run
        return opts["shape"]

    def recover_interrupted(self) -> int:
        """Called at startup: runs left active by a stopped server are marked failed (and resumable)."""
        with self.db.session() as session:
            stuck = list(session.scalars(select(Generation).where(Generation.status.in_(ACTIVE_GENERATION_STATUSES))))
            for generation in stuck:
                generation.status, generation.error = "failed", INTERRUPTED_MESSAGE
                generation.project.status = "failed"
        return len(stuck)

    # ================================================================== the pipeline (background job)
    async def run(self, generation_id: int, job: JobContext) -> dict[str, Any]:
        try:
            return await self._run(generation_id, job)
        except (asyncio.CancelledError, JobCancelled):
            self._update(generation_id, status="cancelled", error="Cancelled by the user")
            raise
        except (AIUnavailableError, AIResponseError) as exc:
            logger.warning("Generation %s stopped: %s (%s)", generation_id, exc.message, exc.details)
            self._fail(generation_id, ai_problem(exc) + " The finished steps are kept: press Try again to continue.")
        except (PlanningError, CodeGenerationError, UnsafePathError) as exc:
            self._fail(generation_id, str(exc))
        except JobFailed:
            raise
        except Exception as exc:
            logger.exception("Generation %s crashed", generation_id)
            self._fail(generation_id, SOMETHING_WENT_WRONG)
        raise AssertionError("unreachable")

    def _fail(self, generation_id: int, message: str, details: dict | None = None) -> None:
        self._update(generation_id, status="failed", error=message)
        raise JobFailed(message, result={"generation_id": generation_id, "status": "failed", "details": details or {}})

    def _load(self, generation_id: int) -> Generation:
        with self.db.session() as session:
            generation = session.get(Generation, generation_id)
            if generation is None:
                raise NotFoundError("Generation not found")
            return generation

    async def _run(self, generation_id: int, job: JobContext) -> dict[str, Any]:
        s = self.settings
        gen = self._load(generation_id)
        root = Path(self._project_path(gen.project_id))
        warnings: list[str] = list(gen.warnings or [])
        shape = self._shape(generation_id, gen)

        # ---- 1. requirements -----------------------------------------------------------------
        if gen.requirements is None:
            self._update(generation_id, status="analyzing", stage="requirements")
            job.progress(3, "Analysing requirements")
            out = await extract_requirements(
                self.ai, gen.prompt, self._ai_context(gen, "generation.requirements"),
                max_output_tokens=s.generation_max_output_tokens, shape=shape,
            )
            if refused_as_vague(out.data):  # vague but harmless: pick a sensible app instead of refusing
                job.log(f"The request was called vague ({out.data.rejection_reason}); choosing a sensible app instead")
                out = await extract_requirements(
                    self.ai, gen.prompt + VAGUE_NOTE, self._ai_context(gen, "generation.requirements"),
                    max_output_tokens=s.generation_max_output_tokens, shape=shape,
                )
            self._update(generation_id, requirements=out.data.model_dump())
            job.log(f"Requirements extracted by {out.result.provider}/{out.result.model}: "
                    f"{len(out.data.functional_requirements)} functional requirement(s)")
            gen = self._load(generation_id)
        analysis = RequirementAnalysis.model_validate(gen.requirements)
        if not analysis.is_software_request:
            reason = analysis.rejection_reason or "The prompt is not a request to build software"
            self._update(generation_id, status="failed", error=f"Request rejected: {reason}")
            raise JobFailed(f"Request rejected: {reason}", result={"generation_id": generation_id, "status": "failed"})
        with self.db.session() as session:
            project = session.get(Project, gen.project_id)
            project.description = analysis.summary[:2000] or None
            # A name derived from the first words of the prompt is a placeholder: use the app's own name.
            better = " ".join((analysis.app_name or "").split())[:80].strip(" .,;:")
            if gen.options.get("auto_named") and better and project.name != better:
                taken = set(session.scalars(select(Project.name).where(
                    Project.user_id == project.user_id, Project.id != project.id)))
                name, n = better, 2
                while name in taken:
                    name, n = f"{better} ({n})", n + 1
                project.name = name

        if gen.clarifications is None:
            essential = essential_questions(analysis)
            if essential and gen.options.get("clarification_mode", "ask") == "ask":
                self._update(generation_id, status="needs_clarification", stage="clarification")
                job.log(f"{len(essential)} essential question(s) need an answer before planning", level="warning")
                return {"generation_id": generation_id, "status": "needs_clarification",
                        "questions": [a.model_dump() | {"index": i} for i, a in enumerate(analysis.ambiguities)]}
            clarifications = self._clarifications(analysis, {})
            self._update(generation_id, clarifications=clarifications)
            gen = self._load(generation_id)
        job.raise_if_cancelled()

        # ---- 2. architecture ---------------------------------------------------------------------
        if gen.architecture is None:
            self._update(generation_id, status="planning", stage="architecture")
            job.progress(12, "Designing the architecture")
            out = await generate_architecture(
                self.ai, analysis, gen.clarifications, self._ai_context(gen, "generation.architecture"),
                max_files=s.generation_max_files, max_output_tokens=s.generation_max_output_tokens, shape=shape,
            )
            self._update(generation_id, architecture=out.data.model_dump())
            job.log(f"Architecture by {out.result.provider}/{out.result.model}: language={out.data.stack.language}, "
                    f"backend={out.data.stack.backend}, frontend={out.data.stack.frontend}")
            gen = self._load(generation_id)
        architecture = ArchitecturePlan.model_validate(gen.architecture)
        job.raise_if_cancelled()

        # ---- 3. file manifest ----------------------------------------------------------------------
        if gen.manifest is None:
            self._update(generation_id, status="planning", stage="file_plan")
            job.progress(20, "Planning files")
            out = await request_manifest(
                self.ai, analysis, gen.clarifications, architecture, self._ai_context(gen, "generation.file_plan"),
                max_files=s.generation_max_files, max_output_tokens=s.generation_max_output_tokens, shape=shape,
            )
            ordered, plan_warnings = finalize_manifest(out.data, architecture, max_files=s.generation_max_files,
                                                       shape=shape)
            warnings += plan_warnings
            entry = out.data.entry_point
            if shape != WEB_APP and entry not in {f.path for f in ordered}:  # a page's server was left out
                pages = [f.path for f in ordered if f.path.lower().endswith((".html", ".htm"))]
                entry = next((p for p in pages if p.lower() == "index.html"), pages[0])
            manifest = {"entry_point": entry, "files": [f.model_dump() for f in ordered]}
            files_state = [{"path": f.path, "status": "pending", "attempts": 0} for f in ordered]
            self._update(generation_id, manifest=manifest, files=files_state, warnings=warnings)
            job.log(f"File plan: {len(ordered)} file(s), entry point {out.data.entry_point}")
            gen = self._load(generation_id)

        planned = [PlannedFile.model_validate(f) for f in gen.manifest["files"]]
        files_state: list[dict[str, Any]] = [dict(f) for f in gen.files or []]
        brief = requirements_brief(analysis, gen.clarifications) + "\n\nArchitecture (JSON):\n" + architecture.model_dump_json()
        listing = "\n".join(f"- {f.path} ({f.file_type}): {f.purpose}" for f in planned)

        # ---- 4. code, one file at a time ----------------------------------------------------------------
        generated: dict[str, str] = {}
        for entry in files_state:
            if entry["status"] in ("generated", "corrected"):
                try:
                    generated[entry["path"]] = read_text_file(root, entry["path"], max_bytes=s.generation_max_file_bytes)
                except (FileNotFoundError, UnsafePathError):
                    entry["status"] = "pending"  # file vanished: regenerate it
        pending = [f for f in planned if next(e for e in files_state if e["path"] == f.path)["status"] == "pending"]
        total = len(planned)
        self._update(generation_id, status="generating", stage="code")
        for planned_file in pending:
            job.raise_if_cancelled()
            number = len(generated) + 1
            job.progress(25 + int(55 * (number - 1) / max(total, 1)), f"Writing {planned_file.path} ({number}/{total})")
            out = await generate_file(
                self.ai, self._ai_context(gen, "generation.code"), project_brief=brief, plan_listing=listing,
                target=planned_file, generated=generated, max_output_tokens=s.generation_max_output_tokens,
                context_chars=s.generation_context_chars, shape=shape,
            )
            _, size, digest = write_text_file(root, planned_file.path, out.content, max_bytes=s.generation_max_file_bytes)
            generated[planned_file.path] = out.content
            entry = next(e for e in files_state if e["path"] == planned_file.path)
            entry.update(status="generated", bytes=size, sha256=digest, provider=out.result.provider,
                         model=out.result.model, attempts=entry.get("attempts", 0) + out.attempts)
            self._update(generation_id, files=files_state)

        # ---- 5/6. validate, then bounded correction rounds ----------------------------------------------
        report = await self._validate(generation_id, job, root, gen.manifest)
        attempts = gen.correction_attempts
        while report.errors and attempts < s.max_correction_attempts:
            job.raise_if_cancelled()
            attempts += 1
            self._update(generation_id, status="correcting", stage="correction", correction_attempts=attempts)
            changed = await self._correct(
                generation_id, job, root, gen, planned, files_state, generated, report, brief, listing, attempts
            )
            if not changed:
                job.log("The correction round produced no changes; stopping corrections", level="warning")
                break
            report = await self._validate(generation_id, job, root, gen.manifest)

        final = "succeeded" if not report.errors else "validation_failed"
        error = None if final == "succeeded" else _unfixed_message(len(report.errors), attempts)
        if final == "succeeded":
            await self._check_features(generation_id, job, gen, analysis.functional_requirements, generated)
        self._update(generation_id, status=final, stage="done", error=error, completed_at=utcnow(), warnings=warnings)
        self._record_summary(generation_id, analysis, architecture, final, len(generated))
        job.progress(100, "Generation finished: " + ("validation passed" if final == "succeeded" else error))
        return {"generation_id": generation_id, "status": final, "validation_status": report.status,
                "files": len(generated), "errors": len(report.errors)}

    async def _check_features(self, generation_id: int, job: JobContext, gen: Generation, features: list[str],
                              files: dict[str, str]) -> None:
        """Which planned features the code really has, for "What it can do" (see feature_check). The build is
        finished either way: if the AI can't answer, the features are shown as not checked."""
        if not features:
            return
        job.raise_if_cancelled()
        job.progress(96, "Checking which features the code has")
        try:
            claims = await ask_which_features(self.ai, self._ai_context(gen, "generation.features"), features=features,
                                              files=files, context_chars=self.settings.generation_context_chars)
        except JobCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - the app is built: never fail it here
            job.log(f"Could not check the features against the code: {getattr(exc, 'message', None) or exc}",
                    level="warning")
            return
        if not claims:  # an answer about none of the features is no answer
            job.log("The feature check gave no answer for any feature", level="warning")
            return
        opts = dict(gen.options or {})
        opts["features"] = claims
        self._update(generation_id, options=opts)
        gen.options = opts
        job.log(f"Features found in the code: {sum(1 for c in claims if c['implemented'])} of {len(features)} (as "
                "claimed by the AI; each is checked against the files before it is shown as done)")

    def _project_path(self, project_id: int) -> str:
        with self.db.session() as session:
            return session.get(Project, project_id).path

    async def _validate(self, generation_id: int, job: JobContext, root: Path, manifest: dict) -> ValidationReport:
        self._update(generation_id, status="validating", stage="validation")
        job.progress(82, "Validating the project (syntax, imports, dependencies)")
        report = await asyncio.to_thread(
            validate_project, root,
            planned_files=[f["path"] for f in manifest["files"]],
            entry_point=manifest.get("entry_point"),
            command_timeout=self.settings.validation_command_timeout_seconds,
        )
        self._update(generation_id, validation=report.model_dump())
        job.log(f"Validation {report.status}: {len(report.errors)} error(s), "
                f"{len(report.issues) - len(report.errors)} warning(s)",
                level="info" if not report.errors else "warning")
        return report

    async def _correct(
        self, generation_id: int, job: JobContext, root: Path, gen: Generation, planned: list[PlannedFile],
        files_state: list[dict[str, Any]], generated: dict[str, str], report: ValidationReport,
        brief: str, listing: str, attempt: int,
    ) -> bool:
        by_file: dict[str, list[str]] = {}
        for issue in report.errors:
            if issue.file:
                where = f" (line {issue.line})" if issue.line else ""
                by_file.setdefault(issue.file, []).append(f"{issue.message}{where}")
        by_path = {p.path: p for p in planned}
        changed = False
        for index, (path, problems) in enumerate(sorted(by_file.items()), start=1):
            job.raise_if_cancelled()
            target = by_path.get(path)
            if target is None:
                try:
                    target = PlannedFile(path=path, file_type=detect_language(path),
                                         purpose="File required by the project: " + "; ".join(problems)[:300])
                except ValueError:
                    continue  # unsafe path reported by validation: never write it
                planned.append(target)
                by_path[path] = target
                files_state.append({"path": path, "status": "pending", "attempts": 0})
            job.progress(90, f"Correction round {attempt}: fixing {path} ({index}/{len(by_file)})")
            current = generated.get(path)
            out = await generate_file(
                self.ai, self._ai_context(gen, "generation.correction"), project_brief=brief, plan_listing=listing,
                target=target, generated=generated, max_output_tokens=self.settings.generation_max_output_tokens,
                context_chars=self.settings.generation_context_chars,
                current_content=current if current is not None else "(file does not exist yet)", problems=problems,
                shape=self._shape(generation_id, gen),
            )
            if out.content == current:
                continue
            _, size, digest = write_text_file(root, path, out.content, max_bytes=self.settings.generation_max_file_bytes)
            generated[path] = out.content
            changed = True
            entry = next(e for e in files_state if e["path"] == path)
            entry.update(status="corrected", bytes=size, sha256=digest, provider=out.result.provider,
                         model=out.result.model, attempts=entry.get("attempts", 0) + out.attempts)
        manifest = dict(gen.manifest)
        manifest["files"] = [p.model_dump() for p in planned]
        gen.manifest = manifest
        self._update(generation_id, files=files_state, manifest=manifest)
        return changed

    def _record_summary(self, generation_id: int, analysis: RequirementAnalysis, architecture: ArchitecturePlan,
                        status: str, file_count: int) -> None:
        with self.db.session() as session:
            generation = session.get(Generation, generation_id)
            conversation = session.scalar(
                select(Conversation)
                .where(Conversation.project_id == generation.project_id, Conversation.ai_response.is_(None))
                .order_by(Conversation.id.desc()).limit(1)
            )
            if conversation is not None:
                stack = architecture.stack
                conversation.ai_response = (
                    f"{analysis.app_name}: {analysis.summary}\nStack: {stack.language}"
                    f"{' / ' + stack.backend if stack.backend else ''}{' / ' + stack.frontend if stack.frontend else ''}\n"
                    f"Files generated: {file_count}. Result: {status}."
                )
