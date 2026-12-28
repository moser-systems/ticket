"""Delivers the outbox: rendering, SMTP and the background loop."""

import asyncio
import logging
import smtplib
import ssl
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime, localtime, make_msgid
from typing import Protocol

import anyio.to_thread
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ticket import i18n
from ticket.config import Settings
from ticket.db.models import OutboxEmail
from ticket.domain import EventKind, Status
from ticket.history import describe, local_time
from ticket.i18n import gettext as _
from ticket.services.outbox import same_email
from ticket.services.reminders import fire_next
from ticket.timeutil import utcnow

log = logging.getLogger(__name__)

INTERVAL = 30  # seconds between rounds
SMTP_TIMEOUT = 10
RETRY_AFTER = timedelta(minutes=15)
GIVE_UP_AFTER = timedelta(hours=24)


class ServerUnavailable(Exception):
    """Affects every email: stop and try again next round."""


class TemporaryFailure(Exception):
    """This email may work later."""


class PermanentFailure(Exception):
    """This email will not work."""


class Sender(Protocol):
    def send(self, msg: EmailMessage) -> None: ...


class SmtpSender:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _connect(self) -> smtplib.SMTP:
        cfg = self.settings
        if cfg.smtp_security == "tls":
            context = ssl.create_default_context()
            smtp: smtplib.SMTP = smtplib.SMTP_SSL(
                cfg.smtp_host, cfg.smtp_port, timeout=SMTP_TIMEOUT, context=context
            )
        else:
            smtp = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=SMTP_TIMEOUT)
        try:
            if cfg.smtp_security == "starttls":
                smtp.starttls(context=ssl.create_default_context())
            if cfg.smtp_user:
                smtp.login(cfg.smtp_user, cfg.smtp_password)
        except BaseException:
            smtp.close()
            raise
        return smtp

    def send(self, msg: EmailMessage) -> None:
        # smtplib's own errors are OSErrors too, so the order of the handlers matters
        try:
            smtp = self._connect()
        except OSError as e:
            raise ServerUnavailable(str(e)) from e
        try:
            smtp.send_message(msg)
        except smtplib.SMTPRecipientsRefused as e:
            code, reason = next(iter(e.recipients.values()))
            raise _failure(code, reason) from e
        except smtplib.SMTPDataError as e:
            raise _failure(e.smtp_code, e.smtp_error) from e
        except smtplib.SMTPNotSupportedError as e:  # address needs SMTPUTF8
            raise PermanentFailure(str(e)) from e
        except OSError as e:
            raise ServerUnavailable(str(e)) from e
        else:
            try:
                smtp.quit()
            except OSError:  # already accepted; failing here would send it again
                log.debug("SMTP server did not say goodbye", exc_info=True)
        finally:
            smtp.close()


def _failure(code: int, reason: bytes | str) -> Exception:
    text = reason.decode(errors="replace") if isinstance(reason, bytes) else reason
    kind = TemporaryFailure if 400 <= code < 500 else PermanentFailure
    return kind(f"{code} {text}")


def render(rows: list[OutboxEmail], settings: Settings) -> EmailMessage:
    """One email in the recipient's language from outbox rows of one person and ticket."""
    user, ticket, reminder = rows[0].user, rows[0].ticket, rows[0].reminder
    tz = settings.timezone
    with i18n.use_locale(user.locale or user.browser_locale or i18n.DEFAULT_LOCALE):
        subject = f"[#{ticket.id}] {ticket.title}"
        parts = [f"#{ticket.id} {ticket.title}"]
        if reminder is not None:
            subject = f"{_('Reminder')}: {subject}"
            if reminder.note:
                parts.append(reminder.note)
            by = _("Reminder set by %(name)s") % {"name": reminder.creator.name}
            parts.append(by)
        for event in (r.event for r in rows if r.event):
            who = event.actor.name if event.actor else "Ticket"
            head = f"{local_time(event.created_at, tz)} · {who}"
            text = describe(event, tz)
            if event.kind == EventKind.created and ticket.description:
                text += f"\n\n{ticket.description}"
            elif event.kind == EventKind.description and event.new:
                text += f":\n\n{event.new}"
            parts.append(f"{head}\n{text}")
        parts.append(f"{_('Status')}: {i18n.label(Status(ticket.status))}")
        parts.append(f"{settings.base_url.rstrip('/')}/tickets/{ticket.id}")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.smtp_from
    msg["To"] = user.email
    msg["Date"] = format_datetime(localtime())
    msg["Message-ID"] = make_msgid(domain="ticket")
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content("\n\n".join(parts) + "\n")
    return msg


def _deliver_next(s: Session, sender: Sender, settings: Settings, now: datetime) -> bool | None:
    """Tries one due email and records the result. True if sent, None if nothing is due.
    The rows stay locked meanwhile, so other replicas skip them."""
    query = (
        select(OutboxEmail)
        .where(
            OutboxEmail.sent_at.is_(None),
            OutboxEmail.failed_at.is_(None),
            OutboxEmail.next_attempt_at <= now,
        )
        .order_by(OutboxEmail.next_attempt_at, OutboxEmail.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    first = s.scalars(query).first()
    if first is None:
        return None
    same = (
        select(OutboxEmail)
        .where(same_email(first))
        .order_by(OutboxEmail.id)
        .with_for_update(skip_locked=True)
    )
    rows = list(s.scalars(same))
    error: str | None = None
    try:
        sender.send(render(rows, settings))
    except ServerUnavailable:
        raise
    except TemporaryFailure as e:
        retry_at = now + RETRY_AFTER
        if retry_at <= first.created_at + GIVE_UP_AFTER:
            for row in rows:
                row.next_attempt_at = retry_at
            return False
        error = str(e)
    except PermanentFailure as e:
        error = str(e)
    except Exception as e:  # must not block the emails behind it
        log.exception("email %s cannot be sent", first.id)
        error = str(e) or type(e).__name__
    for row in rows:
        if error is None:
            row.sent_at, row.failed_at, row.error = now, None, None
        else:
            row.failed_at, row.error = now, error[:500]
    if error is not None:
        log.warning("email %s to user %s failed: %s", first.id, first.user_id, error)
    return error is None


def run_once(
    session_factory: sessionmaker[Session], sender: Sender, settings: Settings, now: datetime
) -> int:
    """Fires due reminders and sends all due emails, one transaction each. Returns emails sent."""
    while True:
        with session_factory.begin() as s:
            if not fire_next(s, now):
                break
    sent = 0
    while True:
        try:
            with session_factory.begin() as s:
                result = _deliver_next(s, sender, settings, now)
        except ServerUnavailable as e:
            log.warning("mail server unavailable, retrying later: %s", e)
            return sent
        if result is None:
            return sent
        sent += result


async def run_loop(
    session_factory: sessionmaker[Session], sender: Sender, settings: Settings, stop: asyncio.Event
) -> None:
    while not stop.is_set():
        try:
            await anyio.to_thread.run_sync(
                lambda: run_once(session_factory, sender, settings, utcnow())
            )
        except Exception:
            log.exception("email round failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=INTERVAL)
        except TimeoutError:
            pass
