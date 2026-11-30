from typing import Annotated, Literal

from pydantic import EmailStr, Field, StringConstraints, field_validator, model_validator

from app.schemas.admin import UserRead
from app.schemas.common import StrictModel

MobileUsername = Annotated[
    str,
    StringConstraints(min_length=10, max_length=10, pattern=r"^[0-9]{10}$", strip_whitespace=True),
]


class LoginRequest(StrictModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class RegisterRequest(StrictModel):
    """Citizen self-registration. Role is always PUBLIC and cannot be supplied by the client."""

    username: MobileUsername = Field(description="Citizen mobile number used as the login username")
    password: str = Field(min_length=8, max_length=128)
    full_name: str = Field(min_length=2, max_length=200)
    first_name: str = Field(min_length=1, max_length=100)
    middle_name: str | None = Field(None, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    phone_number: MobileUsername
    email: EmailStr | None = None
    address: str | None = Field(None, max_length=500)

    @field_validator("full_name")
    @classmethod
    def _trim_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("full_name must be at least 2 characters")
        return cleaned

    @model_validator(mode="after")
    def _mobile_fields_match(self):
        if self.username != self.phone_number:
            raise ValueError("username and phone_number must contain the same mobile number")
        return self


class RefreshRequest(StrictModel):
    refresh_token: str = Field(min_length=10, max_length=256)


class TokenResponse(StrictModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = Field(description="Access token lifetime in seconds")


class MfaChallengeResponse(StrictModel):
    """Login answer when the account has MFA enabled. No access or refresh token is issued yet."""

    mfa_required: Literal[True] = True
    challenge_token: str = Field(
        description="Opaque, single-use, short-lived. Only accepted by POST /auth/mfa/verify-login; never a bearer token"
    )
    message: str = "MFA verification required."
    challenge_expires_in: int = Field(description="Seconds until the challenge expires")


class MfaSetupRequiredResponse(StrictModel):
    """
    Login answer for staff whose role requires MFA but who have not set it up. No session exists yet. The
    setup token is a limited bearer token: it works only on POST /auth/mfa/enroll and POST /auth/mfa/confirm.
    """

    mfa_setup_required: Literal[True] = True
    setup_token: str = Field(description="Send as `Authorization: Bearer` to /auth/mfa/enroll and /auth/mfa/confirm only")
    message: str = "MFA setup required."
    setup_token_expires_in: int = Field(description="Seconds until the setup token expires")


class MfaVerifyLoginRequest(StrictModel):
    challenge_token: str = Field(min_length=1, max_length=256)
    mfa_code: str | None = Field(
        None, pattern=r"^[0-9]{6}$", description="Current 6-digit code from the authenticator app"
    )
    recovery_code: str | None = Field(
        None,
        min_length=10,
        max_length=16,
        description="One of the single-use recovery codes from MFA setup, e.g. ABCDE-FGH23. Use instead of mfa_code.",
    )

    @model_validator(mode="after")
    def _exactly_one_code(self):
        if (self.mfa_code is None) == (self.recovery_code is None):
            raise ValueError("send exactly one of mfa_code or recovery_code")
        return self


class ChangePasswordRequest(StrictModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=1, max_length=128)


class MeResponse(UserRead):
    permissions: list[str]
    mfa_recovery_codes_remaining: int | None = Field(
        None,
        description=(
            "Unused recovery codes left. Null when MFA is off; 0 means MFA is on but no backup codes remain, "
            "so the user should generate new ones."
        ),
    )


class MfaEnrollResponse(StrictModel):
    secret: str = Field(min_length=16, max_length=64)
    otpauth_uri: str = Field(description="Render this as a QR code for an authenticator app.")
    digits: int = 6
    period_seconds: int = 30


class MfaConfirmRequest(StrictModel):
    code: str = Field(pattern=r"^[0-9]{6}$")


class MfaConfirmResponse(StrictModel):
    recovery_codes: list[str] = Field(
        description="Single-use backup codes. Shown this once and never again; the user must store them."
    )
    access_token: str | None = Field(
        None, description="Only when called with the limited setup token: the user is signed in as if login finished"
    )
    refresh_token: str | None = None
    token_type: str | None = None
    expires_in: int | None = None


class MfaRecoveryCodesResponse(StrictModel):
    recovery_codes: list[str] = Field(
        description="The new single-use backup codes. Shown this once; every previous code stops working."
    )


class MfaRegenerateRecoveryCodesRequest(StrictModel):
    code: str = Field(pattern=r"^[0-9]{6}$", description="Current authenticator code. A recovery code is not accepted.")


class MfaDisableRequest(StrictModel):
    password: str = Field(min_length=1, max_length=128)
    code: str | None = Field(None, pattern=r"^[0-9]{6}$", description="Current authenticator code")
    recovery_code: str | None = Field(None, min_length=10, max_length=16)

    @model_validator(mode="after")
    def _exactly_one_code(self):
        if (self.code is None) == (self.recovery_code is None):
            raise ValueError("send exactly one of code or recovery_code")
        return self


class ForgotPasswordRequest(StrictModel):
    identifier: str = Field(
        min_length=3, max_length=320, description="Username, email address, or mobile number on the account"
    )
    channel: Literal["EMAIL", "SMS"] | None = Field(
        None,
        description=(
            "Where to send the code. Omit to use the one matching the identifier: an email address gets email, a "
            "mobile number gets SMS, and a username gets email, or SMS when the account has no email."
        ),
    )


class ForgotPasswordResponse(StrictModel):
    message: str = Field(
        description="Always the same text, whether or not an account matched, so accounts cannot be discovered"
    )
    code_length: int = Field(description="Digits in the code the user will receive")
    expires_in_minutes: int = Field(description="How long the code stays valid")


class ResetPasswordRequest(StrictModel):
    identifier: str = Field(
        min_length=3, max_length=320, description="The same username, email, or mobile number used to request the code"
    )
    code: str = Field(pattern=r"^[0-9]{6,12}$", description="The one-time code from the email or SMS")
    new_password: str = Field(min_length=1, max_length=128)
