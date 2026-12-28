"""Posts every history event to WEBHOOK_URL, for example an n8n workflow. Events are queued with the
change itself (services/tickets.py) and deleted once accepted."""

import logging
from datetime import datetime, timedelta
from typing import Any

import httpx
import strawberry
from pydantic_core import to_jsonable_python
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ticket import graphql_api as api
from ticket.config import Settings
from ticket.db.models import TicketEvent, WebhookEvent

log = logging.getLogger(__name__)
# httpx logs every request with its full address, which can work like a password (n8n)
logging.getLogger("httpx").setLevel(logging.WARNING)

TIMEOUT = 10
RETRY_AFTER = timedelta(minutes=15)
GIVE_UP_AFTER = timedelta(hours=24)


def make_client(settings: Settings, transport: httpx.BaseTransport | None = None) -> httpx.Client:
    token = settings.webhook_token
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return httpx.Client(headers=headers, timeout=TIMEOUT, transport=transport)


def _body(settings: Settings, event: TicketEvent) -> Any:
    fields = strawberry.asdict(api.TicketEvent.of(event))
    ticket = api.Ticket(**api.ticket_fields(settings.base_url, event.ticket))
    return to_jsonable_python(
        {"id": fields.pop("id"), "event": fields.pop("kind")}
        | fields
        | {"ticket": strawberry.asdict(ticket)}
    )


def _send_next(s: Session, client: httpx.Client, settings: Settings, now: datetime) -> bool:
    """Tries one due event; False if there is none. The row stays locked meanwhile, so other
    replicas skip it."""
    query = (
        select(WebhookEvent)
        .where(WebhookEvent.next_attempt_at <= now)
        .order_by(WebhookEvent.event_id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    row = s.scalars(query).first()
    if row is None:
        return False
    if row.event.created_at < now - GIVE_UP_AFTER:
        log.error("webhook: gave up on event %s", row.event_id)
        s.delete(row)
        return True
    error = None
    try:
        response = client.post(settings.webhook_url, json=_body(settings, row.event))
        if not response.is_success:
            error = f"HTTP {response.status_code}"
    except httpx.ConnectError, httpx.ConnectTimeout:
        raise  # affects every event
    except Exception as e:  # must not block the events behind it
        error = repr(e)
    if error is None:
        s.delete(row)
    else:
        log.warning("webhook: event %s failed, retrying later: %s", row.event_id, error)
        row.next_attempt_at = now + RETRY_AFTER
    return True


def send_due(
    session_factory: sessionmaker[Session], client: httpx.Client, settings: Settings, now: datetime
) -> None:
    """Posts all due events, oldest first, one transaction each."""
    try:
        while True:
            with session_factory.begin() as s:
                if not _send_next(s, client, settings, now):
                    return
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        log.warning("webhook: server unavailable, retrying later: %r", e)
