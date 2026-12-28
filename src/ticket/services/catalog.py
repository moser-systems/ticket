from collections.abc import Iterable, Iterator
from contextlib import contextmanager

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ticket.db.models import Category, Tag, Ticket, User, ticket_tags
from ticket.domain import (
    NAME_MAX,
    Color,
    ConflictError,
    Msg,
    NotFound,
    ValidationFailed,
    clean_line,
)
from ticket.services.auth import require_admin

# shown as priority badges, so categories get them suggested last
PRIORITY_COLORS = {Color.red, Color.orange, Color.blue}


@contextmanager
def _unique_name(s: Session) -> Iterator[None]:
    try:
        with s.begin_nested():
            yield
    except IntegrityError as e:
        raise ConflictError(Msg("this name is already in use")) from e


def suggest_color(s: Session) -> Color:
    """Least-used color; the priority colors only join once all others are taken."""
    rows = s.execute(select(Category.color, func.count()).group_by(Category.color))
    used = {color: n for color, n in rows}
    others = [c for c in Color if c not in PRIORITY_COLORS]
    choices = list(Color) if all(used.get(c) for c in others) else others
    return min(choices, key=lambda c: used.get(c, 0))  # ties: order of Color


def _color(value: str) -> Color:
    try:
        return Color(value)
    except ValueError as e:
        raise ValidationFailed(Msg("unknown color")) from e


def list_categories(s: Session) -> list[Category]:
    return list(s.scalars(select(Category).order_by(Category.name)))


def get_category(s: Session, category_id: int) -> Category:
    category = s.get(Category, category_id)
    if category is None:
        raise NotFound(Msg("category not found"))
    return category


def create_category(s: Session, actor: User, name: str, color: str | None = None) -> Category:
    require_admin(actor)
    category = Category(
        name=clean_line(name, NAME_MAX),
        color=suggest_color(s) if color is None else _color(color),
    )
    with _unique_name(s):
        s.add(category)
    return category


def update_category(
    s: Session, actor: User, category_id: int, name: str | None = None, color: str | None = None
) -> Category:
    """Omitted values stay unchanged."""
    require_admin(actor)
    category = get_category(s, category_id)
    new_name = category.name if name is None else clean_line(name, NAME_MAX)
    new_color = category.color if color is None else _color(color)
    with _unique_name(s):
        category.name, category.color = new_name, new_color
    return category


def delete_category(s: Session, actor: User, category_id: int) -> None:
    require_admin(actor)
    category = get_category(s, category_id)
    n = s.scalar(select(func.count()).where(Ticket.category_id == category_id))
    if n:
        raise ConflictError(Msg("this category is still used by %(n)s ticket(s)", n=n))
    try:
        with s.begin_nested():
            s.delete(category)
    except IntegrityError as e:  # a ticket got the category just now
        raise ConflictError(Msg("this category is still in use")) from e


def list_tags(s: Session) -> list[Tag]:
    return list(s.scalars(select(Tag).order_by(Tag.name)))


def get_tag(s: Session, tag_id: int) -> Tag:
    tag = s.get(Tag, tag_id)
    if tag is None:
        raise NotFound(Msg("tag not found"))
    return tag


def tag_usage(s: Session, tag_id: int) -> int:
    query = select(func.count()).select_from(ticket_tags).where(ticket_tags.c.tag_id == tag_id)
    return s.scalar(query) or 0


def get_or_create_tags(s: Session, names: Iterable[str]) -> list[Tag]:
    """Tags by name, ignoring case; missing ones are created."""
    tags: dict[int, Tag] = {}
    # same order in every session, whatever the case, or two of them could deadlock
    for name in sorted((clean_line(n, NAME_MAX) for n in names), key=str.casefold):
        query = select(Tag).where(Tag.name == name)
        tag = s.scalars(query).one_or_none()
        if tag is None:
            try:
                with s.begin_nested():
                    tag = Tag(name=name)
                    s.add(tag)
            except IntegrityError:  # someone else just created it
                tag = s.scalars(query).one()
        tags[tag.id] = tag
    return list(tags.values())


def rename_tag(s: Session, actor: User, tag_id: int, name: str) -> Tag:
    require_admin(actor)
    tag = get_tag(s, tag_id)
    new_name = clean_line(name, NAME_MAX)
    with _unique_name(s):
        tag.name = new_name
    return tag


def delete_tag(s: Session, actor: User, tag_id: int) -> None:
    """Also removes the tag from its tickets."""
    require_admin(actor)
    s.delete(get_tag(s, tag_id))
    s.flush()
