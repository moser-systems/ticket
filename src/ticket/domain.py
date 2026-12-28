from enum import StrEnum

TITLE_MAX = 200
NAME_MAX = 100
NOTE_MAX = 500
TEXT_MAX = 20_000


class Role(StrEnum):
    member = "member"
    admin = "admin"


class Status(StrEnum):
    new = "new"
    in_progress = "in_progress"
    waiting_for_response = "waiting_for_response"
    planned = "planned"
    closed = "closed"


class Priority(StrEnum):
    """Most important first; lists sort in this order."""

    urgent = "urgent"
    high = "high"
    medium = "medium"
    low = "low"


class Color(StrEnum):
    """Tabler's named colors, in the order new categories get them suggested."""

    purple = "purple"
    teal = "teal"
    pink = "pink"
    green = "green"
    indigo = "indigo"
    yellow = "yellow"
    cyan = "cyan"
    lime = "lime"
    azure = "azure"
    blue = "blue"
    orange = "orange"
    red = "red"


class EventKind(StrEnum):
    created = "created"
    comment = "comment"
    title = "title"  # type: ignore[assignment]  # shadows str.title
    description = "description"
    status = "status"
    priority = "priority"
    category = "category"
    assignee = "assignee"
    tag_added = "tag_added"
    tag_removed = "tag_removed"
    watcher_added = "watcher_added"
    watcher_removed = "watcher_removed"
    reminder_set = "reminder_set"
    reminder_deleted = "reminder_deleted"
    reminder_sent = "reminder_sent"


class DomainError(Exception):
    """Base of all errors a user can cause; the message is safe to show."""


class NotFound(DomainError): ...


class PermissionDenied(DomainError): ...


class ConflictError(DomainError): ...


class ValidationFailed(DomainError):
    def __init__(self, *errors: str) -> None:
        super().__init__("; ".join(errors))
        self.errors = list(errors)
