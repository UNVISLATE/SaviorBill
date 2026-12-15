"""Гейт второго фактора для админских роутов."""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request, status

from dependencies.auth import get_current_acc
from dependencies.settings import SystemSettingsMngr, get_settings_mngr
from models.user import UserModel

#: Код в ответе, по которому UI понимает, что нужно показать настройку 2FA.
TOTP_SETUP_REQUIRED = "totp_setup_required"

_EXEMPT_SUFFIXES = ("/admin/me",)


async def require_2fa(
    request: Request,
    acc: UserModel = Depends(get_current_acc),
    settings: SystemSettingsMngr = Depends(get_settings_mngr),
) -> UserModel:
    """Не пускать админа без включённой 2FA, если она обязательна."""
    is_owner = acc.role is not None and acc.role.key == "owner"
    if not is_owner and not (acc.role and acc.role.admin_login_allowed):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "your role is not allowed to log into the admin panel",
        )
    if request.url.path.endswith(_EXEMPT_SUFFIXES):
        return acc
    required = await settings.get_bool("auth.2fa.required_for_admin", False)
    if acc.totp_enabled:
        return acc
    # App token не может пройти интерактивный TOTP, поэтому при обязательной
    # 2FA он не даёт обход админского гейта (как и аккаунт без 2FA).
    if not required:
        return acc
    raise HTTPException(
        status.HTTP_403_FORBIDDEN,
        detail=TOTP_SETUP_REQUIRED,
    )


__all__ = ["TOTP_SETUP_REQUIRED", "require_2fa"]
