from __future__ import annotations

import logging
import secrets

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.api.deps import CurrentUser, SessionDep, SettingsDep, rate_limit
from app.core.exceptions import AuthenticationError, BadRequestError, ConflictError, NotFoundError, PermissionDeniedError
from app.core.storage import storage_status
from app.core.security import (
    create_access_token,
    create_link_token,
    decode_link_token,
    hash_password,
    password_stamp,
    verify_password,
)
from app.models._common import utcnow
from app.models.modification import Modification
from app.models.project import Project
from app.services.project_count import counted_projects
from app.models.user import User
from app.schemas.users import (
    AuthOptionsOut,
    EmailIn,
    LimitStatus,
    PasswordResetIn,
    TokenIn,
    PasswordChange,
    TokenOut,
    UsageOut,
    UserCredentials,
    UserOut,
    UserRegister,
)
from app.services.email_sender import EmailError
from app.services.llm.usage_tracker import UsageTracker, start_of_utc_day

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/users", tags=["users"])

# A real hash so failed logins for unknown emails take the same time as wrong passwords.
_DUMMY_HASH = hash_password("timing-equaliser-not-a-real-password")


def _check_password_strength(password: str, min_length: int) -> None:
    if len(password) < min_length:
        raise BadRequestError(f"Password must be at least {min_length} characters")
    if password.isdigit() or password.isalpha():
        raise BadRequestError("Password must mix letters with digits or symbols")


@router.post(
    "/register",
    response_model=UserOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit("auth", "auth_rate_limit_per_minute"))],
)
async def register(body: UserRegister, request: Request, session: SessionDep, settings: SettingsDep) -> User:
    _check_password_strength(body.password, settings.min_password_length)
    if session.scalar(select(User.id).where(User.email == body.email)) is not None:
        raise ConflictError("An account with this email already exists")
    user = User(email=body.email, password_hash=hash_password(body.password),
                email_verified_at=None if settings.email_verification_required else utcnow())
    session.add(user)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise ConflictError("An account with this email already exists") from exc
    if not user.email_verified:
        await _send_verification(request, user)  # if it fails, "send it again" on the sign-in page retries
    return user


def _link(request: Request, path: str, token: str) -> str:
    base = request.app.state.settings.public_base_url.strip().rstrip("/") or str(request.base_url).rstrip("/")
    return f"{base}{path}?token={token}"


async def _send_verification(request: Request, user: User) -> bool:
    settings = request.app.state.settings
    token = create_link_token(user.id, "verify_email", request.app.state.jwt_secret, settings,
                              settings.email_token_ttl_minutes, em=user.email)
    try:
        await request.app.state.email.send_link(
            user.email, subject="Confirm your email for AI App Builder",
            intro="Welcome to AI App Builder! Please confirm that this is your email address.",
            button="Confirm my email", link=_link(request, "/verify-email", token),
            outro=f"The link works for {settings.email_token_ttl_minutes // 60} hours. "
                  "If you didn't create an account, you can ignore this email.")
    except EmailError as exc:
        logger.warning("Could not send the confirmation email to user %s: %s", user.id, exc)
        return False
    return True


@router.get("/auth-options", response_model=AuthOptionsOut)
def auth_options(settings: SettingsDep) -> AuthOptionsOut:
    """What the sign-in page offers: email confirmation and password reset (only when email is set up)."""
    return AuthOptionsOut(email_verification=settings.email_verification_required, password_reset=settings.email_enabled,
                          storage_persistent=storage_status(settings).persistent)


@router.post("/verify-email", response_model=TokenOut,
             dependencies=[Depends(rate_limit("auth", "auth_rate_limit_per_minute"))])
def verify_email(body: TokenIn, request: Request, session: SessionDep, settings: SettingsDep) -> TokenOut:
    """Confirm the email address from the emailed link, and sign in."""
    claims = decode_link_token(body.token, "verify_email", request.app.state.jwt_secret, settings)
    user = session.get(User, int(claims["sub"]))
    if user is None or user.email != claims.get("em"):
        raise AuthenticationError("This link is not valid. Ask for a new one.")
    if not user.is_active:
        raise PermissionDeniedError("Account is disabled")
    if user.email_verified_at is None:
        user.email_verified_at = utcnow()
        session.commit()
    token, expires_in = create_access_token(user.id, request.app.state.jwt_secret, settings)
    return TokenOut(access_token=token, expires_in=expires_in, user=UserOut.model_validate(user))


@router.post("/resend-verification", status_code=status.HTTP_202_ACCEPTED,
             dependencies=[Depends(rate_limit("auth", "auth_rate_limit_per_minute"))])
async def resend_verification(body: EmailIn, request: Request, session: SessionDep, settings: SettingsDep) -> dict:
    """Send the confirmation email again. The answer is the same whether or not the account exists."""
    if not settings.email_verification_required:
        raise BadRequestError("Email confirmation is not used on this copy of the app")
    user = session.scalar(select(User).where(User.email == body.email))
    if user is not None and user.is_active and not user.email_verified:
        await _send_verification(request, user)
    return {"message": "If that account is waiting for confirmation, we've sent the email again."}


@router.post("/forgot-password", status_code=status.HTTP_202_ACCEPTED,
             dependencies=[Depends(rate_limit("auth", "auth_rate_limit_per_minute"))])
async def forgot_password(body: EmailIn, request: Request, session: SessionDep, settings: SettingsDep) -> dict:
    """Email a link to choose a new password. The answer is the same whether or not the account exists."""
    if not settings.email_enabled:
        raise BadRequestError("Password reset by email is not set up on this copy of the app")
    user = session.scalar(select(User).where(User.email == body.email))
    if user is not None and user.is_active:
        token = create_link_token(user.id, "reset_password", request.app.state.jwt_secret, settings,
                                  settings.password_reset_ttl_minutes, pw=password_stamp(user.password_hash))
        try:
            await request.app.state.email.send_link(
                user.email, subject="Reset your AI App Builder password",
                intro="Someone (hopefully you) asked to reset the password for this account.",
                button="Choose a new password", link=_link(request, "/reset-password", token),
                outro=f"The link works for {settings.password_reset_ttl_minutes} minutes and only once. "
                      "If you didn't ask for this, you can ignore this email; your password stays the same.")
        except EmailError as exc:
            logger.warning("Could not send the password reset email to user %s: %s", user.id, exc)
    return {"message": "If an account uses that email, we've sent a link to reset the password."}


@router.post("/reset-password", status_code=status.HTTP_204_NO_CONTENT,
             dependencies=[Depends(rate_limit("auth", "auth_rate_limit_per_minute"))])
def reset_password(body: PasswordResetIn, request: Request, session: SessionDep, settings: SettingsDep) -> None:
    claims = decode_link_token(body.token, "reset_password", request.app.state.jwt_secret, settings)
    user = session.get(User, int(claims["sub"]))
    if user is None or not user.is_active or claims.get("pw") != password_stamp(user.password_hash):
        raise AuthenticationError("This link has already been used or is no longer valid. Ask for a new one.")
    _check_password_strength(body.new_password, settings.min_password_length)
    user.password_hash = hash_password(body.new_password)
    if user.email_verified_at is None:
        user.email_verified_at = utcnow()  # the link proved they own the address
    session.commit()


@router.post("/login", response_model=TokenOut, dependencies=[Depends(rate_limit("auth", "auth_rate_limit_per_minute"))])
def login(body: UserCredentials, request: Request, session: SessionDep, settings: SettingsDep) -> TokenOut:
    user = session.scalar(select(User).where(User.email == body.email))
    valid = verify_password(body.password, user.password_hash if user else _DUMMY_HASH)
    if user is None or not valid:
        raise AuthenticationError("Invalid email or password")
    if not user.is_active:
        raise PermissionDeniedError("Account is disabled")
    if settings.email_verification_required and not user.email_verified:
        raise PermissionDeniedError("Please confirm your email first: open the link we emailed you.",
                                    details={"reason": "email_not_verified"})
    token, expires_in = create_access_token(user.id, request.app.state.jwt_secret, settings)
    return TokenOut(access_token=token, expires_in=expires_in, user=UserOut.model_validate(user))


@router.post("/demo-session", response_model=TokenOut,
             dependencies=[Depends(rate_limit("auth", "auth_rate_limit_per_minute"))])
def demo_session(request: Request, session: SessionDep, settings: SettingsDep) -> TokenOut:
    """Local demo mode: a session for the built-in demo user, without a sign-in screen.

    Only when DEMO_AUTO_LOGIN=true, never in production, and only for clients on this computer.
    The demo user has a random password nobody knows, so it can't be signed into any other way."""
    if not settings.demo_auto_login or settings.environment == "production":
        raise NotFoundError("Demo mode is not enabled")
    client = request.client.host if request.client else ""
    if client not in ("127.0.0.1", "::1", "localhost", "testclient"):
        raise PermissionDeniedError("Demo mode is only available on this computer")
    user = session.scalar(select(User).where(User.email == settings.demo_user_email))
    if user is None:
        user = User(email=settings.demo_user_email, password_hash=hash_password(secrets.token_urlsafe(32)))
        session.add(user)
        session.commit()
    if not user.is_active:
        raise PermissionDeniedError("Account is disabled")
    token, expires_in = create_access_token(user.id, request.app.state.jwt_secret, settings)
    return TokenOut(access_token=token, expires_in=expires_in, user=UserOut.model_validate(user))


@router.get("/me", response_model=UserOut)
def me(user: CurrentUser) -> User:
    return user


@router.post("/me/password", status_code=status.HTTP_204_NO_CONTENT,
             dependencies=[Depends(rate_limit("auth", "auth_rate_limit_per_minute"))])
def change_password(body: PasswordChange, user: CurrentUser, session: SessionDep, settings: SettingsDep) -> None:
    if not verify_password(body.current_password, user.password_hash):
        raise AuthenticationError("The current password is not correct")
    _check_password_strength(body.new_password, settings.min_password_length)
    if body.new_password == body.current_password:
        raise BadRequestError("The new password must be different from the current one")
    user.password_hash = hash_password(body.new_password)


@router.get("/usage", response_model=UsageOut)
def usage(user: CurrentUser, session: SessionDep, settings: SettingsDep, request: Request) -> UsageOut:
    tracker: UsageTracker = request.app.state.usage
    summary = tracker.user_summary(user.id)
    today = start_of_utc_day()
    projects = counted_projects(session, user.id)
    generations_today = request.app.state.generation.generations_today(session, user.id)
    modifications_today = session.scalar(
        select(func.count(Modification.id)).where(Modification.user_id == user.id, Modification.created_at >= today)
    ) or 0

    def limit(max_value: int, used: int) -> LimitStatus:
        if max_value <= 0:  # 0 in the settings: no limit
            return LimitStatus(limit=None, used=used, remaining=None)
        return LimitStatus(limit=max_value, used=used, remaining=max(0, max_value - used))

    return UsageOut(
        **summary,
        limits={
            "projects": limit(settings.max_projects_per_user, projects),
            "generations_today": limit(settings.max_generations_per_day, generations_today),
            "modifications_today": limit(settings.max_modifications_per_day, modifications_today),
        },
    )
