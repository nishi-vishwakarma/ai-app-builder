"""Prompt-to-application generation endpoints.

Generation runs as a background job; these endpoints return immediately with a
job id. Progress: ``GET /api/jobs/{job_id}`` or the live stream
``GET /api/jobs/{job_id}/events``.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request, status

from app.api.deps import CurrentUser, GenerationDep, SessionDep, get_owned_project
from app.core.exceptions import NotFoundError
from app.models.generation import Generation
from app.models.project import Project
from app.services.generation.feature_check import feature_view
from app.schemas.project import (
    ClarificationQuestionOut,
    ClarifyIn,
    GeneratedFileOut,
    GenerateIn,
    GenerationOut,
    GenerationStartOut,
    ProjectOut,
)

router = APIRouter(prefix="/api/projects", tags=["generation"])


def _start_out(project: Project, generation: Generation, job_id: str) -> GenerationStartOut:
    return GenerationStartOut(
        project=ProjectOut.model_validate(project),
        generation_id=generation.id,
        job_id=job_id,
        status=generation.status,
        events_url=f"/api/jobs/{job_id}/events",
    )


@router.post("/generate", response_model=GenerationStartOut, status_code=status.HTTP_202_ACCEPTED)
async def generate(body: GenerateIn, user: CurrentUser, request: Request, service: GenerationDep) -> GenerationStartOut:
    """Start generating a new application from a natural-language description."""
    with request.app.state.db.session() as session:
        user = session.merge(user)
        project, generation, job_id = service.start(session, user, body)
        out = _start_out(project, generation, job_id)
    service.submit(out.generation_id, job_id)  # after commit, so the job sees its rows
    return out


@router.post("/{project_id}/generate/clarify", response_model=GenerationStartOut, status_code=status.HTTP_202_ACCEPTED)
async def clarify(
    project_id: int, body: ClarifyIn, user: CurrentUser, request: Request, service: GenerationDep
) -> GenerationStartOut:
    """Answer the clarification questions of a paused generation and continue it."""
    with request.app.state.db.session() as session:
        user = session.merge(user)
        project = get_owned_project(session, user, project_id)
        generation, job_id = service.clarify(session, user, project, body.answers)
        out = _start_out(project, generation, job_id)
    service.submit(out.generation_id, job_id)
    return out


@router.post("/{project_id}/generate/retry", response_model=GenerationStartOut, status_code=status.HTTP_202_ACCEPTED)
async def retry(project_id: int, user: CurrentUser, request: Request, service: GenerationDep) -> GenerationStartOut:
    """Resume a failed or cancelled generation from its last completed stage."""
    with request.app.state.db.session() as session:
        user = session.merge(user)
        project = get_owned_project(session, user, project_id)
        generation, job_id = service.retry(session, user, project)
        out = _start_out(project, generation, job_id)
    service.submit(out.generation_id, job_id)
    return out


def generation_out(generation: Generation, root: Path | None = None) -> GenerationOut:
    requirements = generation.requirements or {}
    features = [r if isinstance(r, str) else str(r) for r in requirements.get("functional_requirements") or []]
    answers = {c["index"]: c["answer"] for c in generation.clarifications or [] if c.get("source") == "user"}
    questions = [
        ClarificationQuestionOut(
            index=i,
            question=a.get("question", ""),
            reason=a.get("reason", ""),
            assumed_default=a.get("assumed_default", ""),
            essential=bool(a.get("essential")),
            answer=answers.get(i),
        )
        for i, a in enumerate(requirements.get("ambiguities", []))
    ]
    architecture = generation.architecture or {}
    return GenerationOut(
        id=generation.id,
        project_id=generation.project_id,
        job_id=generation.job_id,
        prompt=generation.prompt,
        status=generation.status,
        stage=generation.stage,
        options=generation.options or {},
        requirements=generation.requirements,
        questions=questions,
        architecture=generation.architecture,
        manifest=generation.manifest,
        files=[GeneratedFileOut.model_validate(f) for f in generation.files or []],
        validation=generation.validation,
        # Checked against the files now: a feature is "done" only while the code the AI pointed at is there.
        features=feature_view(features, (generation.options or {}).get("features"), root),
        warnings=generation.warnings or [],
        correction_attempts=generation.correction_attempts,
        run_count=generation.run_count,
        ai_requests=generation.ai_requests,
        error=generation.error,
        technology_stack=architecture.get("stack"),
        dependencies=architecture.get("dependencies"),
        execution_instructions=architecture.get("run_instructions", []),
        test_instructions=architecture.get("test_instructions", []),
        created_at=generation.created_at,
        completed_at=generation.completed_at,
    )


@router.get("/{project_id}/generation", response_model=GenerationOut)
def get_generation(project_id: int, user: CurrentUser, session: SessionDep, service: GenerationDep) -> GenerationOut:
    """The full record of the latest generation: requirements, architecture, file plan, files and validation."""
    project = get_owned_project(session, user, project_id)
    generation = service.latest(session, project.id)
    if generation is None:
        raise NotFoundError("This project has no generation")
    return generation_out(generation, Path(project.path) if project.path else None)
