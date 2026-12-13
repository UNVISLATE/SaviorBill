"""Админ: пользователи, их услуги, платежи и OAuth-привязки."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import valkey.asyncio as valkey
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies.db import get_db_session
from dependencies.auth import get_token_svc
from dependencies.media import get_media_mngr
from dependencies.rbac import require_perm
from dependencies.sec import make_secbox
from security.owner_guard import (
    assert_account_deletable,
    assert_can_modify_account,
    assert_can_reset_twofa,
    assert_role_assignable,
)
from security.rbac import has_perm, reg_perm
from dependencies.valkey import get_valkey_client
from models.account_email_history import AccountEmailHistoryMngr
from models.app_tokens import AppTokensMngr
from models.promo_codes import PromoCodesModel
from models.promo_use import PromoUseModel
from models.roles import Role
from models.system_media import SystemMediaMngr
from models.user import UserModel, UserMngr
from models.user_oauth import UserOauthModel, UserOauthMngr
from models.user_payments import UserPaymentsModel
from models.user_services import UserServicesModel
from schemas.auth import Account, AvatarSet, _media_url
from schemas.orders import OrderAdmin
from schemas.page import Page
from schemas.payments import PaymentAdmin
from schemas.promo import PromoUse
from schemas.user import (
    BalanceAdjust,
    OAuthConnAdmin,
    RegistrationsByDay,
    SessionOut,
    User,
    UserCreateAdmin,
    UserDetail,
    UserPatch,
    UserReferralItem,
    UserStats,
)
from services.account import account_response, lock_account, release_old_avatar
from services.audit import audit
from services.auth import TokenSvc
from services.payment_capabilities import check_available_by_provider
from security.sec.pwd import hash_pass_async
from utils.datetime_utils import utc_now
from utils.pagination import (
    PageParams,
    apply_sort,
    page_params,
    paginate,
    paginate_search,
    q_param,
    sort_param,
)

router = APIRouter()

reg_perm("admin.user.role.edit")  # проверяется вручную внутри edit_user
reg_perm("admin.user.balance.edit")  # проверяется вручную в edit_user и /balance

_SORT_FIELDS = {"id", "login", "email", "created_at", "last_login", "role_id", "balance"}


async def _get_user(session: AsyncSession, user_id: int) -> UserModel:
    """Загрузить аккаунт или вернуть 404.

    :arg session: сессия БД; :arg user_id: id аккаунта.
    :return: модель аккаунта.
    """
    acc = await session.get(UserModel, user_id)
    if acc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
    return acc


def _can_edit_roles(request: Request, caller: UserModel) -> bool:
    app_token = getattr(request.state, "app_token", None)
    if app_token is not None:
        return has_perm(app_token.perms_tree, "admin.user.role.edit")
    caller_perms = caller.role.perms if caller.role else None
    return bool(caller.role and caller.role.key == "owner") or has_perm(
        caller_perms, "admin.user.role.edit"
    )


@router.get(
    "",
    response_model=Page[User],
    dependencies=[Depends(require_perm("users.read"))],
    summary="Users",
    description="Paginated user list. `q` searches login/email (falls back to "
    "fuzzy matching if nothing is found); `sort` accepts "
    f"{'/'.join(sorted(_SORT_FIELDS))} (prefix with '-' for descending).",
)
async def list_users(
    pp: PageParams = Depends(page_params),
    q: str | None = Depends(q_param),
    sort: str | None = Depends(sort_param),
    session: AsyncSession = Depends(get_db_session),
) -> Page[User]:
    """Постраничный список аккаунтов."""
    stmt = apply_sort(select(UserModel), UserModel, sort, _SORT_FIELDS)
    if sort is None:
        stmt = stmt.order_by(UserModel.id)
    items, total, has_more = await paginate_search(
        session,
        stmt,
        UserModel,
        User.from_model,
        limit=pp.limit,
        offset=pp.offset,
        q=q,
        search_fields=("login", "email"),
        fuzzy_fields=("login", "email"),
    )
    return Page(
        items=items, total=total, limit=pp.limit, offset=pp.offset, has_more=has_more
    )


@router.get(
    "/stats",
    response_model=UserStats,
    dependencies=[Depends(require_perm("users.read"))],
    summary="User registration stats",
    description="Total users + registrations bucketed by common periods; "
    "pass both `from_`/`to` for an additional custom-range count.",
)
async def user_stats(
    from_: datetime | None = None,
    to: datetime | None = None,
    session: AsyncSession = Depends(get_db_session),
) -> UserStats:
    async def _count(since: datetime | None) -> int:
        stmt = select(func.count()).select_from(UserModel)
        if since is not None:
            stmt = stmt.where(UserModel.created_at >= since)
        return int(await session.scalar(stmt) or 0)

    now = utc_now()
    custom = None
    if from_ is not None and to is not None:
        custom = int(
            await session.scalar(
                select(func.count())
                .select_from(UserModel)
                .where(UserModel.created_at >= from_, UserModel.created_at <= to)
            )
            or 0
        )
    return UserStats(
        total=await _count(None),
        registered_all_time=await _count(None),
        registered_1d=await _count(now - timedelta(days=1)),
        registered_7d=await _count(now - timedelta(days=7)),
        registered_30d=await _count(now - timedelta(days=30)),
        registered_90d=await _count(now - timedelta(days=90)),
        registered_custom=custom,
    )


@router.get(
    "/stats/by-day",
    response_model=list[RegistrationsByDay],
    dependencies=[Depends(require_perm("users.read"))],
    summary="Registrations per day",
    description="Daily registration counts for the last `days` days (default 30, "
    "max 365), oldest first — feeds the chart on the users stats card.",
)
async def user_stats_by_day(
    days: int = 30,
    session: AsyncSession = Depends(get_db_session),
) -> list[RegistrationsByDay]:
    days = max(1, min(days, 365))
    since = utc_now() - timedelta(days=days - 1)
    day_col = func.date(UserModel.created_at)
    rows = (
        await session.execute(
            select(day_col.label("day"), func.count().label("count"))
            .where(UserModel.created_at >= since)
            .group_by(day_col)
            .order_by(day_col)
        )
    ).all()
    by_day = {str(r.day): int(r.count) for r in rows}
    now = utc_now()
    series = []
    for i in range(days):
        d = (now - timedelta(days=days - 1 - i)).date().isoformat()
        series.append(RegistrationsByDay(day=d, count=by_day.get(d, 0)))
    return series


@router.post(
    "",
    response_model=User,
    status_code=status.HTTP_201_CREATED,
    summary="Create user",
    description="Creates a user account with the given role (defaults to "
    "'user' if omitted). The owner role can never be assigned this way.",
)
async def create_user(
    request: Request,
    body: UserCreateAdmin,
    session: AsyncSession = Depends(get_db_session),
    caller: UserModel = Depends(require_perm("admin.user.create")),
) -> User:
    mngr = UserMngr(session)
    if await mngr.by_login(body.login) or (
        body.email and await mngr.by_email(body.email)
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, "account already exists")

    role = None
    role_key = "user"
    if body.role_id is not None:
        if not _can_edit_roles(request, caller):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "insufficient permissions: admin.user.role.edit",
            )
        role = await session.get(Role, body.role_id)
        if role is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "unknown role_id")
        assert_role_assignable(role)
        role_key = role.key or "user"

    acc = await mngr.create(
        body.login,
        await hash_pass_async(body.password),
        body.email,
        role_key=role_key,
    )
    if role is not None and role.key is None:
        # Custom-роль без стабильного key: нельзя искать её по key=NULL.
        acc.role_id = role.id
        acc.role = role
        await session.flush()
    if body.avatar_media_id is not None:
        media = await SystemMediaMngr(session).by_id(body.avatar_media_id)
        if media is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "avatar_media_id not found")
        acc.avatar_media_id = body.avatar_media_id
    await audit(
        session,
        action="user.create",
        actor_id=caller.id,
        actor_role=caller.role.name if caller.role else None,
        target_type="user",
        target_id=str(acc.id),
        meta={"login": acc.login},
    )
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Account with this login or email already exists",
        )
    return User.from_model(acc)


@router.get(
    "/{user_id}",
    response_model=UserDetail,
    dependencies=[Depends(require_perm("users.read"))],
    summary="User details",
    description="Profile, role, OAuth links, and usage counters.",
)
async def user_detail(
    user_id: int, session: AsyncSession = Depends(get_db_session)
) -> UserDetail:
    """Полная карточка пользователя со связанными агрегатами."""
    acc = await _get_user(session, user_id)
    conns = await UserOauthMngr(session).list_for_account(user_id)
    services_count = await session.scalar(
        select(func.count())
        .select_from(UserServicesModel)
        .where(UserServicesModel.account_id == user_id)
    )
    payments_count = await session.scalar(
        select(func.count())
        .select_from(UserPaymentsModel)
        .where(UserPaymentsModel.account_id == user_id)
    )
    return UserDetail.from_model(
        acc, conns, int(services_count or 0), int(payments_count or 0)
    )


@router.get(
    "/{user_id}/profile",
    response_model=Account,
    dependencies=[Depends(require_perm("users.read"))],
    summary="User profile (admin view)",
    description=(
        "Тот же формат, что и `GET /v1/user/me`, но для произвольного "
        "аккаунта — источник данных вкладки 'Профиль' в админском Drawer при "
        "просмотре чужого профиля."
    ),
)
async def user_profile_admin(
    user_id: int, session: AsyncSession = Depends(get_db_session)
) -> Account:
    acc = await _get_user(session, user_id)
    return await account_response(acc, session)


@router.get(
    "/{user_id}/referrals",
    response_model=list[UserReferralItem],
    dependencies=[Depends(require_perm("users.read"))],
    summary="User referrals list",
)
async def user_referrals_admin(
    user_id: int,
    session: AsyncSession = Depends(get_db_session),
) -> list[UserReferralItem]:
    """Список пользователей, зарегистрированных по реферальному коду указанного пользователя."""
    acc = await _get_user(session, user_id)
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


@router.patch(
    "/{user_id}",
    response_model=User,
    summary="Update user",
    description="Update the provided user fields. Changing `role_id` "
    "additionally requires `admin.user.role.edit`.",
)
async def edit_user(
    request: Request,
    user_id: int,
    body: UserPatch,
    session: AsyncSession = Depends(get_db_session),
    tokens: TokenSvc = Depends(get_token_svc),
    caller: UserModel = Depends(require_perm("admin.user.edit")),
) -> User:
    """Частично обновить аккаунт.

    :arg user_id: id аккаунта; :arg body: изменяемые поля (все опциональны).
    :return: обновлённый аккаунт.
    """
    acc = await _get_user(session, user_id)
    # До разбора отдельных полей: защищённый аккаунт правит только он сам —
    # иначе любое новое поле UserPatch обошло бы точечные проверки ниже.
    assert_can_modify_account(caller, acc)
    data = body.model_dump(exclude_unset=True)
    if "role_id" in data and data["role_id"] is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "role_id cannot be null; assign a concrete role",
        )
    is_active_req = data.pop("is_active", None)
    is_active_changed = is_active_req is not None and is_active_req != acc.is_active
    role_changed = "role_id" in data and data["role_id"] != acc.role_id
    if is_active_req is not None and not role_changed:
        target_role_key = "banned" if not is_active_req else (
            "user" if (acc.role and acc.role.key == "banned") else None
        )
        if target_role_key is not None:
            target_role = await session.scalar(
                select(Role).where(Role.key == target_role_key)
            )
            if target_role is None:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"System role '{target_role_key}' not found",
                )
            acc.role_id = target_role.id
            acc.role = target_role
    if role_changed:
        app_token = getattr(request.state, "app_token", None)
        if app_token is not None:
            allowed_role_edit = has_perm(app_token.perms_tree, "admin.user.role.edit")
        else:
            caller_perms = caller.role.perms if caller.role else None
            allowed_role_edit = bool(caller.role and caller.role.key == "owner") or has_perm(
                caller_perms, "admin.user.role.edit"
            )
        if not allowed_role_edit:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "insufficient permissions: admin.user.role.edit",
            )
        new_role = await session.get(Role, data["role_id"]) if data["role_id"] else None
        if data.get("role_id") is not None and new_role is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Role not found")
        assert_role_assignable(new_role)
    if "email" in data and data["email"] and data["email"] != acc.email:
        existing = await UserMngr(session).by_email(data["email"])
        if existing and existing.id != acc.id:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Email is already taken by another user",
            )
        from utils.datetime_utils import utc_now

        acc.email_verified_at = None
        acc.last_security_change_at = utc_now()
        await AccountEmailHistoryMngr(session).record_email(
            acc.id, data["email"], source="admin_edit"
        )
    if "balance" in data or "bonus_balance" in data:
        app_token = getattr(request.state, "app_token", None)
        if app_token is not None:
            allowed_balance_edit = has_perm(app_token.perms_tree, "admin.user.balance.edit")
        else:
            caller_perms = caller.role.perms if caller.role else None
            allowed_balance_edit = bool(caller.role and caller.role.key == "owner") or has_perm(
                caller_perms, "admin.user.balance.edit"
            )
        if not allowed_balance_edit:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "insufficient permissions: admin.user.balance.edit",
            )
        acc = await lock_account(session, user_id) or acc
    for field, value in data.items():
        setattr(acc, field, value)
    await audit(
        session,
        action="admin.user.edit",
        actor_id=caller.id,
        actor_role=caller.role.name if caller.role else None,
        target_type="user",
        target_id=str(acc.id),
        ip=request.client.host if request.client else None,
        meta={
            "fields": sorted(
                [*data.keys(), *(["is_active"] if is_active_req is not None else [])]
            )
        },
    )
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "User with this login or email already exists",
        )
    if role_changed or (is_active_changed and not acc.is_active):
        # Роль сменена или аккаунт заблокирован — обрываем сессии и app-токены.
        await tokens.revoke_all_sessions(acc.id)
        await AppTokensMngr(session).revoke_all_for_account(acc.id, caller.id)
        await session.commit()
    return User.from_model(acc)


@router.delete(
    "/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete user",
    description="Permanently deletes the account (related services/payments/"
    "OAuth links/promo uses cascade). The owner account can never be deleted, "
    "even by another owner. Requires `admin.user.delete`.",
)
async def delete_user(
    request: Request,
    user_id: int,
    session: AsyncSession = Depends(get_db_session),
    caller: UserModel = Depends(require_perm("admin.user.delete")),
) -> None:
    acc = await _get_user(session, user_id)
    assert_can_modify_account(caller, acc)
    assert_account_deletable(acc)
    login = acc.login
    await audit(
        session,
        action="user.delete",
        actor_id=caller.id,
        actor_role=caller.role.name if caller.role else None,
        target_type="user",
        target_id=str(acc.id),
        ip=request.client.host if request.client else None,
        meta={"login": login},
    )
    await AppTokensMngr(session).delete_for_account(acc.id)
    await session.delete(acc)
    await session.commit()


@router.post(
    "/{user_id}/balance",
    response_model=User,
    dependencies=[Depends(require_perm("admin.user.balance.edit"))],
    summary="Manually adjust user balance",
    description="Top up (positive amount) or deduct (negative amount) the "
    "user's main or bonus balance. Logged to the audit trail.",
)
async def adjust_balance(
    request: Request,
    user_id: int,
    body: BalanceAdjust,
    session: AsyncSession = Depends(get_db_session),
    caller: UserModel = Depends(require_perm("admin.user.balance.edit")),
) -> User:
    acc = await lock_account(session, user_id)
    if acc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
    assert_can_modify_account(caller, acc)
    field = "balance" if body.kind == "main" else "bonus_balance"
    current: Decimal = getattr(acc, field)
    new_value = current + body.amount
    if new_value < 0:
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, "insufficient funds")
    setattr(acc, field, new_value)
    await audit(
        session,
        action="user.balance.adjust",
        actor_id=caller.id,
        actor_role=caller.role.name if caller.role else None,
        target_type="user",
        target_id=str(acc.id),
        ip=request.client.host if request.client else None,
        meta={"kind": body.kind, "amount": str(body.amount), "reason": body.reason},
    )
    await session.commit()
    await session.refresh(acc)
    return User.from_model(acc)


@router.get(
    "/{user_id}/promocodes",
    response_model=Page[PromoUse],
    dependencies=[Depends(require_perm("users.read"))],
    summary="User promo code activations",
    description="Promo codes this user has redeemed, newest first.",
)
async def user_promocodes(
    user_id: int,
    pp: PageParams = Depends(page_params),
    session: AsyncSession = Depends(get_db_session),
) -> Page[PromoUse]:
    await _get_user(session, user_id)
    stmt = (
        select(PromoUseModel, PromoCodesModel.code)
        .join(PromoCodesModel, PromoUseModel.promocode_id == PromoCodesModel.id)
        .where(PromoUseModel.account_id == user_id)
        .order_by(PromoUseModel.id.desc())
    )
    total = await session.scalar(
        select(func.count())
        .select_from(PromoUseModel)
        .where(PromoUseModel.account_id == user_id)
    )
    rows = await session.execute(stmt.limit(pp.limit).offset(pp.offset))
    items = [PromoUse.from_model(use, code) for use, code in rows.all()]
    total = int(total or 0)
    return Page(
        items=items,
        total=total,
        limit=pp.limit,
        offset=pp.offset,
        has_more=pp.offset + len(items) < total,
    )


@router.get(
    "/{user_id}/services",
    response_model=Page[OrderAdmin],
    dependencies=[Depends(require_perm("orders.read"))],
    summary="User services",
    description="User orders with private data.",
)
async def user_services(
    user_id: int,
    pp: PageParams = Depends(page_params),
    session: AsyncSession = Depends(get_db_session),
) -> Page[OrderAdmin]:
    """Список услуг (заказов) пользователя (постранично)."""
    await _get_user(session, user_id)
    stmt = (
        select(UserServicesModel)
        .where(UserServicesModel.account_id == user_id)
        .order_by(UserServicesModel.id.desc())
    )
    items, total, has_more = await paginate(
        session, stmt, OrderAdmin.from_model, limit=pp.limit, offset=pp.offset
    )
    return Page(
        items=items, total=total, limit=pp.limit, offset=pp.offset, has_more=has_more
    )


@router.get(
    "/{user_id}/payments",
    response_model=Page[PaymentAdmin],
    dependencies=[Depends(require_perm("purchases.read"))],
    summary="User payments",
    description="User payments with private data.",
)
async def user_payments(
    user_id: int,
    pp: PageParams = Depends(page_params),
    session: AsyncSession = Depends(get_db_session),
) -> Page[PaymentAdmin]:
    """Список платежей пользователя (постранично)."""
    await _get_user(session, user_id)
    stmt = (
        select(UserPaymentsModel)
        .where(UserPaymentsModel.account_id == user_id)
        .order_by(UserPaymentsModel.id.desc())
    )
    items, total, has_more = await paginate(
        session, stmt, PaymentAdmin.from_model, limit=pp.limit, offset=pp.offset
    )
    flags = await check_available_by_provider(
        session, (item.provider for item in items)
    )
    for item in items:
        item.check_available = flags.get(item.provider, False)
    return Page(
        items=items, total=total, limit=pp.limit, offset=pp.offset, has_more=has_more
    )


@router.get(
    "/{user_id}/oauth",
    response_model=list[OAuthConnAdmin],
    dependencies=[Depends(require_perm("users.read"))],
    summary="User OAuth links",
    description="OAuth accounts linked to the user.",
)
async def user_oauth(
    user_id: int, session: AsyncSession = Depends(get_db_session)
) -> list[OAuthConnAdmin]:
    """Список OAuth-привязок пользователя."""
    await _get_user(session, user_id)
    rows = await session.scalars(
        select(UserOauthModel)
        .where(UserOauthModel.account_id == user_id)
        .order_by(UserOauthModel.id)
    )
    return [OAuthConnAdmin.from_model(r) for r in rows]


@router.delete(
    "/{user_id}/oauth/{provider}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Unlink user OAuth provider (admin)",
)
async def admin_unlink_oauth(
    user_id: int,
    provider: str,
    session: AsyncSession = Depends(get_db_session),
    caller: UserModel = Depends(require_perm("admin.user.edit")),
) -> None:
    acc = await _get_user(session, user_id)
    assert_can_modify_account(caller, acc)
    conn = await session.scalar(
        select(UserOauthModel).where(
            UserOauthModel.account_id == user_id,
            UserOauthModel.provider == provider,
        )
    )
    if conn is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "connection not found")
    await session.delete(conn)
    await session.commit()


@router.get(
    "/{user_id}/sessions",
    response_model=list[SessionOut],
    dependencies=[Depends(require_perm("admin.user.sessions.manage"))],
    summary="User active sessions",
    description="Active login sessions (IP/device) backed by durable auth state.",
)
async def user_sessions(
    user_id: int,
    session: AsyncSession = Depends(get_db_session),
    tokens: TokenSvc = Depends(get_token_svc),
) -> list[SessionOut]:
    await _get_user(session, user_id)
    infos = await tokens.list_sessions(user_id)
    return [SessionOut.from_info(i) for i in infos]


@router.delete(
    "/{user_id}/sessions/{session_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke a user session",
    description="Force-terminates a single active session by its opaque session handle.",
)
async def revoke_user_session(
    request: Request,
    user_id: int,
    session_id: str,
    session: AsyncSession = Depends(get_db_session),
    tokens: TokenSvc = Depends(get_token_svc),
    caller: UserModel = Depends(require_perm("admin.user.sessions.manage")),
) -> None:
    acc = await _get_user(session, user_id)
    assert_can_modify_account(caller, acc)
    if not await tokens.revoke_session(user_id, session_id, commit=False):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "session not found")
    await audit(
        session,
        action="admin.user.session.revoke",
        actor_id=caller.id,
        actor_role=caller.role.name if caller.role else None,
        target_type="user",
        target_id=str(acc.id),
        ip=request.client.host if request.client else None,
        meta={"session_id": session_id},
    )
    await session.commit()


@router.post(
    "/{user_id}/sessions/revoke-all",
    response_model=dict[str, int],
    dependencies=[Depends(require_perm("admin.user.sessions.manage"))],
    summary="Revoke all user sessions",
)
@router.delete(
    "/{user_id}/sessions",
    response_model=dict[str, int],
    dependencies=[Depends(require_perm("admin.user.sessions.manage"))],
    summary="Revoke all user sessions (DELETE alias)",
)
async def revoke_all_user_sessions(
    request: Request,
    user_id: int,
    session: AsyncSession = Depends(get_db_session),
    tokens: TokenSvc = Depends(get_token_svc),
    caller: UserModel = Depends(require_perm("admin.user.sessions.manage")),
) -> dict[str, int]:
    acc = await _get_user(session, user_id)
    assert_can_modify_account(caller, acc)
    revoked = await tokens.revoke_all_sessions(user_id, commit=False)
    await audit(
        session,
        action="admin.user.sessions.revoke_all",
        actor_id=caller.id,
        actor_role=caller.role.name if caller.role else None,
        target_type="user",
        target_id=str(acc.id),
        ip=request.client.host if request.client else None,
        meta={"count": revoked},
    )
    await session.commit()
    return {"revoked": revoked}


@router.put(
    "/{user_id}/avatar",
    response_model=Account,
    summary="Force-set user avatar (admin)",
    description=(
        "Set a user's avatar to any media (not just the user's own) — "
        "separate from the self-service `/user/me/avatar`, which only "
        "allows setting your own media. `media_id: null` removes the avatar."
    ),
)
async def set_user_avatar(
    request: Request,
    user_id: int,
    body: AvatarSet,
    session: AsyncSession = Depends(get_db_session),
    media: SystemMediaMngr = Depends(get_media_mngr),
    vk: valkey.Valkey = Depends(get_valkey_client),
    caller: UserModel = Depends(require_perm("admin.media.manage_any")),
) -> Account:
    acc = await _get_user(session, user_id)
    assert_can_modify_account(caller, acc)
    if body.media_id is not None:
        m = await media.by_id(body.media_id)
        if m is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "media not found")
        # Тот же порядок, что и в self-service /me/avatar: подтверждение
        # снимает дедлайн авто-удаления кандидата ().
        await media.confirm(m)
        from services.scheduler_outbox import cancel_media_expire

        await cancel_media_expire(session, m.id)

    old_media_id = acc.avatar_media_id
    acc.avatar_media_id = body.media_id
    await audit(
        session,
        action="admin.user.avatar.set",
        actor_id=caller.id,
        actor_role=caller.role.name if caller.role else None,
        target_type="user",
        target_id=str(acc.id),
        ip=request.client.host if request.client else None,
        meta={"media_id": body.media_id, "previous_media_id": old_media_id},
    )
    await session.commit()
    await session.refresh(acc)

    if old_media_id is not None and old_media_id != body.media_id:
        old = await media.by_id(old_media_id)
        if old is not None:
            await release_old_avatar(
                request, vk, media, old, exclude_account_id=acc.id
            )
        await session.commit()

    return await account_response(acc, session)


@router.post(
    "/{user_id}/2fa/reset",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Reset user 2FA (privacy.user.2fa.reset)",
    description=(
        "Disables 2FA for the target user and revokes all their active sessions. "
        "Non-owner staff cannot reset 2FA for other admin/staff accounts."
    ),
    dependencies=[Depends(require_perm("privacy.user.2fa.reset"))],
)
async def admin_reset_user_twofa(
    request: Request,
    user_id: int,
    session: AsyncSession = Depends(get_db_session),
    caller: UserModel = Depends(require_perm("privacy.user.2fa.reset")),
    tokens=Depends(get_token_svc),
) -> None:
    from services.twofa import TotpSvc

    acc = await _get_user(session, user_id)
    assert_can_modify_account(caller, acc)
    assert_can_reset_twofa(caller, acc)
    if not acc.totp_enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, "two-factor is not enabled")

    TotpSvc(make_secbox(request.app.state.settings)).disable(acc)
    await audit(
        session,
        action="privacy.user.2fa.reset",
        actor_id=caller.id,
        actor_role=caller.role.name if caller.role else None,
        target_type="user",
        target_id=str(acc.id),
        ip=request.client.host if request.client else None,
    )
    await session.commit()
    await tokens.revoke_all_sessions(acc.id)


@router.get(
    "/{user_id}/email-history",
    summary="Get user email history (privacy.user.email_history.read)",
    dependencies=[Depends(require_perm("privacy.user.email_history.read"))],
)
async def admin_get_user_email_history(
    user_id: int,
    session: AsyncSession = Depends(get_db_session),
) -> list[dict]:
    await _get_user(session, user_id)
    rows = await AccountEmailHistoryMngr(session).list_for_account(user_id)
    return [
        {
            "id": r.id,
            "email": r.email,
            "verified_at": r.verified_at.isoformat() if r.verified_at else None,
            "is_initial_verified": r.is_initial_verified,
            "source": r.source,
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]


__all__ = ["router"]
