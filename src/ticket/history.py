"""Readable text for history events, in the current locale."""

from datetime import datetime

from ticket import i18n
from ticket.db.models import TicketEvent
from ticket.domain import EventKind, Priority, Status
from ticket.i18n import gettext as _
from ticket.timeutil import utc_to_local


def local_time(value: datetime, tz: str) -> str:
    return utc_to_local(value, tz).strftime(_("%Y-%m-%d %H:%M"))


def describe(event: TicketEvent, tz: str) -> str:
    old, new = event.old or "–", event.new or "–"
    match event.kind:
        case EventKind.created:
            return _("Ticket created")
        case EventKind.comment:
            return new
        case EventKind.title:
            return f"{_('Title')}: {old} → {new}"
        case EventKind.description:
            return _("Description changed")
        case EventKind.status:
            return f"{_('Status')}: {i18n.label(Status(old))} → {i18n.label(Status(new))}"
        case EventKind.priority:
            return f"{_('Priority')}: {i18n.label(Priority(old))} → {i18n.label(Priority(new))}"
        case EventKind.category:
            return f"{_('Category')}: {old} → {new}"
        case EventKind.assignee:
            return f"{_('Assignee')}: {old} → {new}"
        case EventKind.tag_added:
            return f"{_('Tag added')}: {new}"
        case EventKind.tag_removed:
            return f"{_('Tag removed')}: {old}"
        case EventKind.watcher_added:
            return f"{_('Watcher added')}: {new}"
        case EventKind.watcher_removed:
            return f"{_('Watcher removed')}: {old}"
        case EventKind.reminder_set:  # reminder times are stored as ISO UTC
            return f"{_('Reminder set')}: {local_time(datetime.fromisoformat(new), tz)}"
        case EventKind.reminder_deleted:
            return f"{_('Reminder deleted')}: {local_time(datetime.fromisoformat(old), tz)}"
        case EventKind.reminder_sent:
            return f"{_('Reminder sent to')}: {new}"
