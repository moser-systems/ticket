from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, TypedDict

from sqlalchemy import ColumnElement, case, func, or_, select
from sqlalchemy.orm import Session, selectinload

from ticket.db.models import Category, Tag, Ticket, TicketEvent, User, WebhookEvent
from ticket.domain import (
    TITLE_MAX,
    EventKind,
    Msg,
    NotFound,
    Priority,
    Status,
    ValidationFailed,
    clean_line,
    clean_text,
    parse_id,
)
from ticket.services.auth import get_active_user
from ticket.services.catalog import get_or_create_tags
from ticket.services.outbox import queue_event
from ticket.timeutil import utcnow


class TicketPatch(TypedDict, total=False):
    """Fields to set. Omitted ones stay unchanged; None clears category and assignee."""

    title: str
    description: str
    status: Status
    priority: Priority
    category_id: int | None
    assignee_id: int | None
    tags: list[str]


@dataclass
class TicketFilter:
    query: str = ""
    statuses: list[Status] | None = None  # None: all except closed
    priority: Priority | None = None
    category_id: int | None = None
    tag: str | None = None
    assignee_id: int | None = None


_PRIORITY_ORDER = case({p.value: i for i, p in enumerate(Priority)}, value=Ticket.priority)


def list_tickets(
    s: Session, flt: TicketFilter, limit: int = 50, offset: int = 0
) -> tuple[list[Ticket], int]:
    """One page of matching tickets, most important first, and the number of all matches."""
    where: list[ColumnElement[bool]] = [
        Ticket.status != Status.closed
        if flt.statuses is None
        else Ticket.status.in_([x.value for x in flt.statuses])
    ]
    if text := flt.query.strip():
        found = [
            Ticket.title.icontains(text, autoescape=True),
            Ticket.description.icontains(text, autoescape=True),
        ]
        if number := parse_id(text.removeprefix("#")):
            found.append(Ticket.id == number)
        where.append(or_(*found))
    if flt.priority is not None:
        where.append(Ticket.priority == flt.priority)
    if flt.category_id is not None:
        where.append(Ticket.category_id == flt.category_id)
    if flt.tag is not None:
        where.append(Ticket.tags.any(Tag.name == flt.tag))
    if flt.assignee_id is not None:
        where.append(Ticket.assignee_id == flt.assignee_id)
    query = (
        select(Ticket)
        .where(*where)
        .options(
            selectinload(Ticket.category),
            selectinload(Ticket.assignee),
            selectinload(Ticket.reporter),
            selectinload(Ticket.tags),
        )
        .order_by(_PRIORITY_ORDER, Ticket.updated_at.desc(), Ticket.id.desc())
        .limit(limit)
        .offset(offset)
    )
    total = s.scalar(select(func.count()).select_from(Ticket).where(*where)) or 0
    return list(s.scalars(query)), total


def get_ticket(s: Session, ticket_id: int) -> Ticket:
    ticket = s.get(Ticket, ticket_id)
    if ticket is None:
        raise NotFound(Msg("ticket not found"))
    return ticket


def lock_ticket(s: Session, ticket_id: int) -> Ticket:
    """The ticket's committed state, with other writers kept out until this transaction ends."""
    ticket = s.get(Ticket, ticket_id, with_for_update=True, populate_existing=True)
    if ticket is None:
        raise NotFound(Msg("ticket not found"))
    return ticket


def timeline(s: Session, ticket_id: int) -> list[TicketEvent]:
    query = (
        select(TicketEvent)
        .where(TicketEvent.ticket_id == ticket_id)
        .options(selectinload(TicketEvent.actor))
        .order_by(TicketEvent.id)
    )
    return list(s.scalars(query))


def record_event(
    s: Session,
    ticket: Ticket,
    actor: User | None,
    kind: EventKind,
    old: str | None = None,
    new: str | None = None,
) -> TicketEvent:
    event = TicketEvent(ticket=ticket, actor=actor, kind=kind, old=old, new=new)
    s.add(event)
    s.flush()
    queue_event(s, event)
    if s.info["webhook_enabled"]:
        s.add(WebhookEvent(event=event))
        s.flush()
    return event


def _choice[E: StrEnum](enum: type[E], value: str) -> E:
    try:
        return enum(value)
    except ValueError as e:
        raise ValidationFailed(Msg("unknown value: %(value)s", value=value)) from e


def _clean(s: Session, patch: TicketPatch) -> dict[str, Any]:
    """Validated scalar values of a patch."""
    for field, value in patch.items():
        if value is None and field not in ("category_id", "assignee_id"):
            raise ValidationFailed(Msg("%(field)s must not be empty", field=field))
    values: dict[str, Any] = {}
    if "title" in patch:
        values["title"] = clean_line(patch["title"], TITLE_MAX)
    if "description" in patch:
        values["description"] = clean_text(patch["description"])
    if "status" in patch:
        values["status"] = _choice(Status, patch["status"])
    if "priority" in patch:
        values["priority"] = _choice(Priority, patch["priority"])
    return values


def _category(s: Session, category_id: int | None) -> Category | None:
    category = None if category_id is None else s.get(Category, category_id)
    if category_id is not None and category is None:
        raise ValidationFailed(Msg("category not found"))
    return category


def _watch(s: Session, ticket: Ticket, actor: User, user: User) -> None:
    if user not in ticket.watchers:
        ticket.watchers.append(user)
        record_event(s, ticket, actor, EventKind.watcher_added, new=user.name)


def create_ticket(s: Session, actor: User, data: TicketPatch) -> Ticket:
    """The reporter is assigned unless data names someone else, or None for nobody."""
    if "title" not in data:
        raise ValidationFailed(Msg("a title or name must not be empty"))
    assignee_id = data.get("assignee_id", actor.id)
    assignee = None if assignee_id is None else get_active_user(s, assignee_id)
    ticket = Ticket(
        reporter=actor,
        assignee=assignee,
        category=_category(s, data.get("category_id")),
        tags=get_or_create_tags(s, data.get("tags") or []),
        watchers=[actor],
        **_clean(s, data),
    )
    s.add(ticket)
    s.flush()
    record_event(s, ticket, actor, EventKind.created)
    if assignee:
        _watch(s, ticket, actor, assignee)
    return ticket


def update_ticket(s: Session, actor: User, ticket_id: int, patch: TicketPatch) -> Ticket:
    """Sets the given fields; every real change becomes one line in the history."""
    values = _clean(s, patch)
    ticket = lock_ticket(s, ticket_id)
    changes: list[tuple[EventKind, str | None, str | None]] = []
    for field, new in values.items():
        old = getattr(ticket, field)
        if old != new:
            setattr(ticket, field, new)
            changes.append((EventKind(field), str(old), str(new)))
    if "category_id" in patch and patch["category_id"] != ticket.category_id:
        category, old_category = _category(s, patch["category_id"]), ticket.category
        ticket.category = category
        changes.append((EventKind.category, _name(old_category), _name(category)))
    if "assignee_id" in patch and patch["assignee_id"] != ticket.assignee_id:
        assignee_id = patch["assignee_id"]
        assignee = None if assignee_id is None else get_active_user(s, assignee_id)
        old_assignee, ticket.assignee = ticket.assignee, assignee
        changes.append((EventKind.assignee, _name(old_assignee), _name(assignee)))
        if assignee:
            _watch(s, ticket, actor, assignee)  # first, so the assignment reaches them too
    if "tags" in patch:
        tags = get_or_create_tags(s, patch["tags"])
        changes += [(EventKind.tag_added, None, t.name) for t in _missing(tags, ticket.tags)]
        changes += [(EventKind.tag_removed, t.name, None) for t in _missing(ticket.tags, tags)]
        ticket.tags = tags
    if changes:
        ticket.updated_at = utcnow()
    for kind, old_text, new_text in changes:
        record_event(s, ticket, actor, kind, old_text, new_text)
    return ticket


def _name(value: User | Category | None) -> str | None:
    return value.name if value else None


def _missing(tags: Iterable[Tag], other: Iterable[Tag]) -> list[Tag]:
    ids = {t.id for t in other}
    return [t for t in tags if t.id not in ids]


def add_comment(s: Session, actor: User, ticket_id: int, body: str) -> TicketEvent:
    body = clean_text(body)
    if not body:
        raise ValidationFailed(Msg("the comment is empty"))
    ticket = lock_ticket(s, ticket_id)
    ticket.updated_at = utcnow()
    return record_event(s, ticket, actor, EventKind.comment, new=body)
