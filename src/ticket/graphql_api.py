"""GraphQL API at /graphql. `python -m ticket.graphql_api` prints the schema."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Self, cast

import anyio.to_thread
import strawberry
from fastapi import Depends
from graphql import GraphQLError
from sqlalchemy.orm import Session
from strawberry.extensions import MaxAliasesLimiter, MaxTokensLimiter
from strawberry.fastapi import GraphQLRouter
from strawberry.types import ExecutionContext, Info

from ticket.db import models
from ticket.domain import (
    Color,
    ConflictError,
    DomainError,
    EventKind,
    NotFound,
    PermissionDenied,
    Priority,
    Role,
    Status,
    ValidationFailed,
)
from ticket.services import catalog, reminders, tickets, watchers
from ticket.services.auth import list_users
from ticket.timeutil import aware_to_utc
from ticket.web.deps import api_user

log = logging.getLogger(__name__)

MAX_LIMIT = 100
CODES: dict[type[DomainError], str] = {
    NotFound: "NOT_FOUND",
    PermissionDenied: "FORBIDDEN",
    ConflictError: "CONFLICT",
    ValidationFailed: "INVALID",
}
for _enum in (Color, EventKind, Priority, Role, Status):
    strawberry.enum(_enum)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC)


@strawberry.type
class User:
    id: int
    name: str
    active: bool

    @classmethod
    def of(cls, u: models.User) -> Self:
        return cls(id=u.id, name=u.name, active=u.active)


@strawberry.type(description="The token's owner. Nobody sees these details of other people.")
class Me:
    id: int
    name: str
    email: str
    role: Role

    @classmethod
    def of(cls, u: models.User) -> Self:
        return cls(id=u.id, name=u.name, email=u.email, role=Role(u.role))


@strawberry.type
class Category:
    id: int
    name: str
    color: Color

    @classmethod
    def of(cls, c: models.Category) -> Self:
        return cls(id=c.id, name=c.name, color=Color(c.color))


@strawberry.type
class Tag:
    id: int
    name: str

    @classmethod
    def of(cls, t: models.Tag) -> Self:
        return cls(id=t.id, name=t.name)


@strawberry.type(description="One line of a ticket's history; comments have their text in `new`.")
class TicketEvent:
    id: int
    kind: EventKind
    actor: User | None
    old: str | None
    new: str | None
    created_at: datetime

    @classmethod
    def of(cls, e: models.TicketEvent) -> Self:
        return cls(
            id=e.id,
            kind=EventKind(e.kind),
            actor=User.of(e.actor) if e.actor else None,
            old=e.old,
            new=e.new,
            created_at=_utc(e.created_at),
        )


@strawberry.type
class Reminder:
    id: int
    remind_at: datetime
    note: str
    created_by: User
    state: str = strawberry.field(description="pending, sending, sent, failed or skipped")
    error: str | None

    @classmethod
    def of(cls, s: Session, r: models.Reminder) -> Self:
        state, error = reminders.delivery(s, r)
        return cls(
            id=r.id,
            remind_at=_utc(r.remind_at),
            note=r.note,
            created_by=User.of(r.creator),
            state=state,
            error=error,
        )


@strawberry.type
class Ticket:
    id: int
    title: str
    description: str = strawberry.field(description="Markdown")
    status: Status
    priority: Priority
    category: Category | None
    tags: list[str]
    assignee: User | None
    reporter: User
    created_at: datetime
    updated_at: datetime
    url: str


@strawberry.type
class TicketDetail(Ticket):
    watchers: list[User]
    events: list[TicketEvent]
    reminders: list[Reminder]


@strawberry.type
class TicketPage:
    items: list[Ticket]
    total: int


@strawberry.input
class TicketFilterInput:
    query: str = strawberry.field(
        default="", description="Text in title or description, or a ticket number"
    )
    statuses: list[Status] | None = strawberry.field(
        default=None, description="Default: all except closed"
    )
    priority: Priority | None = None
    category_id: int | None = None
    tag: str | None = None
    assignee_id: int | None = None


@strawberry.input
class TicketCreateInput:
    title: str
    description: str = ""
    status: Status = Status.new
    priority: Priority = Priority.medium
    category_id: int | None = None
    assignee_id: int | None = strawberry.field(
        default=strawberry.UNSET, description="Default: you. null: nobody"
    )
    tags: list[str] = strawberry.field(default_factory=list, description="Missing tags are created")


@strawberry.input(
    description="Omitted fields stay unchanged; null clears categoryId and assigneeId."
)
class TicketUpdateInput:
    title: str | None = strawberry.UNSET
    description: str | None = strawberry.UNSET
    status: Status | None = strawberry.UNSET
    priority: Priority | None = strawberry.UNSET
    category_id: int | None = strawberry.UNSET
    assignee_id: int | None = strawberry.UNSET
    tags: list[str] | None = strawberry.field(
        default=strawberry.UNSET, description="Replaces all tags; missing ones are created"
    )


def _patch(data: TicketCreateInput | TicketUpdateInput) -> tickets.TicketPatch:
    values = {k: v for k, v in vars(data).items() if v is not strawberry.UNSET}
    return cast(tickets.TicketPatch, values)


async def _run[T](info: Info, fn: Callable[[Session, models.User], T]) -> T:
    """Runs fn in a worker thread (Strawberry would run sync resolvers on the event loop), in its
    own transaction. fn must return finished GraphQL objects, not database rows."""
    state = info.context["request"].app.state
    user_id: int = info.context["user_id"]

    def work() -> T:
        with state.session_factory.begin() as s:
            return fn(s, s.get_one(models.User, user_id))

    try:
        return await anyio.to_thread.run_sync(work)
    except DomainError as e:
        raise GraphQLError(str(e), extensions={"code": CODES[type(e)]}) from e
    except Exception as e:
        log.exception("GraphQL request failed")
        raise GraphQLError("internal error", extensions={"code": "INTERNAL"}) from e


def _base_url(info: Info) -> str:
    url: str = info.context["request"].app.state.settings.base_url
    return url


def ticket_fields(base_url: str, t: models.Ticket) -> dict[str, Any]:
    return {
        "id": t.id,
        "title": t.title,
        "description": t.description,
        "status": Status(t.status),
        "priority": Priority(t.priority),
        "category": Category.of(t.category) if t.category else None,
        "tags": [x.name for x in t.tags],
        "assignee": User.of(t.assignee) if t.assignee else None,
        "reporter": User.of(t.reporter),
        "created_at": _utc(t.created_at),
        "updated_at": _utc(t.updated_at),
        "url": f"{base_url.rstrip('/')}/tickets/{t.id}",
    }


def ticket_detail(base_url: str, s: Session, ticket_id: int) -> TicketDetail:
    t = tickets.get_ticket(s, ticket_id)
    return TicketDetail(
        **ticket_fields(base_url, t),
        watchers=[User.of(u) for u in t.watchers],
        events=[TicketEvent.of(e) for e in tickets.timeline(s, ticket_id)],
        reminders=[Reminder.of(s, r) for r in reminders.list_reminders(s, ticket_id)],
    )


@strawberry.type
class Query:
    @strawberry.field
    async def me(self, info: Info) -> Me:
        return await _run(info, lambda s, user: Me.of(user))

    @strawberry.field
    async def ticket(self, info: Info, id: int) -> TicketDetail:
        return await _run(info, lambda s, user: ticket_detail(_base_url(info), s, id))

    @strawberry.field(description="Most important first, then last updated. limit is at most 100.")
    async def tickets(
        self, info: Info, filter: TicketFilterInput | None = None, limit: int = 50, offset: int = 0
    ) -> TicketPage:
        def work(s: Session, user: models.User) -> TicketPage:
            if not 1 <= limit <= MAX_LIMIT or offset < 0:
                raise ValidationFailed(f"limit must be 1 to {MAX_LIMIT}, offset 0 or more")
            flt = tickets.TicketFilter(**vars(filter)) if filter else tickets.TicketFilter()
            items, total = tickets.list_tickets(s, flt, limit, offset)
            return TicketPage(
                items=[Ticket(**ticket_fields(_base_url(info), t)) for t in items], total=total
            )

        return await _run(info, work)

    @strawberry.field(description="People who can be assigned.")
    async def users(self, info: Info) -> list[User]:
        return await _run(info, lambda s, user: [User.of(u) for u in list_users(s, True)])

    @strawberry.field
    async def categories(self, info: Info) -> list[Category]:
        return await _run(
            info, lambda s, user: [Category.of(c) for c in catalog.list_categories(s)]
        )

    @strawberry.field
    async def tags(self, info: Info) -> list[Tag]:
        return await _run(info, lambda s, user: [Tag.of(t) for t in catalog.list_tags(s)])


@strawberry.type
class Mutation:
    @strawberry.mutation
    async def create_ticket(self, info: Info, input: TicketCreateInput) -> TicketDetail:
        return await _run(
            info,
            lambda s, user: ticket_detail(
                _base_url(info), s, tickets.create_ticket(s, user, _patch(input)).id
            ),
        )

    @strawberry.mutation
    async def update_ticket(self, info: Info, id: int, input: TicketUpdateInput) -> TicketDetail:
        def work(s: Session, user: models.User) -> TicketDetail:
            tickets.update_ticket(s, user, id, _patch(input))
            return ticket_detail(_base_url(info), s, id)

        return await _run(info, work)

    @strawberry.mutation
    async def add_comment(self, info: Info, ticket_id: int, body: str) -> TicketEvent:
        return await _run(
            info, lambda s, user: TicketEvent.of(tickets.add_comment(s, user, ticket_id, body))
        )

    @strawberry.mutation
    async def add_watcher(self, info: Info, ticket_id: int, user_id: int) -> TicketDetail:
        def work(s: Session, user: models.User) -> TicketDetail:
            watchers.add_watcher(s, user, ticket_id, user_id)
            return ticket_detail(_base_url(info), s, ticket_id)

        return await _run(info, work)

    @strawberry.mutation
    async def remove_watcher(self, info: Info, ticket_id: int, user_id: int) -> TicketDetail:
        def work(s: Session, user: models.User) -> TicketDetail:
            watchers.remove_watcher(s, user, ticket_id, user_id)
            return ticket_detail(_base_url(info), s, ticket_id)

        return await _run(info, work)

    @strawberry.mutation(
        description="Emails whoever is assigned at that time, otherwise you. "
        "remindAt needs a UTC offset."
    )
    async def set_reminder(
        self, info: Info, ticket_id: int, remind_at: datetime, note: str = ""
    ) -> Reminder:
        def work(s: Session, user: models.User) -> Reminder:
            utc = aware_to_utc(remind_at)
            return Reminder.of(s, reminders.set_reminder(s, user, ticket_id, utc, note))

        return await _run(info, work)

    @strawberry.mutation
    async def delete_reminder(self, info: Info, id: int) -> bool:
        await _run(info, lambda s, user: reminders.delete_reminder(s, user, id))
        return True

    @strawberry.mutation(description="Admins only. Without a color, a rarely used one is chosen.")
    async def create_category(self, info: Info, name: str, color: Color | None = None) -> Category:
        return await _run(
            info, lambda s, user: Category.of(catalog.create_category(s, user, name, color))
        )

    @strawberry.mutation(description="Admins only. Omitted values stay unchanged.")
    async def update_category(
        self, info: Info, id: int, name: str | None = None, color: Color | None = None
    ) -> Category:
        return await _run(
            info, lambda s, user: Category.of(catalog.update_category(s, user, id, name, color))
        )

    @strawberry.mutation(description="Admins only. Refused while tickets use the category.")
    async def delete_category(self, info: Info, id: int) -> bool:
        await _run(info, lambda s, user: catalog.delete_category(s, user, id))
        return True

    @strawberry.mutation(description="Admins only.")
    async def rename_tag(self, info: Info, id: int, name: str) -> Tag:
        return await _run(info, lambda s, user: Tag.of(catalog.rename_tag(s, user, id, name)))

    @strawberry.mutation(description="Admins only. Also removes the tag from its tickets.")
    async def delete_tag(self, info: Info, id: int) -> bool:
        await _run(info, lambda s, user: catalog.delete_tag(s, user, id))
        return True


class _Schema(strawberry.Schema):
    def process_errors(
        self, errors: list[GraphQLError], execution_context: ExecutionContext | None = None
    ) -> None:
        """Nothing: _run() has logged unexpected errors, the others are the caller's."""


schema = _Schema(
    query=Query,
    mutation=Mutation,
    # aliases would otherwise repeat a full page any number of times in one request
    extensions=[
        lambda: MaxAliasesLimiter(max_alias_count=15),
        lambda: MaxTokensLimiter(max_token_count=2000),
    ],
)


def _context(user_id: Annotated[int, Depends(api_user)]) -> dict[str, Any]:
    return {"user_id": user_id}


def build_router() -> GraphQLRouter[Any, Any]:
    return GraphQLRouter(
        schema, context_getter=_context, graphql_ide=None, allow_queries_via_get=False
    )


if __name__ == "__main__":
    print(schema.as_str())
