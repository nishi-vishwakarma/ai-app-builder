"""Application configuration.

All settings come from environment variables (or ``backend/.env``). Secrets are
held as ``SecretStr`` so they never appear in ``repr()``/logs by accident.

List/dict settings accept a simple comma-separated format so they are easy to
write in a ``.env`` file on Windows, e.g.::

    AI_PROVIDER_PRIORITY=gemini,groq,nvidia,together,ollama,localai,openrouter
    AI_PROVIDER_DAILY_REQUEST_BUDGET=gemini=200,groq=500,nvidia=200,together=100,openrouter=40,ollama=0
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[2]
PROJECT_ROOT = BACKEND_DIR.parent

KNOWN_PROVIDERS = ("gemini", "groq", "nvidia", "together", "ollama", "localai", "openrouter")

CsvList = Annotated[list[str], NoDecode]
CsvIntMap = Annotated[dict[str, int], NoDecode]


def _split_csv(value: object) -> object:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ---- application -------------------------------------------------------
    app_name: str = "AI App Builder"
    app_version: str = "0.1.0"
    environment: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"
    # Local demos: the UI signs in automatically as a built-in demo user (loopback clients only;
    # never in production). Off by default.
    demo_auto_login: bool = False
    demo_user_email: str = "demo@local.test"
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    cors_origins: CsvList = Field(
        default_factory=lambda: ["http://localhost:5173", "http://127.0.0.1:5173"]
    )
    # Serve the built web app (frontend/dist) from this same process, so one address serves
    # everything ("production mode"). Off by default: in development Vite serves the UI.
    serve_frontend: bool = False
    frontend_dist_dir: Path = PROJECT_ROOT / "frontend" / "dist"

    # ---- storage -----------------------------------------------------------
    data_dir: Path = BACKEND_DIR / "data"
    database_url: str = ""  # derived from data_dir when empty
    auto_migrate: bool = True
    workspaces_dir: Path = PROJECT_ROOT / "workspaces"
    # Whether data_dir and workspaces_dir survive a restart. Empty: worked out at start-up (a container's own
    # disk does not; an attached disk does). Set it only to override that check.
    storage_persistent: bool | None = None

    # ---- authentication ------------------------------------------------------
    jwt_secret_key: SecretStr | None = None
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 12 * 60
    min_password_length: int = 10
    auth_rate_limit_per_minute: int = 10

    # ---- AI provider orchestration ---------------------------------------------
    ai_provider_priority: CsvList = Field(default_factory=lambda: list(KNOWN_PROVIDERS))
    ai_allow_fallback: bool = True
    ai_request_timeout_seconds: float = 90.0
    # AI on this computer (Ollama, LocalAI) runs on the laptop's own processor: one answer can take minutes.
    ai_local_request_timeout_seconds: float = Field(default=1800.0, ge=10)
    ai_connect_timeout_seconds: float = 10.0
    ai_health_timeout_seconds: float = 8.0
    ai_max_retries: int = Field(default=2, ge=0, le=5)  # retries per provider, after the first try
    ai_backoff_base_seconds: float = 1.0
    ai_backoff_max_seconds: float = 20.0
    # When no model is pinned: how many free models of one provider to try
    # (e.g. if the default model is overloaded) before moving to the next provider.
    ai_max_models_per_provider: int = Field(default=3, ge=1, le=5)
    ai_max_retry_after_wait_seconds: float = 30.0
    ai_rate_limit_cooldown_seconds: float = 60.0
    # When this many different models of one service fail within two minutes, the whole service is skipped.
    ai_provider_failures_before_pause: int = Field(default=3, ge=2)
    ai_provider_pause_seconds: float = 600.0
    # A service whose requests failed this many times in a row (any reason but "request too large") is skipped
    # for ai_provider_pause_seconds; one that refuses our key is skipped for ai_quota_cooldown_seconds.
    ai_provider_failures_in_a_row_before_pause: int = Field(default=4, ge=2)
    ai_remember_cooldowns: bool = True  # long pauses survive a restart (saved in the data folder)
    ai_quota_cooldown_seconds: float = 3600.0
    # A model that answered "overloaded" (503) or timed out is skipped for this long.
    ai_overload_cooldown_seconds: float = 60.0
    ai_timeout_cooldown_seconds: float = 600.0  # a model that did not answer in time (it would cost every request)
    # One AI request (with all its fallbacks) starts no new try after this many seconds. 0: no limit.
    ai_request_deadline_seconds: float = Field(default=240.0, ge=0)
    # A whole change request (every AI call it makes), counted from when it leaves the queue. 0: no limit.
    ai_job_deadline_seconds: float = Field(default=240.0, ge=0)
    ai_local_job_deadline_seconds: float = Field(default=3600.0, ge=0)  # the same, when only local AI is used
    ai_model_cache_ttl_seconds: int = 600
    # Model families tried first on any service that offers them free (glob patterns, case-insensitive).
    ai_preferred_model_patterns: CsvList = Field(default_factory=lambda: ["*llama-4*", "*llama4*"])
    ai_status_cache_ttl_seconds: int = 30
    ai_json_repair_attempts: int = Field(default=1, ge=0, le=3)
    # 0 = unlimited. These are *application* budgets protecting free quotas,
    # not the provider's real quota (which can change at any time).
    ai_provider_daily_request_budget: CsvIntMap = Field(
        default_factory=lambda: {"gemini": 200, "groq": 500, "nvidia": 200, "together": 100, "openrouter": 40, "ollama": 0,
                                 "localai": 0}
    )

    gemini_enabled: bool = True
    gemini_api_key: SecretStr | None = None
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    gemini_default_model: str = ""
    # Only models matching these glob patterns are offered (free-tier families).
    gemini_allowed_model_patterns: CsvList = Field(default_factory=lambda: ["gemini-*flash*"])

    groq_enabled: bool = True
    groq_api_key: SecretStr | None = None
    groq_base_url: str = "https://api.groq.com/openai/v1"
    groq_default_model: str = ""

    ollama_enabled: bool = True
    ollama_base_url: str = "http://localhost:11434"
    ollama_default_model: str = ""

    # NVIDIA API catalog (optional; https://build.nvidia.com): free for development, with request-rate limits. Only
    # chat models matching these patterns are offered (Llama 4 among them); a 402 never falls through to paid use.
    nvidia_enabled: bool = True
    nvidia_api_key: SecretStr | None = None
    nvidia_base_url: str = "https://integrate.api.nvidia.com/v1"
    nvidia_default_model: str = ""
    nvidia_allowed_model_patterns: CsvList = Field(default_factory=lambda: [
        "meta/llama-4-*", "meta/llama-3.3-*-instruct", "openai/gpt-oss-*", "qwen/qwen*", "deepseek-ai/deepseek-*",
        "nvidia/nemotron-3-ultra-*", "nvidia/nemotron-3.5-lightning-*", "moonshotai/kimi-*", "z-ai/glm-*",
        "minimaxai/minimax-*", "google/gemma-*-it"])

    # Together AI (optional): only zero-priced models are listed and used; a 402 never falls through to paid use.
    together_enabled: bool = True
    together_api_key: SecretStr | None = None
    together_base_url: str = "https://api.together.xyz/v1"
    together_default_model: str = ""
    # Paid Together models allowed by exact name (set it empty for free models only). Each must have a pay-per-request
    # price; it is tried only after every free model of every service, and the daily request budget still applies.
    # Email (sign-up confirmation and password reset) through Brevo's free plan. Off when no key is set.
    brevo_api_key: SecretStr | None = None
    brevo_api_url: str = "https://api.brevo.com/v3/smtp/email"
    email_from_address: str = ""  # a sender address confirmed in Brevo
    email_from_name: str = "AI App Builder"
    public_base_url: str = ""  # for links in emails; default: the address the request came in on
    require_email_verification: bool | None = None  # default: on when email can be sent
    email_token_ttl_minutes: int = Field(default=24 * 60, ge=5)
    password_reset_ttl_minutes: int = Field(default=60, ge=5)
    # "AI on your computer" through the user's own browser tab, for when this app runs on a server that can't reach
    # the user's computer. Default: on in production (a server), off on a copy running on your own computer.
    browser_ai_enabled: bool | None = None
    browser_ai_timeout_seconds: float = Field(default=1800.0, gt=0)  # local models can be slow: 30 minutes per answer
    # How long a request waits for the person's tab to come back (a dropped connection, a reload) before failing.
    browser_ai_reconnect_seconds: float = Field(default=120.0, ge=0)
    # Writing and changing code goes to those paid models first (better code); every other step stays free-first.
    ai_paid_first_for_code: bool = True
    together_paid_models: CsvList = Field(default_factory=lambda: ["deepseek-ai/DeepSeek-V4.1-Flash-1214"])

    # Another AI on this computer with an OpenAI-compatible server (LM Studio, llama.cpp, Jan, vLLM, LocalAI...).
    localai_enabled: bool = True
    localai_base_url: str = "http://localhost:1234/v1"
    localai_api_key: SecretStr | None = None  # most local servers need none
    localai_default_model: str = ""
    # May users change the addresses of the AI on their computer from Settings? Default: yes, except in production
    # (a hosted server must not be pointed at arbitrary addresses, and it can't reach the user's computer anyway).
    allow_local_ai_settings: bool | None = None

    openrouter_enabled: bool = True
    openrouter_api_key: SecretStr | None = None
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_default_model: str = ""

    # ---- usage limits (enforced from later phases; configurable now) ----------
    max_projects_per_user: int = Field(default=5, ge=0)  # 0 = no limit
    max_generations_per_day: int = Field(default=2, ge=0)  # 0 = no daily limit
    max_modifications_per_day: int = Field(default=15, ge=0)  # 0 = no daily limit
    max_concurrent_generation_jobs: int = 2
    max_correction_attempts: int = Field(default=3, ge=0, le=10)

    # ---- application generation (Phase 2) ----------------------------------------
    generation_min_prompt_chars: int = 15
    generation_max_prompt_chars: int = 4000
    generation_max_files: int = Field(default=25, ge=1, le=100)
    generation_max_file_bytes: int = 200_000
    # Output budget per AI call that writes one file. Includes "thinking" tokens on
    # reasoning models, so it is deliberately generous.
    generation_max_output_tokens: int = Field(default=12_000, ge=1024, le=65_536)
    # How much already-generated code is shown to the model when it writes a file.
    generation_context_chars: int = 30_000
    # How many times a failed/cancelled generation may be resumed.
    generation_max_resumes: int = Field(default=3, ge=0, le=10)
    # Seconds allowed for one static syntax check (e.g. ``node --check``).
    validation_command_timeout_seconds: float = 20.0

    # ---- GitHub integration and code analysis (Phase 3) ----------------------------
    github_api_base_url: str = "https://api.github.com"
    github_api_timeout_seconds: float = 15.0
    # Commits of history to fetch (0 = full history). Shallow clones are much faster.
    github_clone_depth: int = Field(default=50, ge=0)
    github_clone_timeout_seconds: float = 600.0
    github_ls_remote_timeout_seconds: float = 45.0
    github_max_repo_mb: int = Field(default=300, ge=1)
    github_max_files: int = Field(default=20_000, ge=100)
    # Files above this size are listed but not parsed.
    analysis_max_file_bytes: int = 512_000
    # Ask the AI for a narrative summary after analysis (respects private-code consent).
    github_ai_summary: bool = True
    # Fernet key for saved GitHub tokens. Generated into data/.credential_key in development.
    credential_encryption_key: SecretStr | None = None
    # "Connect GitHub": a GitHub OAuth App (github.com → Settings → Developer settings → OAuth Apps) whose
    # callback URL is <this app's address>/api/github/oauth/callback. Without both values the button is hidden.
    github_oauth_client_id: str = ""
    github_oauth_client_secret: SecretStr | None = None
    github_oauth_base_url: str = "https://github.com"
    # "repo": read and write the person's repositories, private ones included (needed to push changes)
    github_oauth_scope: str = "repo"
    job_event_poll_seconds: float = 0.5

    # ---- code modification (Phase 4) ------------------------------------------------
    # Most files one modification may create/modify/delete.
    modification_max_files: int = Field(default=12, ge=1, le=50)
    # Characters of source code shown to the AI while planning (full contents of the best files).
    modification_context_chars: int = Field(default=24_000, ge=2_000)
    modification_edit_output_tokens: int = Field(default=4000, ge=500)
    # Files ranked by the retriever; the best are shown in full, the rest in the repository map.
    modification_candidate_files: int = Field(default=40, ge=5)
    modification_map_files: int = Field(default=400, ge=20)
    # Extra AI attempts when an edit block does not match the file.
    modification_edit_retries: int = Field(default=2, ge=0, le=5)
    # A modify that removes more than this share of a file (>= 20 lines) counts as a replacement
    # and needs explicit approval, like a deletion.
    modification_replace_ratio: float = Field(default=0.6, gt=0, le=1)
    git_commit_timeout_seconds: float = 60.0
    git_author_name: str = "AI App Builder"
    git_author_email: str = "ai-app-builder@localhost"

    # ---- execution and testing (Phase 5) ----------------------------------------------
    # auto: Docker when its daemon answers, otherwise the restricted host runner (each request must
    # then opt in with allow_host_execution=true). docker: Docker only. host: host runner only.
    execution_backend: Literal["auto", "docker", "host"] = "auto"
    # Set false to forbid running project code on the host at all (Docker only).
    execution_allow_host: bool = True
    execution_docker_python_image: str = "python:3.12-slim"
    execution_docker_node_image: str = "node:22-slim"
    execution_memory_mb: int = Field(default=1024, ge=128)
    execution_cpus: float = Field(default=1.5, gt=0)
    # Host runner: stop a project's command when the whole server has less memory left than this (MB), so a
    # big build fails on its own instead of crashing the app. 0 turns the check off.
    execution_server_reserve_mb: int = Field(default=160, ge=0)
    execution_pids_limit: int = Field(default=256, ge=16)  # Docker; the host runner limits active processes
    execution_host_max_processes: int = Field(default=256, ge=4)  # Linux counts every thread of the user
    execution_run_timeout_seconds: int = Field(default=120, ge=1)
    execution_max_run_timeout_seconds: int = Field(default=3600, ge=1)
    execution_test_timeout_seconds: int = Field(default=600, ge=1)
    execution_install_timeout_seconds: int = Field(default=1800, ge=1)  # slow free servers need longer
    execution_max_concurrent: int = Field(default=2, ge=1)  # setup, tests and checks at once
    execution_max_running_apps: int = Field(default=2, ge=1)  # started web apps at once (they hold memory)
    # stdout/stderr kept in the database per execution (the tail); the full log file is capped separately.
    execution_output_max_chars: int = Field(default=100_000, ge=1_000)
    execution_log_max_bytes: int = Field(default=5_000_000, ge=10_000)
    # Python used on the host to create per-project virtual environments (empty: the backend's base Python).
    execution_python: str = ""
    docker_check_timeout_seconds: float = 8.0
    docker_status_cache_seconds: float = 30.0

    # ---- validators ------------------------------------------------------------
    @field_validator("cors_origins", "gemini_allowed_model_patterns", "ai_preferred_model_patterns",
                     "nvidia_allowed_model_patterns", "together_paid_models", mode="before")
    @classmethod
    def _csv(cls, value: object) -> object:
        return _split_csv(value)

    @field_validator("ai_provider_priority", mode="before")
    @classmethod
    def _priority(cls, value: object) -> object:
        items = _split_csv(value)
        if isinstance(items, list):
            items = [str(i).lower() for i in items]
            unknown = [i for i in items if i not in KNOWN_PROVIDERS]
            if unknown:
                raise ValueError(f"unknown provider(s) in AI_PROVIDER_PRIORITY: {unknown}")
            if len(set(items)) != len(items):
                raise ValueError("AI_PROVIDER_PRIORITY contains duplicates")
        return items

    @field_validator("allow_local_ai_settings", "browser_ai_enabled", "require_email_verification", mode="before")
    @classmethod
    def _empty_is_auto(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("ai_provider_daily_request_budget", mode="before")
    @classmethod
    def _budget(cls, value: object) -> object:
        if isinstance(value, str):
            result: dict[str, int] = {}
            for pair in _split_csv(value):  # type: ignore[union-attr]
                name, _, number = pair.partition("=")
                result[name.strip().lower()] = int(number.strip())
            return result
        return value

    @field_validator(
        "gemini_api_key", "groq_api_key", "openrouter_api_key", "together_api_key", "nvidia_api_key", "localai_api_key",
        "jwt_secret_key", "brevo_api_key",
        "credential_encryption_key", mode="before",
    )
    @classmethod
    def _empty_secret_is_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    # ---- derived helpers ---------------------------------------------------------
    @property
    def local_ai_settings_editable(self) -> bool:
        if self.allow_local_ai_settings is not None:
            return self.allow_local_ai_settings
        return self.environment != "production"

    @property
    def email_enabled(self) -> bool:
        return self.brevo_api_key is not None and bool(self.email_from_address.strip())

    @property
    def email_verification_required(self) -> bool:
        if self.require_email_verification is not None:
            return self.require_email_verification and self.email_enabled
        return self.email_enabled

    @property
    def browser_ai_active(self) -> bool:
        if self.browser_ai_enabled is not None:
            return self.browser_ai_enabled
        return self.environment == "production"

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{(self.data_dir / 'app.db').resolve().as_posix()}"

    @property
    def generated_projects_dir(self) -> Path:
        return self.workspaces_dir / "generated_projects"

    @property
    def github_projects_dir(self) -> Path:
        return self.workspaces_dir / "github_projects"

    @property
    def execution_dir(self) -> Path:
        return self.workspaces_dir / "execution"

    @property
    def github_oauth_enabled(self) -> bool:
        return bool(self.github_oauth_client_id and self.github_oauth_client_secret
                    and self.github_oauth_client_secret.get_secret_value())

    def secret_values(self) -> list[str]:
        """Every configured secret, used by the log redaction filter."""
        secrets = [
            self.gemini_api_key, self.groq_api_key, self.openrouter_api_key, self.together_api_key, self.nvidia_api_key,
            self.localai_api_key, self.jwt_secret_key, self.brevo_api_key,
            self.credential_encryption_key, self.github_oauth_client_secret,
        ]
        return [s.get_secret_value() for s in secrets if s is not None and s.get_secret_value()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
