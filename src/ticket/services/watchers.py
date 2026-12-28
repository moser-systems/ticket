from sqlalchemy.orm import Session

from ticket.db.models import User
from ticket.domain import EventKind
from ticket.services.auth import get_active_user
from ticket.services.outbox import drop_updates
from ticket.services.tickets import lock_ticket, record_event


def add_watcher(s: Session, actor: User, ticket_id: int, user_id: int) -> None:
    ticket = lock_ticket(s, ticket_id)
    user = get_active_user(s, user_id)
    if user not in ticket.watchers:
        ticket.watchers.append(user)
        record_event(s, ticket, actor, EventKind.watcher_added, new=user.name)


def remove_watcher(s: Session, actor: User, ticket_id: int, user_id: int) -> None:
    ticket = lock_ticket(s, ticket_id)
    user = next((u for u in ticket.watchers if u.id == user_id), None)
    if user is not None:
        ticket.watchers.remove(user)
        record_event(s, ticket, actor, EventKind.watcher_removed, old=user.name)
        drop_updates(s, ticket_id, user_id)
