from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class GenerateIn(BaseModel):
    prompt: str = Field(description="Natural-language description of the application to build")
    name: str | None = Field(default=None, min_length=1, max_length=120, description="Project name (derived if omitted)")
    provider: str | None = Field(default=None, max_length=32, description="Preferred AI provider for this run")
    model: str | None = Field(default=None, max_length=255, description="Preferred model on that provider")
    local_only: bool = Field(default=False, description="Use only local AI (Ollama) for this project")
    clarification_mode: Literal["ask", "assume"] = Field(
        default="ask",
        description="'ask': stop and ask when essential details are missing. 'assume': continue with stated defaults.",
    )

    @field_validator("name")
    @classmethod
    def _name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = " ".join(value.split())
        if not value:
            raise ValueError("name must not be blank")
        return value


class ClarificationAnswer(BaseModel):
    index: int = Field(ge=0, description="Index of the question in the generation's questions list")
    answer: str = Field(min_length=1, max_length=1000)


class ClarifyIn(BaseModel):
    answers: list[ClarificationAnswer] = Field(min_length=1, max_length=10)


class ProjectOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    description: str | None
    project_type: str
    status: str
    path: str = Field(description="Absolute location of the project on this machine")
    repository_url: str | None
    branch: str | None
    local_only: bool
    created_at: datetime
    updated_at: datetime


class GenerationSummary(BaseModel):
    id: int
    status: str
    stage: str | None
    job_id: str | None
    validation_status: str | None
    files_generated: int
    files_planned: int
    error: str | None
    created_at: datetime
    completed_at: datetime | None


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)


class ProjectDetailOut(ProjectOut):
    latest_generation: GenerationSummary | None = None
    active_job_id: str | None = None


class GenerationStartOut(BaseModel):
    project: ProjectOut
    generation_id: int
    job_id: str
    status: str
    events_url: str


class GeneratedFileOut(BaseModel):
    path: str
    status: str
    bytes: int | None = None
    sha256: str | None = None
    provider: str | None = None
    model: str | None = None
    attempts: int = 0


class ClarificationQuestionOut(BaseModel):
    index: int
    question: str
    reason: str
    assumed_default: str
    essential: bool
    answer: str | None = None


class FeatureOut(BaseModel):
    text: str
    confirmed: bool
    file: str | None = None
    name: str | None = None


class GenerationOut(BaseModel):
    """The full record of a generation run (spec, plan, files, validation)."""

    id: int
    project_id: int
    job_id: str | None
    prompt: str
    status: str
    stage: str | None
    options: dict[str, Any]
    requirements: dict[str, Any] | None
    questions: list[ClarificationQuestionOut]
    architecture: dict[str, Any] | None
    manifest: dict[str, Any] | None
    files: list[GeneratedFileOut]
    validation: dict[str, Any] | None
    features: list[FeatureOut] | None = Field(default=None, description=(
        "Each planned feature, confirmed only while the code the AI pointed at exists; null if never checked"))
    warnings: list[str]
    correction_attempts: int
    run_count: int
    ai_requests: int
    error: str | None
    # Convenience views of the architecture plan.
    technology_stack: dict[str, Any] | None
    dependencies: dict[str, Any] | None
    execution_instructions: list[str]
    test_instructions: list[str]
    created_at: datetime
    completed_at: datetime | None


class FileEntryOut(BaseModel):
    path: str
    size: int
    language: str


class FileContentOut(FileEntryOut):
    content: str


class ConversationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    prompt: str
    ai_response: str | None
    provider: str | None
    model: str | None
    created_at: datetime
