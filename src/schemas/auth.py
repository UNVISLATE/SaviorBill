"""Pydantic-контракты слоя авторизации."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from schemas.types import NormEmail, OptNormEmail


def _media_url(token: str | None) -> str | None:
    """Относительный URL медиа (см. ``schemas.media``)."""
    return f"/api/media/{token}" if token else None


class Reg(BaseModel):
    """Local account registration."""

    login: str = Field(
        min_length=3,
        max_length=64,
        pattern=r"^[a-zA-Zа-яА-ЯёЁ0-9_.-]+$",
        description="Login (3–64 chars: latin, cyrillic, digits, _, ., -)",
    )
    password: str = Field(
        min_length=8, max_length=128, description="Password (8–128 chars)"
    )
    email: OptNormEmail = Field(
        default=None, max_length=255, description="Email (optional)"
    )
    ref_code: str | None = Field(
        default=None,
        max_length=16,
        description="Referrer code (optional)",
    )


class Login(BaseModel):
    """Login by username or email."""

    login: str = Field(
        min_length=3,
        max_length=64,
        description="Login or email",
    )
    password: str = Field(min_length=1, max_length=128, description="Password")
    totp: str | None = Field(
        default=None,
        max_length=32,
        description="Authenticator code or a recovery code; required if the "
        "account has two-factor enabled",
    )


class TwoFAStatus(BaseModel):
    """Two-factor state of the current account."""

    enabled: bool
    #: Роль обязана включить 2FA (auth.2fa.required_for_admin).
    required: bool
    recovery_codes_left: int
    email_configured: bool = False


class TwoFASetup(BaseModel):
    """Freshly issued TOTP secret (not active until confirmed)."""

    secret: str
    otpauth_url: str


class TwoFAConfirm(BaseModel):
    """Confirm two-factor setup."""

    code: str = Field(min_length=6, max_length=32, description="Authenticator code")


class TwoFAEnabled(BaseModel):
    """Recovery codes, shown exactly once."""

    recovery_codes: list[str]


class TwoFADisable(BaseModel):
    """Disable two-factor (requires TOTP or recovery code)."""

    code: str = Field(
        ...,
        min_length=4,
        max_length=32,
        description="Authenticator or recovery code",
    )


class TwoFAEmailResetConfirm(BaseModel):
    """Confirm 2FA reset via emailed one-time code."""

    code: str = Field(..., min_length=4, max_length=32)


class Refresh(BaseModel):
    """Refresh token pair."""

    refresh_token: str | None = Field(default=None, description="Refresh token")


class TokenPair(BaseModel):
    """Issued token pair."""

    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int  # TTL access-токена, секунды
    is_active: bool = True  # False = аккаунт забанен (роль banned/RBAC урезан)


class PassResetRequest(BaseModel):
    """Password reset request."""

    email: NormEmail = Field(max_length=255, description="Account email")


class PassResetConfirm(BaseModel):
    """Confirm password reset."""

    email: str | None = Field(
        default=None,
        max_length=255,
        description="Account email; required for code mode, optional for a token link",
    )
    code: str = Field(
        min_length=6,
        max_length=64,
        description="Reset code (digits) or token from the email, depending on "
        "the `password.reset.method` setting",
    )
    password: str = Field(
        min_length=8,
        max_length=128,
        description="New password (8–128 chars)",
    )


class EmailVerifyConfirm(BaseModel):
    """Confirm email by code."""

    code: str = Field(
        min_length=4,
        max_length=10,
        description=("Email code (`mail.code_digits`, default 6)"),
    )


class Account(BaseModel):
    """Current account profile."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    login: str
    email: str | None = None
    is_active: bool
    is_verified: bool
    role: str | None = None
    role_id: int | None = None
    ref_code: str | None = None
    created_at: datetime
    updated_at: datetime
    last_login: datetime | None = None
    balance: Decimal
    bonus_balance: Decimal
    referral_bonus_earned: Decimal = Decimal("0")
    avatar_media_id: int | None = None
    avatar_url: str | None = None
    referred_by_login: str | None = Field(
        default=None,
        description="Login of the account that referred this user, if any",
    )
    referral_count: int = Field(
        default=0, description="How many accounts this user has referred"
    )
    oauth_providers: list[str] = Field(
        default_factory=list,
        description="Linked OAuth provider slugs",
    )
    totp_enabled: bool = Field(
        default=False,
        description="Whether 2FA (TOTP) is enabled for this account",
    )
    has_pass: bool = Field(
        default=False,
        description="Whether the account has a password set",
    )

    @classmethod
    def from_account(
        cls,
        acc,
        *,
        oauth_providers: list[str] | None = None,
        referred_by_login: str | None = None,
        referral_count: int = 0,
    ) -> "Account":  # noqa: ANN001 — models.UserModel
        """Собрать DTO из ORM-аккаунта (роль — по имени).

        :arg acc: ORM-аккаунт (``avatar_media`` должен быть подгружен — это
            обеспечивает ``lazy="joined"`` на модели, доп. запрос не нужен).
        :arg oauth_providers: slugs привязанных провайдеров (передаются
            отдельно — требуют отдельного запроса к ``oauth_conns``, схема
            их сама не запрашивает).
        :arg referred_by_login: логин пригласившего (``acc.referred_by`` —
            только id, отдельный lookup — см. ``services/account.py::account_response``).
        :arg referral_count: сколько аккаунтов пригласил этот пользователь
            (отдельный COUNT-запрос — см. ``services/account.py::account_response``).
        """
        return cls(
            id=acc.id,
            login=acc.login,
            email=acc.email,
            is_active=acc.is_active,
            is_verified=acc.is_verified,
            role=acc.role.name if acc.role else None,
            role_id=getattr(acc, "role_id", None),
            ref_code=acc.ref_code,
            created_at=acc.created_at,
            updated_at=acc.updated_at,
            last_login=acc.last_login,
            balance=acc.balance,
            bonus_balance=acc.bonus_balance,
            referral_bonus_earned=getattr(acc, "referral_bonus_earned", Decimal("0")),
            avatar_media_id=acc.avatar_media_id,
            avatar_url=_media_url(acc.avatar_media.token if acc.avatar_media else None),
            referred_by_login=referred_by_login,
            referral_count=referral_count,
            oauth_providers=list(oauth_providers or []),
            totp_enabled=bool(getattr(acc, "totp_enabled", False)),
            has_pass=bool(getattr(acc, "has_pass", False)),
        )


class MePatch(BaseModel):
    """Update current account."""

    login: str | None = Field(
        default=None,
        min_length=3,
        max_length=64,
        pattern=r"^[a-zA-Zа-яА-ЯёЁ0-9_.-]+$",
        description="New login (optional)",
    )
    email: OptNormEmail = Field(
        default=None,
        max_length=255,
        description="New email; may reset verification",
    )
    current_password: str | None = Field(
        default=None,
        max_length=128,
        description="Current password (required for email change if set)",
    )
    totp_code: str | None = Field(
        default=None,
        max_length=16,
        description="Current TOTP code (required for email change if 2FA enabled)",
    )


class PasswordChange(BaseModel):
    """Change password."""

    current_password: str | None = Field(
        default=None,
        max_length=128,
        description="Current password (required if set)",
    )
    new_password: str = Field(
        min_length=8, max_length=128, description="New password (8–128 chars)"
    )


class AvatarSet(BaseModel):
    """Set avatar."""

    media_id: int | None = Field(description=("Uploaded media ID; null removes avatar"))


class AdminMe(BaseModel):
    """Current admin profile."""

    id: int
    login: str
    email: str | None = None
    role: str | None = None
    perms: dict

    @classmethod
    def from_account(cls, acc) -> "AdminMe":  # noqa: ANN001 — models.UserModel
        """Собрать DTO из ORM-аккаунта с деревом прав его роли."""
        return cls(
            id=acc.id,
            login=acc.login,
            email=acc.email,
            role=acc.role.name if acc.role else None,
            perms=(acc.role.perms if acc.role else {}) or {},
        )


__all__ = [
    "Reg",
    "Login",
    "Refresh",
    "TokenPair",
    "PassResetRequest",
    "PassResetConfirm",
    "EmailVerifyConfirm",
    "Account",
    "MePatch",
    "PasswordChange",
    "AvatarSet",
    "AdminMe",
]
