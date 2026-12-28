"""Emails waiting to be sent, and failed ones. Delivery itself is in mail.py."""

from datetime import timedelta

from sqlalchemy import ColumnElement, and_, delete, select, update
from sqlalchemy.orm import Session, selectinload

from ticket.db.models import OutboxEmail, TicketEvent, User
from ticket.domain import EventKind, Msg, NotFound, ValidationFailed
from ticket.timeutil import utcnow

# collects quick successive changes into one email
HOLD = timedelta(minutes=2)
MAILED = {
    EventKind.comment,
    EventKind.status,
    EventKind.assignee,
    EventKind.priority,
    EventKind.title,
    EventKind.description,
}


def queue_event(s: Session, event: TicketEvent) -> None:
    """Tells the watchers about a change, except the person who made it. A new ticket has
    nobody to update yet but its assignee."""
    if not s.info["mail_enabled"]:
        return
    ticket = event.ticket
    if event.kind == EventKind.created:
        recipients = [ticket.assignee] if ticket.assignee else []
    elif event.kind in MAILED:
        recipients = list(ticket.watchers)
    else:
        return
    for user in recipients:
        if user.active and user != event.actor:
            s.add(
                OutboxEmail(user=user, ticket=ticket, event=event, next_attempt_at=utcnow() + HOLD)
            )
    s.flush()


def drop_updates(s: Session, ticket_id: int, user_id: int) -> None:
    """Discards unsent updates of a removed watcher; reminders stay."""
    s.execute(
        delete(OutboxEmail).where(
            OutboxEmail.ticket_id == ticket_id,
            OutboxEmail.user_id == user_id,
            OutboxEmail.event_id.is_not(None),
            OutboxEmail.sent_at.is_(None),
        )
    )


def same_email(row: OutboxEmail) -> ColumnElement[bool]:
    """Unsent rows that go out together with `row`: all updates for one person and ticket."""
    if row.reminder_id is not None:
        return OutboxEmail.id == row.id
    return and_(
        OutboxEmail.user_id == row.user_id,
        OutboxEmail.ticket_id == row.ticket_id,
        OutboxEmail.event_id.is_not(None),
        OutboxEmail.sent_at.is_(None),
    )


def failed_emails(s: Session, ticket_id: int) -> list[OutboxEmail]:
    """One row per failed email, not per change it would have contained."""
    query = (
        select(OutboxEmail)
        .where(OutboxEmail.ticket_id == ticket_id, OutboxEmail.failed_at.is_not(None))
        .options(selectinload(OutboxEmail.user))
        .order_by(OutboxEmail.id)
    )
    emails = {(r.user_id, r.reminder_id): r for r in s.scalars(query)}
    return list(emails.values())


def retry_email(s: Session, actor: User, outbox_id: int) -> OutboxEmail:
    row = s.get(OutboxEmail, outbox_id)
    if row is None or row.failed_at is None:
        raise NotFound(Msg("this email no longer needs a retry"))
    if not row.user.active:
        raise ValidationFailed(Msg("this person does not exist or is deactivated"))
    now = utcnow()
    s.execute(
        update(OutboxEmail)
        .where(same_email(row))
        .values(failed_at=None, error=None, created_at=now, next_attempt_at=now)
    )
    return row
