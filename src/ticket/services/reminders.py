import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ticket.db.models import OutboxEmail, Reminder, User
from ticket.domain import NOTE_MAX, EventKind, Msg, NotFound, ValidationFailed, check_length
from ticket.services.tickets import lock_ticket, record_event
from ticket.timeutil import utcnow

log = logging.getLogger(__name__)


def set_reminder(
    s: Session, actor: User, ticket_id: int, remind_at: datetime, note: str = ""
) -> Reminder:
    """remind_at is naive UTC."""
    if not s.info["mail_enabled"]:
        raise ValidationFailed(Msg("reminders need email, which is not configured"))
    if remind_at <= utcnow():
        raise ValidationFailed(Msg("the reminder must be in the future"))
    ticket = lock_ticket(s, ticket_id)
    reminder = Reminder(
        ticket=ticket,
        creator=actor,
        remind_at=remind_at,
        note=check_length(" ".join(note.split()), NOTE_MAX),
    )
    s.add(reminder)
    record_event(s, ticket, actor, EventKind.reminder_set, new=remind_at.isoformat())
    return reminder


def get_reminder(s: Session, reminder_id: int) -> Reminder:
    reminder = s.get(Reminder, reminder_id)
    if reminder is None:
        raise NotFound(Msg("reminder not found"))
    return reminder


def delete_reminder(s: Session, actor: User, reminder_id: int) -> None:
    """Also dismisses its failed email."""
    reminder = get_reminder(s, reminder_id)
    record_event(
        s, reminder.ticket, actor, EventKind.reminder_deleted, old=reminder.remind_at.isoformat()
    )
    s.delete(reminder)
    s.flush()


def list_reminders(s: Session, ticket_id: int) -> list[Reminder]:
    query = (
        select(Reminder)
        .where(Reminder.ticket_id == ticket_id)
        .options(selectinload(Reminder.creator))
        .order_by(Reminder.remind_at, Reminder.id)
    )
    return list(s.scalars(query))


def delivery(s: Session, reminder: Reminder) -> tuple[str, str | None]:
    """State (pending, sending, sent, failed, skipped) and error of a reminder."""
    if reminder.fired_at is None:
        return "pending", None
    row = s.scalars(select(OutboxEmail).where(OutboxEmail.reminder_id == reminder.id)).first()
    if row is None:
        return "skipped", None
    if row.failed_at:
        return "failed", row.error
    return ("sent" if row.sent_at else "sending"), None


def failed_reminders(s: Session, user: User) -> list[Reminder]:
    query = (
        select(Reminder)
        .join(OutboxEmail, OutboxEmail.reminder_id == Reminder.id)
        .where(Reminder.created_by == user.id, OutboxEmail.failed_at.is_not(None))
        .options(selectinload(Reminder.ticket))
        .order_by(Reminder.id)
    )
    return list(s.scalars(query))


def fire_next(s: Session, now: datetime) -> bool:
    """Turns one due reminder into an email to whoever is assigned now; False if none is due."""
    query = (
        select(Reminder)
        .where(Reminder.fired_at.is_(None), Reminder.remind_at <= now)
        .order_by(Reminder.remind_at, Reminder.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    reminder = s.scalars(query).first()
    if reminder is None:
        return False
    reminder.fired_at = now
    ticket = reminder.ticket
    recipient = next((u for u in (ticket.assignee, reminder.creator) if u and u.active), None)
    if recipient is None:
        log.warning("reminder %s of ticket %s has no active recipient", reminder.id, ticket.id)
        return True
    s.add(
        OutboxEmail(
            user=recipient, ticket=ticket, reminder=reminder, created_at=now, next_attempt_at=now
        )
    )
    record_event(s, ticket, None, EventKind.reminder_sent, new=recipient.name)
    return True
