"""Two-step sign-in: POST /auth/login answers mfa_required for TOTP accounts; POST /auth/mfa/verify-login issues tokens."""

import threading
import time
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from app.auth import service as auth_service
from app.auth.mfa import decode_secret, encode_secret, generate_secret, totp
from app.common.crypto import encrypt_text
from app.common.errors import TooManyRequests, Unauthenticated
from app.common.time import utcnow
from app.config import get_settings
from app.database import SessionLocal
from app.main import create_app
from app.models import AuditEvent, LoginAttempt, MfaLoginChallenge, RefreshToken, StaffNotification, User
from app.models.enums import Role
from tests.helpers import API, PASSWORD, create_user, login

TOKEN_KEYS = {"access_token", "refresh_token", "token_type", "expires_in"}


def enable_mfa(user_id: uuid.UUID) -> bytes:
    """Turns on TOTP directly, as a completed enrollment would."""
    secret = generate_secret()
    with SessionLocal() as db:
        user = db.get(User, user_id)
        user.totp_secret_ciphertext = encrypt_text(encode_secret(secret))
        user.totp_enabled = True
        db.commit()
    return secret


def next_code(secret: bytes) -> str:
    """A code for the next 30-second step: valid within the drift window and never used before in this test."""
    return totp(secret, time.time() + 30)


def forget_used_code(user_id: uuid.UUID) -> None:
    """Lets a test sign in twice within one 30-second step without waiting for a new code."""
    with SessionLocal() as db:
        db.get(User, user_id).totp_last_used_step = None
        db.commit()


def start_login(client: TestClient, username: str, password: str = PASSWORD) -> dict:
    response = client.post(f"{API}/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return response.json()


def verify(client: TestClient, challenge: str, code: str):
    return client.post(f"{API}/auth/mfa/verify-login", json={"challenge_token": challenge, "mfa_code": code})


@pytest.fixture
def mfa_user(client):
    user_id = create_user("mfa_admin", Role.ADMIN, None)
    return user_id, enable_mfa(user_id)


def _sessions(user_id: uuid.UUID) -> int:
    with SessionLocal() as db:
        return db.scalar(select(func.count()).select_from(RefreshToken).where(RefreshToken.user_id == user_id))


# --- login, step 1 -------------------------------------------------------------------------------


def test_login_without_mfa_is_unchanged(client, actors):
    body = start_login(client, "police")
    assert set(body) == TOKEN_KEYS
    assert body["token_type"] == "bearer"
    me = client.get(f"{API}/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"})
    assert me.status_code == 200 and me.json()["mfa_enabled"] is False


def test_mfa_login_returns_challenge_and_no_tokens(client, mfa_user):
    user_id, _ = mfa_user
    body = start_login(client, "mfa_admin")
    assert body["mfa_required"] is True
    assert body["message"] == "MFA verification required."
    assert body["challenge_expires_in"] == get_settings().mfa_login_challenge_ttl_seconds
    assert body["challenge_token"].startswith("mfa.")
    assert not TOKEN_KEYS & set(body)
    assert _sessions(user_id) == 0
    with SessionLocal() as db:
        challenge = db.scalars(select(MfaLoginChallenge).where(MfaLoginChallenge.user_id == user_id)).one()
        assert challenge.token_hash != body["challenge_token"] and len(challenge.token_hash) == 64
        assert not db.scalars(select(LoginAttempt).where(LoginAttempt.succeeded.is_(True))).all()


def test_wrong_password_on_mfa_account_is_generic(client, mfa_user):
    wrong = client.post(f"{API}/auth/login", json={"username": "mfa_admin", "password": "not-the-password"})
    unknown = client.post(f"{API}/auth/login", json={"username": "ghost_user", "password": "not-the-password"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["error"] == {**unknown.json()["error"], "request_id": wrong.json()["error"]["request_id"]}
    assert "challenge_token" not in wrong.text


# --- verify-login, step 2 ------------------------------------------------------------------------


def test_correct_code_issues_working_tokens(client, mfa_user):
    user_id, secret = mfa_user
    challenge = start_login(client, "mfa_admin")["challenge_token"]
    response = verify(client, challenge, next_code(secret))
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == TOKEN_KEYS and body["token_type"] == "bearer"
    headers = {"Authorization": f"Bearer {body['access_token']}"}
    me = client.get(f"{API}/auth/me", headers=headers)
    assert me.status_code == 200 and me.json()["mfa_enabled"] is True
    assert _sessions(user_id) == 1
    with SessionLocal() as db:
        row = db.scalars(select(MfaLoginChallenge)).one()
        assert row.consumed_reason == "used"
        assert db.scalar(select(func.count()).select_from(LoginAttempt).where(LoginAttempt.succeeded.is_(True))) == 1


def test_wrong_code_is_rejected_and_issues_nothing(client, mfa_user):
    user_id, secret = mfa_user
    challenge = start_login(client, "mfa_admin")["challenge_token"]
    good = next_code(secret)
    wrong = f"{(int(good) + 1) % 1_000_000:06d}"
    response = verify(client, challenge, wrong)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "mfa_code_invalid"
    assert "access_token" not in response.text
    assert _sessions(user_id) == 0
    # The challenge survives a single typo.
    assert verify(client, challenge, good).status_code == 200


def test_expired_challenge_is_rejected(client, mfa_user):
    _, secret = mfa_user
    challenge = start_login(client, "mfa_admin")["challenge_token"]
    with SessionLocal() as db:
        db.execute(update(MfaLoginChallenge).values(expires_at=utcnow() - timedelta(seconds=1)))
        db.commit()
    response = verify(client, challenge, next_code(secret))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "mfa_challenge_expired"
    assert verify(client, challenge, next_code(secret)).json()["error"]["code"] == "mfa_challenge_invalid"


def test_consumed_challenge_cannot_be_replayed(client, mfa_user):
    _, secret = mfa_user
    challenge = start_login(client, "mfa_admin")["challenge_token"]
    code = next_code(secret)
    assert verify(client, challenge, code).status_code == 200
    replay = verify(client, challenge, code)
    assert replay.status_code == 401
    assert replay.json()["error"]["code"] == "mfa_challenge_invalid"


def test_same_code_cannot_be_used_for_a_second_login(client, mfa_user):
    _, secret = mfa_user
    code = next_code(secret)
    assert verify(client, start_login(client, "mfa_admin")["challenge_token"], code).status_code == 200
    second = verify(client, start_login(client, "mfa_admin")["challenge_token"], code)
    assert second.status_code == 401
    assert second.json()["error"]["code"] == "mfa_code_invalid"


def test_tampered_or_unknown_challenge_is_rejected(client, mfa_user):
    _, secret = mfa_user
    challenge = start_login(client, "mfa_admin")["challenge_token"]
    for bad in (challenge[:-2] + "xx", f"mfa.{uuid.uuid4()}.abc", "not-a-challenge", challenge.removeprefix("mfa.")):
        response = verify(client, bad, next_code(secret))
        assert response.status_code == 401, bad
        assert response.json()["error"]["code"] == "mfa_challenge_invalid"
    assert verify(client, challenge, next_code(secret)).status_code == 200


def test_newer_login_supersedes_older_challenge(client, mfa_user):
    _, secret = mfa_user
    first = start_login(client, "mfa_admin")["challenge_token"]
    second = start_login(client, "mfa_admin")["challenge_token"]
    assert verify(client, first, next_code(secret)).json()["error"]["code"] == "mfa_challenge_invalid"
    assert verify(client, second, next_code(secret)).status_code == 200


@pytest.mark.parametrize(
    "payload",
    [
        {"challenge_token": "mfa.x.y", "mfa_code": "12345"},
        {"challenge_token": "mfa.x.y", "mfa_code": "1234567"},
        {"challenge_token": "mfa.x.y", "mfa_code": "12a456"},
        {"challenge_token": "mfa.x.y", "mfa_code": 123456},
        {"challenge_token": "mfa.x.y"},
        {"mfa_code": "123456"},
        {"challenge_token": "", "mfa_code": "123456"},
        {"challenge_token": "mfa.x.y", "mfa_code": "123456", "extra": True},
    ],
)
def test_malformed_verify_request_is_422(client, payload):
    response = client.post(f"{API}/auth/mfa/verify-login", json=payload)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_failed"
    assert "123456" not in response.text and "12345" not in str(response.json()["error"]["details"])


def test_too_many_wrong_codes_burn_the_challenge(client, mfa_user, monkeypatch):
    monkeypatch.setattr(get_settings(), "mfa_login_max_attempts", 2)
    user_id, secret = mfa_user
    challenge = start_login(client, "mfa_admin")["challenge_token"]
    good = next_code(secret)
    wrong = f"{(int(good) + 7) % 1_000_000:06d}"
    assert verify(client, challenge, wrong).status_code == 401
    burned = verify(client, challenge, wrong)
    assert burned.status_code == 429
    assert burned.json()["error"]["code"] == "mfa_attempts_exceeded"
    # Even the right code no longer works on a burned challenge.
    after = verify(client, challenge, good)
    assert after.status_code == 429 and "access_token" not in after.text
    assert _sessions(user_id) == 0
    with SessionLocal() as db:
        assert db.scalars(select(AuditEvent.action).where(AuditEvent.action == "MFA_CHALLENGE_BURNED")).all()


def test_wrong_codes_count_toward_account_lockout(client, mfa_user):
    _, secret = mfa_user
    challenge = start_login(client, "mfa_admin")["challenge_token"]
    good = next_code(secret)
    wrong = f"{(int(good) + 3) % 1_000_000:06d}"
    for _ in range(get_settings().login_max_failures):
        assert verify(client, challenge, wrong).status_code == 401
    locked = verify(client, challenge, good)
    assert locked.status_code == 429
    assert locked.json()["error"]["code"] == "account_temporarily_locked"
    relogin = client.post(f"{API}/auth/login", json={"username": "mfa_admin", "password": PASSWORD})
    assert relogin.status_code == 429


def test_challenge_token_is_not_an_access_or_refresh_token(client, mfa_user):
    challenge = start_login(client, "mfa_admin")["challenge_token"]
    headers = {"Authorization": f"Bearer {challenge}"}
    for method, path in (("GET", "/auth/me"), ("GET", "/cases"), ("POST", "/auth/logout"), ("GET", "/users")):
        response = client.request(method, f"{API}{path}", headers=headers)
        assert response.status_code == 401, path
    assert client.post(f"{API}/auth/refresh", json={"refresh_token": challenge}).status_code == 401
    assert client.post(f"{API}/assistant/ask", json={"question": "help"}, headers=headers).status_code == 401


def test_password_change_invalidates_pending_challenge(client, mfa_user):
    user_id, secret = mfa_user
    challenge = start_login(client, "mfa_admin")["challenge_token"]
    with SessionLocal() as db:
        user = db.get(User, user_id)
        auth_service.revoke_all_sessions(db, user, "password_changed")
        db.commit()
    response = verify(client, challenge, next_code(secret))
    assert response.status_code == 401 and response.json()["error"]["code"] == "mfa_challenge_invalid"


def test_deactivated_user_cannot_finish_mfa(client, mfa_user):
    user_id, secret = mfa_user
    challenge = start_login(client, "mfa_admin")["challenge_token"]
    with SessionLocal() as db:
        db.get(User, user_id).is_active = False
        db.commit()
    assert verify(client, challenge, next_code(secret)).status_code == 401


# --- unchanged session behaviour -----------------------------------------------------------------


def test_refresh_and_logout_unchanged_after_mfa_login(client, mfa_user):
    user_id, secret = mfa_user
    tokens = verify(client, start_login(client, "mfa_admin")["challenge_token"], next_code(secret)).json()
    rotated = client.post(f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert rotated.status_code == 200 and set(rotated.json()) == TOKEN_KEYS
    assert client.post(f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401
    assert client.post(f"{API}/auth/refresh", json={"refresh_token": rotated.json()["refresh_token"]}).status_code == 401

    forget_used_code(user_id)
    fresh = verify(client, start_login(client, "mfa_admin")["challenge_token"], next_code(secret))
    assert fresh.status_code == 200
    headers = {"Authorization": f"Bearer {fresh.json()['access_token']}"}
    assert client.post(f"{API}/auth/logout", headers=headers).status_code == 204
    assert client.get(f"{API}/auth/me", headers=headers).status_code == 401
    assert client.post(f"{API}/auth/refresh", json={"refresh_token": fresh.json()["refresh_token"]}).status_code == 401


def test_concurrent_verification_succeeds_once(client, mfa_user):
    _, secret = mfa_user
    challenge = start_login(client, "mfa_admin")["challenge_token"]
    code = next_code(secret)
    results: list[str] = []
    barrier = threading.Barrier(5)

    def attempt() -> None:
        with SessionLocal() as db:
            barrier.wait()
            try:
                auth_service.verify_mfa_login(db, challenge_token=challenge, code=code, user_agent=None)
                results.append("ok")
            except (Unauthenticated, TooManyRequests) as exc:
                results.append(exc.code)

    threads = [threading.Thread(target=attempt) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert results.count("ok") == 1, results
    assert set(results) - {"ok"} <= {"mfa_challenge_invalid"}


# --- enrollment through the API ------------------------------------------------------------------


def test_enroll_confirm_then_login_requires_mfa(client, actors, monkeypatch):
    other_headers, other_refresh = login(client, "helpdesk")  # before MFA_MODE=totp makes setup mandatory
    monkeypatch.setattr(get_settings(), "mfa_mode", "totp")
    enrolled = client.post(f"{API}/auth/mfa/enroll", headers=actors.helpdesk.headers)
    assert enrolled.status_code == 200
    secret = decode_secret(enrolled.json()["secret"])
    uri = enrolled.json()["otpauth_uri"]
    assert uri == (
        f"otpauth://totp/KumbhSetu:helpdesk?secret={enrolled.json()['secret']}&issuer=KumbhSetu"
        "&algorithm=SHA1&digits=6&period=30"
    )
    assert enrolled.json()["digits"] == 6 and enrolled.json()["period_seconds"] == 30
    confirm = client.post(f"{API}/auth/mfa/confirm", json={"code": totp(secret)}, headers=actors.helpdesk.headers)
    assert confirm.status_code == 200, confirm.text
    assert len(confirm.json()["recovery_codes"]) == get_settings().mfa_recovery_code_count
    assert confirm.json()["access_token"] is None  # an ordinary session is already signed in
    # The enrolling session stays; sessions signed in with only the password are signed out.
    assert client.get(f"{API}/auth/me", headers=actors.helpdesk.headers).json()["mfa_enabled"] is True
    assert client.get(f"{API}/auth/me", headers=other_headers).status_code == 401
    assert client.post(f"{API}/auth/refresh", json={"refresh_token": other_refresh}).status_code == 401

    body = start_login(client, "helpdesk")
    assert body["mfa_required"] is True and "access_token" not in body
    assert verify(client, body["challenge_token"], next_code(secret)).status_code == 200


def test_mfa_still_required_after_mfa_mode_is_switched_off(client, mfa_user, monkeypatch):
    monkeypatch.setattr(get_settings(), "mfa_mode", "disabled")
    _, secret = mfa_user
    body = start_login(client, "mfa_admin")
    assert body["mfa_required"] is True
    assert verify(client, body["challenge_token"], next_code(secret)).status_code == 200


def test_secrets_never_reach_the_audit_log(client, mfa_user):
    _, secret = mfa_user
    challenge = start_login(client, "mfa_admin")["challenge_token"]
    code = next_code(secret)
    verify(client, challenge, f"{(int(code) + 1) % 1_000_000:06d}")
    verify(client, challenge, code)
    with SessionLocal() as db:
        dumped = " ".join(str((e.before_state, e.after_state)) for e in db.scalars(select(AuditEvent)))
    assert challenge not in dumped and challenge.split(".")[-1] not in dumped
    assert code not in dumped and encode_secret(secret) not in dumped


def test_verify_login_is_rate_limited_per_ip(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "rate_limit_mfa_verify_per_minute", 2)
    with TestClient(create_app()) as limited:
        payload = {"challenge_token": "mfa.x.y", "mfa_code": "123456"}
        statuses = [limited.post(f"{API}/auth/mfa/verify-login", json=payload).status_code for _ in range(3)]
        assert statuses[:2] == [401, 401]
        assert statuses[2] == 429


# --- staff only, forced setup, recovery codes, disable, admin reset ------------------------------------------


def _enroll_and_confirm(client, headers) -> tuple[bytes, list[str]]:
    enrolled = client.post(f"{API}/auth/mfa/enroll", headers=headers)
    assert enrolled.status_code == 200, enrolled.text
    secret = decode_secret(enrolled.json()["secret"])
    confirm = client.post(f"{API}/auth/mfa/confirm", json={"code": totp(secret)}, headers=headers)
    assert confirm.status_code == 200, confirm.text
    return secret, confirm.json()["recovery_codes"]


def _public_headers(client) -> dict[str, str]:
    create_user("citizen_one", Role.PUBLIC, None)
    return login(client, "citizen_one")[0]


def test_public_cannot_enroll_or_confirm(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "mfa_mode", "totp")
    headers = _public_headers(client)
    assert client.post(f"{API}/auth/mfa/enroll", headers=headers).status_code == 403
    assert client.post(f"{API}/auth/mfa/confirm", json={"code": "123456"}, headers=headers).status_code == 403
    assert client.post(
        f"{API}/auth/mfa/disable", json={"password": PASSWORD, "code": "123456"}, headers=headers
    ).status_code == 403


def test_public_never_gets_mfa_challenge_even_with_leftover_totp(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "mfa_mode", "totp")
    user_id = create_user("citizen_two", Role.PUBLIC, None)
    enable_mfa(user_id)
    assert set(start_login(client, "citizen_two")) == TOKEN_KEYS


def test_staff_without_mfa_gets_setup_required_and_limited_token(client, actors, monkeypatch):
    monkeypatch.setattr(get_settings(), "mfa_mode", "totp")
    body = start_login(client, "police")
    assert body["mfa_setup_required"] is True and not TOKEN_KEYS & set(body)
    assert body["setup_token_expires_in"] == get_settings().mfa_setup_token_ttl_seconds
    limited = {"Authorization": f"Bearer {body['setup_token']}"}
    # Useless anywhere except enroll and confirm.
    assert client.get(f"{API}/auth/me", headers=limited).status_code == 401
    assert client.get(f"{API}/cases", headers=limited).status_code == 401

    secret, recovery_codes = _enroll_and_confirm(client, limited)
    assert len(recovery_codes) == get_settings().mfa_recovery_code_count
    again = client.post(f"{API}/auth/mfa/confirm", json={"code": totp(secret)}, headers=limited)
    assert again.status_code == 401  # the limited token dies once MFA is on
    after = start_login(client, "police")
    assert after["mfa_required"] is True


def test_confirm_with_setup_token_signs_the_user_in(client, actors, monkeypatch):
    monkeypatch.setattr(get_settings(), "mfa_mode", "totp")
    limited = {"Authorization": f"Bearer {start_login(client, 'helpdesk')['setup_token']}"}
    enrolled = client.post(f"{API}/auth/mfa/enroll", headers=limited).json()
    confirm = client.post(
        f"{API}/auth/mfa/confirm", json={"code": totp(decode_secret(enrolled["secret"]))}, headers=limited
    )
    body = confirm.json()
    assert confirm.status_code == 200 and body["recovery_codes"] and body["token_type"] == "bearer"
    me = client.get(f"{API}/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"})
    assert me.status_code == 200 and me.json()["mfa_enabled"] is True


def test_required_roles_ignored_while_mfa_mode_disabled(client, actors):
    assert set(start_login(client, "police")) == TOKEN_KEYS


def test_role_not_in_required_roles_logs_in_normally(client, actors, monkeypatch):
    monkeypatch.setattr(get_settings(), "mfa_mode", "totp")
    monkeypatch.setattr(get_settings(), "mfa_required_roles", "ADMIN")
    assert set(start_login(client, "police")) == TOKEN_KEYS
    assert start_login(client, "admin")["mfa_setup_required"] is True


def test_recovery_code_signs_in_once(client, actors, monkeypatch):
    monkeypatch.setattr(get_settings(), "mfa_mode", "totp")
    secret, codes = _enroll_and_confirm(client, actors.helpdesk.headers)
    challenge = start_login(client, "helpdesk")["challenge_token"]
    bad = client.post(f"{API}/auth/mfa/verify-login", json={"challenge_token": challenge, "recovery_code": "AAAAA-AAAAA"})
    assert bad.status_code == 401 and bad.json()["error"]["code"] == "mfa_code_invalid"
    good = client.post(f"{API}/auth/mfa/verify-login", json={"challenge_token": challenge, "recovery_code": codes[0].lower()})
    assert good.status_code == 200 and set(good.json()) == TOKEN_KEYS
    second = start_login(client, "helpdesk")["challenge_token"]
    reused = client.post(f"{API}/auth/mfa/verify-login", json={"challenge_token": second, "recovery_code": codes[0]})
    assert reused.status_code == 401
    other = client.post(f"{API}/auth/mfa/verify-login", json={"challenge_token": second, "recovery_code": codes[1]})
    assert other.status_code == 200
    with SessionLocal() as db:
        actions = {e.action for e in db.scalars(select(AuditEvent))}
        dumped = " ".join(str(e.after_state) for e in db.scalars(select(AuditEvent)))
    assert {"MFA_ENROLL_STARTED", "MFA_ENABLED", "MFA_RECOVERY_CODE_USED", "MFA_LOGIN_FAILED", "LOGIN_SUCCEEDED"} <= actions
    assert not any(code in dumped for code in codes)


def test_verify_login_needs_exactly_one_code(client, mfa_user):
    challenge = start_login(client, "mfa_admin")["challenge_token"]
    for payload in ({}, {"mfa_code": "123456", "recovery_code": "ABCDE-FGH23"}):
        response = client.post(f"{API}/auth/mfa/verify-login", json={"challenge_token": challenge, **payload})
        assert response.status_code == 422


def test_user_read_and_list_show_mfa_enabled(client, actors, monkeypatch):
    enable_mfa(actors.police.id)
    one = client.get(f"{API}/users/{actors.police.id}", headers=actors.admin.headers).json()
    assert one["mfa_enabled"] is True
    items = client.get(f"{API}/users?limit=100", headers=actors.admin.headers).json()["items"]
    by_name = {item["username"]: item["mfa_enabled"] for item in items}
    assert by_name["police"] is True and by_name["helpdesk"] is False


def test_admin_reset_mfa_clears_factor_and_forces_new_setup(client, actors, monkeypatch):
    monkeypatch.setattr(get_settings(), "mfa_mode", "totp")
    secret, _ = _enroll_and_confirm(client, actors.helpdesk.headers)
    reset = client.post(f"{API}/users/{actors.helpdesk.id}/mfa/reset", headers=actors.admin.headers)
    # With MFA_MODE=totp the admin must enroll and send a step-up code; without that the reset is refused.
    assert reset.status_code == 403
    admin_secret, _ = _enroll_and_confirm(client, actors.admin.headers)
    reset = client.post(
        f"{API}/users/{actors.helpdesk.id}/mfa/reset",
        headers={**actors.admin.headers, "X-Step-Up-Code": next_code(admin_secret)},
    )
    assert reset.status_code == 204, reset.text
    assert client.get(f"{API}/auth/me", headers=actors.helpdesk.headers).status_code == 401
    assert start_login(client, "helpdesk")["mfa_setup_required"] is True
    with SessionLocal() as db:
        user = db.get(User, actors.helpdesk.id)
        assert not user.totp_enabled and user.totp_secret_ciphertext is None
        assert "MFA_RESET" in {e.action for e in db.scalars(select(AuditEvent))}


def test_admin_cannot_reset_own_mfa_or_unknown_user(client, actors):
    own = client.post(f"{API}/users/{actors.admin.id}/mfa/reset", headers=actors.admin.headers)
    assert own.status_code == 403 and own.json()["error"]["code"] == "mfa_reset_self"
    missing = client.post(f"{API}/users/{uuid.uuid4()}/mfa/reset", headers=actors.admin.headers)
    assert missing.status_code == 404
    assert client.post(f"{API}/users/{actors.police.id}/mfa/reset", headers=actors.police.headers).status_code == 403


def test_disable_mfa(client, actors, monkeypatch):
    monkeypatch.setattr(get_settings(), "mfa_mode", "totp")
    monkeypatch.setattr(get_settings(), "mfa_required_roles", "ADMIN")
    secret, _ = _enroll_and_confirm(client, actors.helpdesk.headers)
    url = f"{API}/auth/mfa/disable"
    wrong_password = client.post(url, json={"password": "nope-nope-nope", "code": next_code(secret)}, headers=actors.helpdesk.headers)
    assert wrong_password.status_code == 422 and wrong_password.json()["error"]["code"] == "invalid_current_password"
    wrong_code = client.post(url, json={"password": PASSWORD, "code": "000000"}, headers=actors.helpdesk.headers)
    assert wrong_code.status_code == 422 and wrong_code.json()["error"]["code"] == "mfa_code_invalid"
    ok = client.post(url, json={"password": PASSWORD, "code": next_code(secret)}, headers=actors.helpdesk.headers)
    assert ok.status_code == 204, ok.text
    assert client.get(f"{API}/auth/me", headers=actors.helpdesk.headers).json()["mfa_enabled"] is False
    assert set(start_login(client, "helpdesk")) == TOKEN_KEYS
    again = client.post(url, json={"password": PASSWORD, "code": "123456"}, headers=actors.helpdesk.headers)
    assert again.status_code == 409 and again.json()["error"]["code"] == "mfa_not_enabled"
    with SessionLocal() as db:
        assert "MFA_DISABLED" in {e.action for e in db.scalars(select(AuditEvent))}


def test_required_role_cannot_disable_mfa(client, actors, monkeypatch):
    monkeypatch.setattr(get_settings(), "mfa_mode", "totp")
    secret, _ = _enroll_and_confirm(client, actors.police.headers)
    response = client.post(
        f"{API}/auth/mfa/disable", json={"password": PASSWORD, "code": next_code(secret)}, headers=actors.police.headers
    )
    assert response.status_code == 403 and response.json()["error"]["code"] == "mfa_required_for_role"


def test_me_reports_remaining_recovery_codes(client, actors, monkeypatch):
    monkeypatch.setattr(get_settings(), "mfa_mode", "totp")
    before = client.get(f"{API}/auth/me", headers=actors.helpdesk.headers).json()
    assert before["mfa_enabled"] is False and before["mfa_recovery_codes_remaining"] is None
    _, codes = _enroll_and_confirm(client, actors.helpdesk.headers)
    after = client.get(f"{API}/auth/me", headers=actors.helpdesk.headers).json()
    assert after["mfa_enabled"] is True and after["mfa_recovery_codes_remaining"] == len(codes)
    challenge = start_login(client, "helpdesk")["challenge_token"]
    spent = client.post(
        f"{API}/auth/mfa/verify-login", json={"challenge_token": challenge, "recovery_code": codes[0]}
    )
    assert spent.status_code == 200
    # Confirm keeps the enrolling session, and it sees the code that was just spent.
    me = client.get(f"{API}/auth/me", headers=actors.helpdesk.headers)
    assert me.status_code == 200 and me.json()["mfa_recovery_codes_remaining"] == len(codes) - 1


def test_regenerate_recovery_codes(client, actors, monkeypatch):
    monkeypatch.setattr(get_settings(), "mfa_mode", "totp")
    secret, old_codes = _enroll_and_confirm(client, actors.helpdesk.headers)
    url = f"{API}/auth/mfa/recovery-codes"
    rejected = client.post(url, json={"code": "000000"}, headers=actors.helpdesk.headers)
    assert rejected.status_code == 422 and rejected.json()["error"]["code"] == "mfa_code_invalid"
    # A recovery code cannot mint new codes.
    assert client.post(url, json={"recovery_code": old_codes[0]}, headers=actors.helpdesk.headers).status_code == 422
    fresh = client.post(url, json={"code": next_code(secret)}, headers=actors.helpdesk.headers)
    assert fresh.status_code == 200, fresh.text
    new_codes = fresh.json()["recovery_codes"]
    assert len(new_codes) == len(old_codes) and not set(new_codes) & set(old_codes)
    me = client.get(f"{API}/auth/me", headers=actors.helpdesk.headers).json()
    assert me["mfa_recovery_codes_remaining"] == len(new_codes)

    challenge = start_login(client, "helpdesk")["challenge_token"]
    stale = client.post(
        f"{API}/auth/mfa/verify-login", json={"challenge_token": challenge, "recovery_code": old_codes[1]}
    )
    assert stale.status_code == 401
    assert client.post(
        f"{API}/auth/mfa/verify-login", json={"challenge_token": challenge, "recovery_code": new_codes[0]}
    ).status_code == 200
    with SessionLocal() as db:
        dumped = " ".join(str(e.after_state) for e in db.scalars(select(AuditEvent)))
        actions = {e.action for e in db.scalars(select(AuditEvent))}
    assert "MFA_RECOVERY_CODES_REGENERATED" in actions
    assert not any(code in dumped for code in old_codes + new_codes)


def test_regenerate_requires_mfa(client, actors):
    response = client.post(f"{API}/auth/mfa/recovery-codes", json={"code": "123456"}, headers=actors.police.headers)
    assert response.status_code == 409 and response.json()["error"]["code"] == "mfa_not_enabled"


def test_admin_reset_notifies_the_user(client, actors, monkeypatch):
    monkeypatch.setattr(get_settings(), "mfa_mode", "totp")
    _enroll_and_confirm(client, actors.helpdesk.headers)
    admin_secret, _ = _enroll_and_confirm(client, actors.admin.headers)
    reset = client.post(
        f"{API}/users/{actors.helpdesk.id}/mfa/reset",
        headers={**actors.admin.headers, "X-Step-Up-Code": next_code(admin_secret)},
    )
    assert reset.status_code == 204, reset.text
    with SessionLocal() as db:
        notes = db.scalars(select(StaffNotification).where(StaffNotification.recipient_user_id == actors.helpdesk.id)).all()
    assert len(notes) == 1 and notes[0].kind == "MFA_RESET" and notes[0].link == "/account/mfa"
    # The user sees it once they are signed in again.
    limited = {"Authorization": f"Bearer {start_login(client, 'helpdesk')['setup_token']}"}
    enrolled = client.post(f"{API}/auth/mfa/enroll", headers=limited).json()
    confirm = client.post(
        f"{API}/auth/mfa/confirm", json={"code": totp(decode_secret(enrolled["secret"]))}, headers=limited
    )
    seen = client.get(f"{API}/staff-notifications", headers={"Authorization": f"Bearer {confirm.json()['access_token']}"})
    assert seen.status_code == 200 and seen.json()["items"][0]["kind"] == "MFA_RESET"


def test_lockout_is_audited_once(client, actors):
    for _ in range(get_settings().login_max_failures + 2):
        client.post(f"{API}/auth/login", json={"username": "police", "password": "wrong-password-1"})
    with SessionLocal() as db:
        locked = [e for e in db.scalars(select(AuditEvent)) if e.action == "ACCOUNT_LOCKED"]
    assert len(locked) == 1
