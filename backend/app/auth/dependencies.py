import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.auth.permissions import Permission, require_permission
from app.auth.public_access import enforce_public_route_access
from app.auth.tokens import MFA_SETUP_TYPE, decode_access_token, decode_mfa_setup_token, token_type
from app.common.errors import Unauthenticated
from app.common.time import utcnow
from app.config import get_settings
from app.database import get_db
from app.models import RefreshToken, User
from app.models.enums import Role
from app.observability.metrics import AUTH_FAILURES

_bearer = HTTPBearer(auto_error=False, description="Access token from POST /api/v1/auth/login")


@dataclass(frozen=True)
class Principal:
    user: User
    session_id: uuid.UUID


def get_principal(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    db: Annotated[Session, Depends(get_db)],
) -> Principal:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise Unauthenticated("Authentication required")
    claims = decode_access_token(credentials.credentials)
    try:
        user_id = uuid.UUID(claims["sub"])
        session_id = uuid.UUID(claims["sid"])
    except (ValueError, KeyError) as exc:
        AUTH_FAILURES.labels("invalid_token").inc()
        raise Unauthenticated("Invalid access token", code="invalid_token") from exc

    user = db.get(User, user_id)
    if user is None or not user.is_active or user.token_version != claims["tv"]:
        AUTH_FAILURES.labels("session_revoked").inc()
        raise Unauthenticated("Session is no longer valid", code="session_revoked")
    session = db.get(RefreshToken, session_id)
    if (
        session is None
        or session.user_id != user.id
        or session.revoked_at is not None
        or session.expires_at <= utcnow()
    ):
        AUTH_FAILURES.labels("session_revoked").inc()
        raise Unauthenticated("Session is no longer valid", code="session_revoked")
    if Role(user.role) is Role.PUBLIC:
        enforce_public_route_access(request.method, request.url.path)
    return Principal(user=user, session_id=session_id)


@dataclass(frozen=True)
class MfaEnrollmentPrincipal:
    """Caller of MFA enroll/confirm: a normal session, or (session_id None) the limited MFA setup token."""

    user: User
    session_id: uuid.UUID | None


def get_mfa_enrollment_principal(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    db: Annotated[Session, Depends(get_db)],
) -> MfaEnrollmentPrincipal:
    """
    Accepts either a full access token or the limited token from an `mfa_setup_required` login. The limited
    token is rejected by every other endpoint because get_principal only accepts `typ: access`.
    """
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise Unauthenticated("Authentication required")
    if token_type(credentials.credentials) != MFA_SETUP_TYPE:
        principal = get_principal(request, credentials, db)
        return MfaEnrollmentPrincipal(user=principal.user, session_id=principal.session_id)

    claims = decode_mfa_setup_token(credentials.credentials)
    try:
        user = db.get(User, uuid.UUID(claims["sub"]))
    except ValueError as exc:
        raise Unauthenticated("Invalid access token", code="invalid_token") from exc
    still_required = (
        user is not None
        and not user.totp_enabled
        and Role(user.role).value in get_settings().mfa_required_role_set
    )
    if user is None or not user.is_active or user.token_version != claims["tv"] or not still_required:
        AUTH_FAILURES.labels("session_revoked").inc()
        raise Unauthenticated("Session is no longer valid", code="session_revoked")
    return MfaEnrollmentPrincipal(user=user, session_id=None)


CurrentPrincipal = Annotated[Principal, Depends(get_principal)]
MfaEnrollmentCaller = Annotated[MfaEnrollmentPrincipal, Depends(get_mfa_enrollment_principal)]
DbSession = Annotated[Session, Depends(get_db)]


def requires(permission: Permission) -> Callable[[Principal], None]:
    """Route dependency that rejects unauthorized roles before the request body is validated."""

    def check(principal: CurrentPrincipal) -> None:
        require_permission(principal.user, permission)

    return check
