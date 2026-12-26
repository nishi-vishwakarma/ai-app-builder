from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


class UserCredentials(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=256)

    @field_validator("email")
    @classmethod
    def _normalise(cls, value: str) -> str:
        return value.strip().lower()


class UserRegister(UserCredentials):
    pass


class PasswordChange(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=1, max_length=256)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    status: str
    is_admin: bool
    email_verified: bool = True
    created_at: datetime


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserOut


class ProviderProblem(BaseModel):
    reason: str  # in plain words
    count: int
    last_at: datetime


class ProviderUsage(BaseModel):
    provider: str
    requests: int
    successful: int
    failed: int
    input_tokens: int
    output_tokens: int
    requests_today: int
    problems: list[ProviderProblem] = []


class LimitStatus(BaseModel):
    limit: int | None  # None: no limit
    used: int
    remaining: int | None


class UsageOut(BaseModel):
    period_days: int
    since: datetime
    total_requests: int
    requests_today: int
    input_tokens: int
    output_tokens: int
    by_provider: list[ProviderUsage]
    limits: dict[str, LimitStatus]
    note: str = "Limits are application settings, not guaranteed provider quotas."


class EmailIn(BaseModel):
    email: EmailStr

    @field_validator("email")
    @classmethod
    def _normalise(cls, value: str) -> str:
        return value.strip().lower()


class TokenIn(BaseModel):
    token: str = Field(min_length=10, max_length=2000)


class PasswordResetIn(TokenIn):
    new_password: str = Field(min_length=1, max_length=256)


class AuthOptionsOut(BaseModel):
    email_verification: bool
    password_reset: bool
    storage_persistent: bool = True  # False: accounts and projects are lost when the server restarts
