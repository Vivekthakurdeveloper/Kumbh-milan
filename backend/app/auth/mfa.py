"""Time-based one-time passwords: the second login factor and step-up on privileged API actions.

This is not phishing-resistant MFA. Enrollment stays disabled until an approved mechanism and recovery
procedure are selected (MFA_MODE=totp). Once an account has totp_enabled, sign-in always requires the code,
whatever MFA_MODE says later; see app.auth.service.verify_mfa_login.
"""

import base64
import hashlib
import hmac
import os
import secrets
import struct
import time
import uuid
from urllib.parse import quote

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.audit import AuditAction, record_audit
from app.common.context import step_up_code_var
from app.common.crypto import decrypt_text, encrypt_text
from app.common.errors import Conflict, Forbidden, ValidationFailed
from app.common.time import utcnow
from app.config import get_settings
from app.models import MfaRecoveryCode, RefreshToken, User
from app.models.enums import Role

_STEP = 30
_DIGITS = 6


def generate_secret() -> bytes:
    return os.urandom(20)


def encode_secret(secret: bytes) -> str:
    return base64.b32encode(secret).decode("ascii").rstrip("=")


def decode_secret(encoded: str) -> bytes:
    padding = "=" * ((8 - len(encoded) % 8) % 8)
    return base64.b32decode(encoded.upper() + padding, casefold=True)


def totp(secret: bytes, when: float | None = None) -> str:
    counter = int((time.time() if when is None else when) // _STEP)
    digest = hmac.new(secret, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{binary % 10 ** _DIGITS:0{_DIGITS}d}"


def verify_totp(secret: bytes, code: str, when: float | None = None) -> bool:
    return match_totp_step(secret, code, when) is not None


def match_totp_step(secret: bytes, code: str, when: float | None = None) -> int | None:
    """The 30-second time step the code belongs to (within one step of drift), or None. Constant-time compare."""
    if len(code) != _DIGITS or not code.isdigit():
        return None
    moment = time.time() if when is None else when
    matched = None
    for shift in (-1, 0, 1):
        candidate = moment + shift * _STEP
        if hmac.compare_digest(totp(secret, candidate), code) and matched is None:
            matched = int(candidate // _STEP)
    return matched


def otpauth_uri(username: str, encoded_secret: str) -> str:
    """otpauth://totp/KumbhSetu:{username}?secret=...&issuer=KumbhSetu&algorithm=SHA1&digits=6&period=30"""
    issuer = get_settings().mfa_issuer
    label = f"{quote(issuer, safe='')}:{quote(username, safe='')}"
    return (
        f"otpauth://totp/{label}?secret={encoded_secret}&issuer={quote(issuer, safe='')}"
        f"&algorithm=SHA1&digits={_DIGITS}&period={_STEP}"
    )


def user_secret(user: User) -> bytes:
    return decode_secret(decrypt_text(user.totp_secret_ciphertext or ""))


def mfa_required_for(user: User) -> bool:
    """True when policy (MFA_REQUIRED_ROLES, with MFA_MODE=totp) says this user must have MFA."""
    return Role(user.role).value in get_settings().mfa_required_role_set


# --- recovery codes ---------------------------------------------------------------------------------

# No 0/O/1/I so a code read off paper cannot be mistyped. 10 characters of 32 symbols = 50 bits.
_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_RECOVERY_LENGTH = 10


def normalise_recovery_code(code: str) -> str:
    return "".join(ch for ch in code.upper() if ch.isalnum())


def looks_like_recovery_code(code: str) -> bool:
    cleaned = normalise_recovery_code(code)
    return len(cleaned) == _RECOVERY_LENGTH and all(ch in _RECOVERY_ALPHABET for ch in cleaned)


def _hash_recovery_code(user_id: uuid.UUID, code: str) -> str:
    return hashlib.sha256(f"mfa-recovery:{user_id}:{normalise_recovery_code(code)}".encode()).hexdigest()


def _new_recovery_code() -> str:
    raw = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(_RECOVERY_LENGTH))
    return f"{raw[:5]}-{raw[5:]}"


def issue_recovery_codes(db: Session, user: User) -> list[str]:
    """Replaces any existing codes. The plaintext is returned once and never stored."""
    db.execute(delete(MfaRecoveryCode).where(MfaRecoveryCode.user_id == user.id))
    codes: list[str] = []
    while len(codes) < get_settings().mfa_recovery_code_count:
        candidate = _new_recovery_code()
        if candidate not in codes:
            codes.append(candidate)
    for code in codes:
        db.add(MfaRecoveryCode(id=uuid.uuid4(), user_id=user.id, code_hash=_hash_recovery_code(user.id, code)))
    return codes


def consume_recovery_code(db: Session, user: User, code: str) -> bool:
    """Marks a matching unused code as used. The caller holds a lock on the user row, so two requests cannot
    spend the same code."""
    if not looks_like_recovery_code(code):
        return False
    row = db.scalar(
        select(MfaRecoveryCode)
        .where(
            MfaRecoveryCode.user_id == user.id,
            MfaRecoveryCode.code_hash == _hash_recovery_code(user.id, code),
            MfaRecoveryCode.used_at.is_(None),
        )
        .with_for_update()
    )
    if row is None:
        return False
    row.used_at = utcnow()
    return True


def remaining_recovery_codes(db: Session, user: User) -> int:
    return db.scalar(
        select(func.count()).select_from(MfaRecoveryCode).where(
            MfaRecoveryCode.user_id == user.id, MfaRecoveryCode.used_at.is_(None)
        )
    ) or 0


def _clear_mfa(db: Session, user: User) -> None:
    user.totp_secret_ciphertext = None
    user.totp_enabled = False
    user.totp_last_used_step = None
    db.execute(delete(MfaRecoveryCode).where(MfaRecoveryCode.user_id == user.id))


# --- enroll / confirm / disable ---------------------------------------------------------------------


def _require_mode() -> None:
    if get_settings().mfa_mode != "totp":
        raise Conflict(
            "MFA enrollment is disabled until an approved mechanism is configured",
            code="mfa_disabled",
        )


def _require_staff(user: User) -> None:
    """MFA is for staff only. Citizens never enroll and are never asked for a code."""
    if Role(user.role) is Role.PUBLIC:
        raise Forbidden("MFA is not available for citizen accounts", code="mfa_not_available_for_role")


def begin_enrollment(db: Session, user: User) -> str:
    _require_staff(user)
    _require_mode()
    if user.totp_enabled:
        raise Conflict("MFA is already enabled", code="mfa_already_enabled")
    secret = generate_secret()
    user.totp_secret_ciphertext = encrypt_text(encode_secret(secret))
    user.totp_enabled = False
    record_audit(
        db, action=AuditAction.MFA_ENROLL_STARTED, entity_type="user", entity_id=user.id, actor_user_id=user.id,
        after={"method": "totp"},
    )
    db.commit()
    return encode_secret(secret)


def confirm_enrollment(
    db: Session, user: User, code: str, *, keep_session_id: uuid.UUID | None = None
) -> list[str]:
    """
    Enables TOTP and returns the one-time recovery codes (shown once, never retrievable again). Every other
    session is revoked, because those were signed in with the password alone and would otherwise keep working
    without the second factor. The caller's own session stays signed in.
    """
    _require_staff(user)
    _require_mode()
    if user.totp_enabled:
        raise Conflict("MFA is already enabled", code="mfa_already_enabled")
    if not user.totp_secret_ciphertext:
        raise Conflict("Start MFA enrollment first", code="mfa_enrollment_missing")
    secret = decode_secret(decrypt_text(user.totp_secret_ciphertext))
    step = match_totp_step(secret, code)
    if step is None:
        raise ValidationFailed("The authentication code did not match", code="mfa_code_invalid")
    user.totp_enabled = True
    user.totp_last_used_step = step
    others = [RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None)]
    if keep_session_id is not None:
        others.append(RefreshToken.id != keep_session_id)
    db.execute(update(RefreshToken).where(*others).values(revoked_at=utcnow(), revoked_reason="mfa_enabled"))
    recovery_codes = issue_recovery_codes(db, user)
    record_audit(
        db, action=AuditAction.MFA_ENABLED, entity_type="user", entity_id=user.id, actor_user_id=user.id,
        after={"method": "totp", "recovery_codes_issued": len(recovery_codes)},
    )
    db.commit()
    return recovery_codes


def disable_mfa(
    db: Session,
    user: User,
    *,
    password: str,
    code: str | None,
    recovery_code: str | None,
    keep_session_id: uuid.UUID | None,
) -> None:
    """
    Turns MFA off for the caller. Needs the password and a current authenticator code (or a recovery code),
    so a stolen session alone cannot remove the second factor. Refused for roles that MFA_REQUIRED_ROLES makes
    mandatory; an administrator must reset those accounts instead. Other sessions are signed out.
    """
    from app.auth.passwords import verify_password

    locked = db.get(User, user.id, with_for_update=True)
    if locked is None or not locked.totp_enabled:
        raise Conflict("MFA is not enabled", code="mfa_not_enabled")
    if mfa_required_for(locked):
        raise Forbidden("MFA is required for your role and cannot be turned off", code="mfa_required_for_role")
    if not verify_password(locked.password_hash, password):
        _audit_disable_failure(db, locked, "bad_password")
        raise ValidationFailed("The password is incorrect", code="invalid_current_password")

    method = "totp"
    if recovery_code is not None:
        if not consume_recovery_code(db, locked, recovery_code):
            _audit_disable_failure(db, locked, "bad_recovery_code")
            raise ValidationFailed("The recovery code did not match", code="mfa_code_invalid")
        method = "recovery_code"
    else:
        step = match_totp_step(user_secret(locked), code or "")
        last = locked.totp_last_used_step
        if step is None or (last is not None and step <= last):
            _audit_disable_failure(db, locked, "bad_code")
            raise ValidationFailed("The authentication code did not match", code="mfa_code_invalid")

    _clear_mfa(db, locked)
    others = [RefreshToken.user_id == locked.id, RefreshToken.revoked_at.is_(None)]
    if keep_session_id is not None:
        others.append(RefreshToken.id != keep_session_id)
    db.execute(update(RefreshToken).where(*others).values(revoked_at=utcnow(), revoked_reason="mfa_disabled"))
    record_audit(
        db, action=AuditAction.MFA_DISABLED, entity_type="user", entity_id=locked.id, actor_user_id=locked.id,
        after={"verified_with": method},
    )
    db.commit()


def regenerate_recovery_codes(db: Session, user: User, code: str) -> list[str]:
    """
    Replaces every recovery code, used or not, with a fresh set. Needs a current authenticator code: a recovery
    code is not accepted, because one stolen backup code must not be able to invalidate the rest. The code's
    time step is consumed, so it cannot also be used to sign in.
    """
    locked = db.get(User, user.id, with_for_update=True)
    if locked is None or not locked.totp_enabled:
        raise Conflict("MFA is not enabled", code="mfa_not_enabled")
    step = match_totp_step(user_secret(locked), code)
    last = locked.totp_last_used_step
    if step is None or (last is not None and step <= last):
        record_audit(
            db, action=AuditAction.MFA_LOGIN_FAILED, entity_type="user", entity_id=locked.id,
            actor_user_id=locked.id, after={"during": "recovery_codes_regenerate", "reason": "bad_code"},
        )
        db.commit()
        raise ValidationFailed("The authentication code did not match", code="mfa_code_invalid")
    locked.totp_last_used_step = step
    codes = issue_recovery_codes(db, locked)
    record_audit(
        db, action=AuditAction.MFA_RECOVERY_CODES_REGENERATED, entity_type="user", entity_id=locked.id,
        actor_user_id=locked.id, after={"recovery_codes_issued": len(codes)},
    )
    db.commit()
    return codes


def _audit_disable_failure(db: Session, user: User, reason: str) -> None:
    record_audit(
        db, action=AuditAction.MFA_LOGIN_FAILED, entity_type="user", entity_id=user.id, actor_user_id=user.id,
        after={"during": "mfa_disable", "reason": reason},
    )
    db.commit()


def admin_reset_mfa(db: Session, actor: User | None, target: User) -> None:
    """
    For staff who lost their phone. Removes the secret and every recovery code and leaves the account without
    MFA. The caller revokes the target's sessions. If the role is in MFA_REQUIRED_ROLES the next login returns
    mfa_setup_required.
    """
    had_mfa = bool(target.totp_enabled)
    _clear_mfa(db, target)
    record_audit(
        db, action=AuditAction.MFA_RESET, entity_type="user", entity_id=target.id,
        actor_user_id=actor.id if actor else None,
        after={"had_mfa": had_mfa, "target_role": Role(target.role), "source": "api" if actor else "cli"},
    )
    if had_mfa:
        # In-app only: the user sees it after they sign in again and set MFA back up.
        from app.models.enums import StaffNotificationKind
        from app.services.staff_notifications import notify

        notify(
            db, [target.id], StaffNotificationKind.MFA_RESET, link="/account/mfa",
            dedupe=f"mfa-reset:{target.id}:{uuid.uuid4()}",
        )


def require_step_up(actor: User) -> None:
    """No-op unless MFA_MODE=totp. Does not claim the method is phishing resistant."""
    if get_settings().mfa_mode != "totp":
        return
    if not actor.totp_enabled or not actor.totp_secret_ciphertext:
        raise Forbidden("Enroll MFA before this privileged action", code="mfa_enrollment_required")
    code = step_up_code_var.get() or ""
    secret = decode_secret(decrypt_text(actor.totp_secret_ciphertext))
    if not verify_totp(secret, code):
        raise Forbidden("Step-up authentication failed", code="step_up_required")
