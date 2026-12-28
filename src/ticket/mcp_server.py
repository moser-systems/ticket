"""MCP server at /mcp for AI agents. Tools return the same objects as the GraphQL API."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Annotated, Any, cast

import anyio.to_thread
import strawberry
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session, sessionmaker

from ticket import graphql_api as api
from ticket.config import Settings
from ticket.db.models import User
from ticket.domain import DomainError, Priority, Status
from ticket.services import catalog, reminders, tickets, watchers
from ticket.services.auth import list_users, user_for_token
from ticket.timeutil import aware_to_utc

log = logging.getLogger(__name__)

Out = dict[str, Any]
Markdown = Annotated[str, Field(description="Markdown")]
UserId = Annotated[int, Field(description="id from list_options")]
TagNames = Annotated[list[str], Field(description="tag names; missing ones are created")]


class TicketChanges(BaseModel):
    """Fields to change. Omitted ones stay as they are; null clears category_id/assignee_id."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    description: str | None = Field(None, description="Markdown")
    status: Status | None = None
    priority: Priority | None = None
    category_id: int | None = None
    assignee_id: int | None = None
    tags: list[str] | None = Field(None, description="replaces all tags; missing ones are created")


class _Verifier:
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self.session_factory = session_factory

    async def verify_token(self, token: str) -> AccessToken | None:
        def run() -> AccessToken | None:
            with self.session_factory.begin() as s:  # commits last_used_at
                user = user_for_token(s, token)
                if user is None:
                    return None
                return AccessToken(token=token, client_id=str(user.id), scopes=[])

        return await anyio.to_thread.run_sync(run)


def build_mcp(session_factory: sessionmaker[Session], settings: Settings) -> MCPServer:
    mcp = MCPServer(
        name="ticket",
        instructions=(
            "Ticket system of one team. Call list_options for the ids of people and categories "
            "and for the time zone. Every change is recorded under the token owner's name, and "
            "comments and changes are emailed to the ticket's watchers."
        ),
        token_verifier=_Verifier(session_factory),
        # Tokens are static API tokens, not issued through OAuth, so no resource metadata is
        # advertised; issuer_url is required but then unused.
        auth=AuthSettings(issuer_url="http://localhost", resource_server_url=None),  # type: ignore[arg-type]
    )

    @contextmanager
    def session() -> Iterator[tuple[Session, User]]:
        """Transaction and token user; errors become tool errors."""
        token = get_access_token()
        try:
            with session_factory.begin() as s:
                yield s, s.get_one(User, int(token.client_id) if token else 0)
        except DomainError as e:
            raise ToolError(str(e)) from e
        except Exception as e:
            log.exception("MCP tool failed")
            raise ToolError("internal error") from e

    def detail(s: Session, ticket_id: int) -> Out:
        return strawberry.asdict(api.ticket_detail(settings.base_url, s, ticket_id))

    @mcp.tool()
    def list_options() -> Out:
        """People who can be assigned, categories, tags, statuses, priorities, the current user
        and the time zone to use for reminder times."""
        with session() as (s, user):
            return {
                "me": strawberry.asdict(api.Me.of(user)),
                "users": [strawberry.asdict(api.User.of(u)) for u in list_users(s, True)],
                "categories": [
                    strawberry.asdict(api.Category.of(c)) for c in catalog.list_categories(s)
                ],
                "tags": [t.name for t in catalog.list_tags(s)],
                "statuses": list(Status),
                "priorities": list(Priority),
                "timezone": settings.timezone,
            }

    @mcp.tool()
    def list_tickets(
        query: Annotated[
            str, Field(description="text in title or description, or a ticket number")
        ] = "",
        statuses: Annotated[
            list[Status] | None, Field(description="default: all except closed")
        ] = None,
        priority: Priority | None = None,
        category_id: int | None = None,
        tag: str | None = None,
        assignee_id: int | None = None,
        limit: Annotated[int, Field(ge=1, le=api.MAX_LIMIT)] = 50,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> Out:
        """Matching tickets, most important first, and the total number of matches."""
        with session() as (s, _):
            flt = tickets.TicketFilter(query, statuses, priority, category_id, tag, assignee_id)
            items, total = tickets.list_tickets(s, flt, limit, offset)
            rows = [api.Ticket(**api.ticket_fields(settings.base_url, t)) for t in items]
            return {"items": [strawberry.asdict(r) for r in rows], "total": total}

    @mcp.tool()
    def get_ticket(ticket_id: int) -> Out:
        """One ticket with its history (comments included), watchers and reminders."""
        with session() as (s, _):
            return detail(s, ticket_id)

    @mcp.tool()
    def create_ticket(
        title: str,
        description: Markdown = "",
        status: Status = Status.new,
        priority: Priority = Priority.medium,
        category_id: int | None = None,
        # a default that is not a user id, so that an omitted value differs from null
        assignee_id: int | None = Field(
            default_factory=lambda: strawberry.UNSET, description="default: you; null: nobody"
        ),
        tags: TagNames = [],  # noqa: B006  (never mutated; the schema needs the default)
    ) -> Out:
        """Create a ticket. The assignee is emailed."""
        with session() as (s, user):
            data: tickets.TicketPatch = {
                "title": title,
                "description": description,
                "status": status,
                "priority": priority,
                "category_id": category_id,
                "tags": tags,
            }
            if assignee_id is not strawberry.UNSET:
                data["assignee_id"] = assignee_id
            return detail(s, tickets.create_ticket(s, user, data).id)

    @mcp.tool()
    def update_ticket(ticket_id: int, changes: TicketChanges) -> Out:
        """Change some fields of a ticket. Watchers are emailed; a new assignee also becomes a
        watcher."""
        with session() as (s, user):
            patch = changes.model_dump(exclude_unset=True)
            tickets.update_ticket(s, user, ticket_id, cast(tickets.TicketPatch, patch))
            return detail(s, ticket_id)

    @mcp.tool()
    def add_comment(
        ticket_id: int, body: Annotated[str, Field(description="plain text, not Markdown")]
    ) -> Out:
        """Add a comment. It is emailed to the watchers and cannot be edited or deleted."""
        with session() as (s, user):
            event = tickets.add_comment(s, user, ticket_id, body)
            return strawberry.asdict(api.TicketEvent.of(event))

    @mcp.tool()
    def add_watcher(ticket_id: int, user_id: UserId) -> Out:
        """Keep a person informed about the ticket by email."""
        with session() as (s, user):
            watchers.add_watcher(s, user, ticket_id, user_id)
            return detail(s, ticket_id)

    @mcp.tool()
    def remove_watcher(ticket_id: int, user_id: UserId) -> Out:
        """Stop informing a person about the ticket."""
        with session() as (s, user):
            watchers.remove_watcher(s, user, ticket_id, user_id)
            return detail(s, ticket_id)

    @mcp.tool()
    def set_reminder(
        ticket_id: int,
        remind_at: Annotated[
            datetime, Field(description="ISO 8601 with UTC offset, e.g. 2027-01-15T08:00:00+01:00")
        ],
        note: str = "",
    ) -> Out:
        """Email a reminder to whoever is assigned at that time, otherwise to the token owner."""
        with session() as (s, user):
            utc = aware_to_utc(remind_at)
            reminder = reminders.set_reminder(s, user, ticket_id, utc, note)
            return strawberry.asdict(api.Reminder.of(s, reminder))

    @mcp.tool()
    def delete_reminder(reminder_id: int) -> str:
        """Delete a reminder, whoever set it."""
        with session() as (s, user):
            reminders.delete_reminder(s, user, reminder_id)
            return "deleted"

    return mcp
