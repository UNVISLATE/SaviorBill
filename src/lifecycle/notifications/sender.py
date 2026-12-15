"""Отправитель писем по шаблонам."""

from __future__ import annotations

from models.email_templates import EmailMngr
from utils.mail import MailSvc

from .renderer import MailRenderer


class EmailSender:
    """Рендер шаблона из БД и отправка письма получателю."""

    def __init__(
        self,
        mail,  # noqa: ANN001 — MailSvc | LuaMailSvc | async factory
        templates: EmailMngr,
        renderer: MailRenderer | None = None,
    ) -> None:
        # Фабрика позволяет не строить транспорт (и не читать mail.*/smtp.* из БД)
        # до реальной отправки письма.
        self._mail_factory = (
            mail
            if mail is not None and callable(mail) and not hasattr(mail, "send")
            else None
        )
        self.mail = None if self._mail_factory is not None else mail
        self.templates = templates
        self.renderer = renderer or MailRenderer()

    async def _ensure_mail(self):
        if self.mail is None:
            if self._mail_factory is None:
                raise RuntimeError("mail transport is not configured")
            self.mail = await self._mail_factory()
        return self.mail

    @property
    def configured(self) -> bool:
        """Готов ли транспорт к отправке (для eager-транспорта)."""
        return bool(self.mail is not None and self.mail.configured)

    async def is_configured(self) -> bool:
        """Готов ли транспорт (с резолвом lazy-фабрики)."""
        return bool((await self._ensure_mail()).configured)

    async def send_template(
        self,
        slug: str,
        to: str,
        ctx: dict,
        *,
        from_email: str | None = None,
        from_name: str | None = None,
    ) -> bool:
        """Отправить письмо по слагу шаблона. Возвращает факт отправки.

        ``False`` — шаблон не найден/выключен или транспорт не настроен
        (отправка не критична для основной операции).
        """
        tpl = await self.templates.by_slug(slug)
        if tpl is None or not tpl.is_active:
            return False
        mail = await self._ensure_mail()
        if not (mail.configured or from_email):
            return False

        body_tpl = await self.templates.read_body(tpl)
        subject = self.renderer.subject(tpl.subject, ctx)
        body = self.renderer.body(body_tpl, ctx, is_html=tpl.is_html)
        await mail.send(
            to,
            subject,
            body,
            is_html=tpl.is_html,
            sender_override=from_email,
            from_name_override=from_name,
        )
        return True

    async def send_by_template(
        self,
        tpl,
        to: str,
        ctx: dict,
        *,
        from_email: str | None = None,
        from_name: str | None = None,
    ) -> None:
        """Отправить письмо по уже загруженному объекту шаблона."""
        mail = await self._ensure_mail()
        body_tpl = await self.templates.read_body(tpl)
        subject = self.renderer.subject(tpl.subject, ctx)
        body = self.renderer.body(body_tpl, ctx, is_html=tpl.is_html)
        await mail.send(
            to,
            subject,
            body,
            is_html=tpl.is_html,
            sender_override=from_email,
            from_name_override=from_name,
        )


__all__ = ["EmailSender"]
