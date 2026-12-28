from enum import StrEnum
from typing import Self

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


class Msg(str):
    """English message that remembers its catalog id and values, so the web UI can translate it."""

    template: str
    params: dict[str, object]

    def __new__(cls, template: str, **params: object) -> Self:
        self = super().__new__(cls, template % params if params else template)
        self.template, self.params = template, params
        return self


class DomainError(Exception):
    """Base of all errors a user can cause; the messages are safe to show."""

    def __init__(self, *errors: str) -> None:
        super().__init__("; ".join(errors))
        self.errors = list(errors)


class NotFound(DomainError): ...


class PermissionDenied(DomainError): ...


class ConflictError(DomainError): ...


class ValidationFailed(DomainError): ...


def parse_id(value: str) -> int | None:
    """A number typed by a user or taken from a link; None if it cannot be an id."""
    return int(value) if value.isdecimal() and len(value) < 10 else None


def clean_line(value: str, limit: int) -> str:
    """One-line text: whitespace runs, including line breaks, become single spaces."""
    value = " ".join(value.split())
    if not value:
        raise ValidationFailed(Msg("a title or name must not be empty"))
    return check_length(value, limit)


def clean_text(value: str) -> str:
    """Multi-line text; browsers submit CRLF line endings."""
    return check_length(value.replace("\r\n", "\n").strip(), TEXT_MAX)


def check_length(value: str, limit: int) -> str:
    if len(value) > limit:
        raise ValidationFailed(Msg("at most %(max)s characters allowed", max=limit))
    return value
