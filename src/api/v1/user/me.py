"""Профиль текущего пользователя (/api/v1/user/me)."""

from __future__ import annotations

import valkey.asyncio as valkey
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.auth import UserMngr, get_acc_mngr, get_current_acc, get_token_svc
from dependencies.db import get_db_session
from dependencies.mail import VerifySvc, get_verify_svc
from dependencies.media import get_media_mngr
from dependencies.password import METHOD_DISABLED, resolve_reset_method
from dependencies.rbac import require_perm
from dependencies.sec import make_secbox
from dependencies.settings import SystemSettingsMngr, get_settings_mngr
from dependencies.valkey import get_valkey_client
from enums import BaseRole
from models.account_email_history import AccountEmailHistoryMngr
from models.banned_email_domains import BannedEmailDomainsMngr
from models.system_media import SystemMediaMngr
from models.user import UserModel
from models.user_oauth import UserOauthMngr
from services.email_domains import ensure_email_domain_allowed
from schemas.auth import Account, AvatarSet, MePatch, PasswordChange, _media_url
from schemas.user import UserReferralItem
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload
from security.sec.pwd import hash_pass_async, verify_pass_async
from services.account import account_response, release_old_avatar
from services.auth import TokenSvc
from services.twofa import TotpSvc
from utils.datetime_utils import utc_now

router = APIRouter()


def _email_confirmed_by_oauth(
    email: str | None, oauth_emails: list[str | None]
) -> bool:
    """Подтверждён ли ``email`` какой-либо уже привязанной OAuth-учёткой.

    Сравнение регистронезависимое (email по стандарту принято сравнивать без
    учёта регистра домена/локальной части на практике большинства провайдеров).

    :arg email: новый email, который пытаются установить.
    :arg oauth_emails: email'ы, вернувшиеся от привязанных OAuth-провайдеров.
    :return: ``True``, если хотя бы одна привязка подтверждает этот email.
    """
    if not email:
        return False
    return any(e and e.lower() == email.lower() for e in oauth_emails)


@router.get(
    "/me",
    response_model=Account,
    summary="Current user profile",
    dependencies=[Depends(require_perm("user.profile.read"))],
)
async def me(
    acc: UserModel = Depends(get_current_acc),
    session: AsyncSession = Depends(get_db_session),
) -> Account:
    """Вернуть данные текущего аккаунта по access-токену."""
    return await account_response(acc, session)


@router.get(
    "/me/referrals",
    response_model=list[UserReferralItem],
    summary="List users referred by current account",
    dependencies=[Depends(require_perm("user.profile.read"))],
)
async def my_referrals(
    acc: UserModel = Depends(get_current_acc),
    session: AsyncSession = Depends(get_db_session),
) -> list[UserReferralItem]:
    """Список пользователей, зарегистрированных по реферальному коду текущего пользователя."""
    stmt = (
        select(UserModel)
        .options(joinedload(UserModel.avatar_media))
        .where(UserModel.referred_by == acc.id)
        .order_by(UserModel.created_at.desc())
    )
    users = (await session.scalars(stmt)).unique().all()
    return [
        UserReferralItem(
            id=u.id,
            login=u.login,
            created_at=u.created_at,
            avatar_url=_media_url(u.avatar_media.token if u.avatar_media else None),
        )
        for u in users
    ]


async def _assert_email_change_allowed(
    request: Request, body: MePatch, acc: UserModel
) -> None:
    if acc.has_pass:
        if not body.current_password or not await verify_pass_async(
            acc.pass_hash, body.current_password
        ):
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED, "invalid current password"
            )
    if acc.totp_enabled:
        if not body.totp_code or not await TotpSvc(
            make_secbox(request.app.state.settings)
        ).verify_any_async(acc, body.totp_code, request.app.state.valkey):
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED, "invalid 2FA code"
            )
    if not acc.has_pass and not acc.totp_enabled:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "set a password or enable 2FA before changing email",
        )


@router.patch(
    "/me",
    response_model=Account,
    summary="Update own login/email",
    description=(
        "Partial update, only send changed fields. Changing `email` to a "
        "value not confirmed by any linked OAuth account resets verification."
    ),
    dependencies=[Depends(require_perm("user.profile.edit"))],
)
async def patch_me(
    request: Request,
    body: MePatch,
    acc: UserModel = Depends(get_current_acc),
    mngr: UserMngr = Depends(get_acc_mngr),
    verify: VerifySvc = Depends(get_verify_svc),
    settings: SystemSettingsMngr = Depends(get_settings_mngr),
) -> Account:
    data = body.model_dump(exclude_unset=True)
    oauth_mngr = UserOauthMngr(mngr.s)

    if "email" in data and data["email"] != acc.email:
        new_email = data["email"]
        # Освобождаем соединение до Argon2/2FA проверки.
        await mngr.s.commit()
        await _assert_email_change_allowed(request, body, acc)
        if new_email:
            await ensure_email_domain_allowed(
                BannedEmailDomainsMngr(mngr.s),
                settings,
                new_email,
                detail="email domain is not allowed",
            )
            clash = await mngr.by_email(new_email)
            if clash is not None and clash.id != acc.id:
                raise HTTPException(status.HTTP_409_CONFLICT, "email already taken")
            if not verify.sender.configured:
                raise HTTPException(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "email sending is not configured; cannot verify a new email",
                )
        conns = await oauth_mngr.list_for_account(acc.id)
        confirmed = _email_confirmed_by_oauth(new_email, [c.email for c in conns])
        acc.email = new_email
        now = utc_now()
        acc.email_verified_at = now if confirmed else None
        acc.last_security_change_at = now
        await AccountEmailHistoryMngr(mngr.s).record_email(
            acc.id,
            new_email,
            verified_at=acc.email_verified_at,
            source="profile_change",
        )
        is_admin_or_owner = bool(
            acc.role
            and (
                acc.role.key in (BaseRole.OWNER, BaseRole.ADMIN)
                or (acc.role.perms and any(p.startswith("admin.") for p in acc.role.perms))
            )
        )
        if not confirmed and not is_admin_or_owner:
            # Новый email никем не подтверждён — обычный аккаунт снова неверифицирован.
            # Роли владельца и администраторов никогда не сбрасываются до guest.
            await mngr.set_role_key(acc, BaseRole.GUEST)
        if new_email and not confirmed:
            await verify.request_email(acc, force=True)

    if "login" in data and data["login"] != acc.login:
        clash = await mngr.by_login(data["login"])
        if clash is not None and clash.id != acc.id:
            raise HTTPException(status.HTTP_409_CONFLICT, "login already taken")
        acc.login = data["login"]

    try:
        await mngr.s.commit()
    except IntegrityError:
        await mngr.s.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "login or email already taken")
    return await account_response(acc, mngr.s)


@router.post(
    "/me/password",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Change password",
    description=(
        "Requires `current_password` if a password is already set; not "
        "needed for an OAuth-only account setting a password for the first "
        "time. Blocked if `password.reset.method` is set to `disabled`."
    ),
    dependencies=[Depends(require_perm("user.profile.edit"))],
)
async def change_password(
    body: PasswordChange,
    request: Request = None,  # type: ignore[assignment]
    acc: UserModel = Depends(get_current_acc),
    mngr: UserMngr = Depends(get_acc_mngr),
    settings: SystemSettingsMngr = Depends(get_settings_mngr),
    tokens: TokenSvc = Depends(get_token_svc),
) -> None:
    if await resolve_reset_method(settings) == METHOD_DISABLED:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "password change is disabled")
    await mngr.s.commit()
    if acc.has_pass:
        if not body.current_password or not await verify_pass_async(
            acc.pass_hash, body.current_password
        ):
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED, "invalid current password"
            )
    acc.pass_hash = await hash_pass_async(body.new_password)
    acc.last_security_change_at = utc_now()
    await mngr.s.commit()
    # Смена пароля обрывает чужие сессии, но сохраняет текущую активной
    current_sid = getattr(getattr(request, "state", None), "auth_session_id", None)
    if current_sid:
        await tokens.revoke_all_sessions(acc.id, except_session_id=current_sid)
    else:
        await tokens.revoke_all_sessions(acc.id)


@router.put(
    "/me/avatar",
    response_model=Account,
    summary="Set or clear avatar",
    description=(
        "Sets avatar by `media_id` of an already uploaded media (see "
        "mediaworker); the media must belong to the current account. "
        "`media_id: null` removes the avatar. The previous avatar file is "
        "deleted if no longer referenced elsewhere."
    ),
    dependencies=[Depends(require_perm("user.profile.edit"))],
)
async def set_avatar(
    request: Request,
    body: AvatarSet,
    acc: UserModel = Depends(get_current_acc),
    mngr: UserMngr = Depends(get_acc_mngr),
    media: SystemMediaMngr = Depends(get_media_mngr),
    vk: valkey.Valkey = Depends(get_valkey_client),
) -> Account:
    if body.media_id is not None:
        m = await media.by_id(body.media_id)
        # Same 404 for "not found" and "belongs to another account" — a
        # distinct 403 would let callers enumerate existing media ids.
        # Ownership must be strict `owner_id == acc.id`: `owner_id is None`
        # is "nobody's", not "anybody's" — it must not be claimable by any
        # authenticated user.
        if m is None or m.owner_id != acc.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "media not found")
        # Аватар обязан быть картинкой — иначе видео/аудио, загруженное по
        # ошибке (или намеренно с обходом клиентского accept=image/*), молча
        # "устанавливается", но никогда не отрендерится как <img>.
        if m.kind != "image":
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "avatar must be an image, not " + m.kind
            )
        # Подтверждено в срок — снимаем дедлайн авто-удаления кандидата.
        await media.confirm(m)
        from services.scheduler_outbox import cancel_media_expire

        await cancel_media_expire(mngr.s, m.id)

    old_media_id = acc.avatar_media_id
    acc.avatar_media_id = body.media_id
    await mngr.s.commit()
    await mngr.s.refresh(acc)

    if old_media_id is not None and old_media_id != body.media_id:
        old = await media.by_id(old_media_id)
        if old is not None:
            await release_old_avatar(
                request, vk, media, old, exclude_account_id=acc.id
            )
        await mngr.s.commit()

    return await account_response(acc, mngr.s)


__all__ = ["router"]
