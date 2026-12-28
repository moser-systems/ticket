from datetime import timedelta

import pytest

from ticket.db.models import User
from ticket.domain import EventKind, NotFound, Priority, Status, ValidationFailed
from ticket.services.catalog import create_category, update_category
from ticket.services.tickets import (
    TicketFilter,
    add_comment,
    create_ticket,
    get_ticket,
    list_tickets,
    timeline,
    update_ticket,
)


def kinds(db, ticket):
    return [e.kind for e in timeline(db, ticket.id)]


def titles(db, **flt):
    return [t.title for t in list_tickets(db, TicketFilter(**flt))[0]]


def test_title_only_defaults(db, ben):
    t = create_ticket(db, ben, {"title": "Printer\r\n offline"})
    assert (t.title, t.status, t.priority) == ("Printer offline", "new", "medium")
    assert t.reporter == ben and t.watchers == [ben]
    assert kinds(db, t) == ["created"]


@pytest.mark.parametrize("data", [{}, {"title": " \n "}, {"title": None}, {"title": "x" * 201}])
def test_title_is_required_and_limited(db, ben, data):
    with pytest.raises(ValidationFailed):
        create_ticket(db, ben, data)


def test_new_ticket_is_assigned_to_its_reporter(db, ben, anna):
    assert create_ticket(db, ben, {"title": "t"}).assignee is ben
    assert create_ticket(db, ben, {"title": "t", "assignee_id": None}).assignee is None
    assert create_ticket(db, ben, {"title": "t", "assignee_id": anna.id}).assignee is anna


def test_create_with_everything(db, ben, anna, admin):
    c = create_category(db, admin, "Hardware")
    t = create_ticket(
        db,
        ben,
        {
            "title": "t",
            "description": "**bold**",
            "status": Status.planned,
            "priority": Priority.urgent,
            "category_id": c.id,
            "assignee_id": anna.id,
            "tags": ["b", "a"],
        },
    )
    db.commit()
    db.expire_all()
    assert (t.description, t.status, t.priority) == ("**bold**", "planned", "urgent")
    assert t.category == c and t.assignee == anna
    assert [x.name for x in t.tags] == ["a", "b"]
    assert t.watchers == [anna, ben]
    assert kinds(db, t) == ["created", "watcher_added"]


def test_update_records_old_and_new(db, ben, ticket):
    update_ticket(db, ben, ticket.id, {"status": Status.closed})
    e = timeline(db, ticket.id)[-1]
    assert (e.kind, e.old, e.new, e.actor_id) == ("status", "new", "closed", ben.id)


def test_every_change_is_recorded(db, ben, anna, admin, ticket):
    c = create_category(db, admin, "Hardware")
    update_ticket(db, ben, ticket.id, {"tags": ["old"]})
    before = len(timeline(db, ticket.id))
    update_ticket(
        db,
        ben,
        ticket.id,
        {
            "title": "New title",
            "description": "text",
            "priority": Priority.low,
            "category_id": c.id,
            "assignee_id": anna.id,
            "tags": ["new"],
        },
    )
    events = {e.kind: (e.old, e.new) for e in timeline(db, ticket.id)[before:]}
    assert events == {
        "title": ("Printer offline", "New title"),
        "description": ("", "text"),
        "priority": ("medium", "low"),
        "category": (None, "Hardware"),
        "assignee": (None, "Anna"),
        "watcher_added": (None, "Anna"),
        "tag_added": (None, "new"),
        "tag_removed": ("old", None),
    }


def test_unchanged_value_writes_no_event(db, ben, ticket):
    updated = ticket.updated_at = ticket.updated_at - timedelta(hours=1)
    db.commit()
    same = {
        "title": ticket.title,
        "description": "",
        "status": ticket.status,
        "priority": ticket.priority,
        "category_id": None,
        "assignee_id": None,
        "tags": [],
    }
    update_ticket(db, ben, ticket.id, same)
    assert kinds(db, ticket) == ["created"] and ticket.updated_at == updated


def test_tag_case_change_is_no_change(db, ben, ticket):
    update_ticket(db, ben, ticket.id, {"tags": ["Printer"]})
    before = kinds(db, ticket)
    update_ticket(db, ben, ticket.id, {"tags": ["printer"]})
    assert kinds(db, ticket) == before


def test_omitted_keeps_null_clears(db, ben, anna, ticket):
    update_ticket(db, ben, ticket.id, {"assignee_id": anna.id})
    update_ticket(db, ben, ticket.id, {"title": "New"})
    assert ticket.assignee == anna
    update_ticket(db, ben, ticket.id, {"assignee_id": None})
    assert ticket.assignee is None and anna in ticket.watchers


@pytest.mark.parametrize("field", ["title", "status", "priority", "description", "tags"])
def test_required_fields_cannot_be_null(db, ben, ticket, field):
    with pytest.raises(ValidationFailed):
        update_ticket(db, ben, ticket.id, {field: None})


@pytest.mark.parametrize("patch", [{"status": "x"}, {"priority": "x"}, {"category_id": 99}])
def test_unknown_values_rejected(db, ben, ticket, patch):
    with pytest.raises(ValidationFailed):
        update_ticket(db, ben, ticket.id, patch)


def test_deactivated_user_cannot_be_assigned(db, ben, ticket, make_user):
    with pytest.raises(ValidationFailed):
        update_ticket(db, ben, ticket.id, {"assignee_id": make_user("Gone", active=False).id})


def test_assignee_deactivated_later_does_not_block_other_changes(db, ben, anna, ticket):
    update_ticket(db, ben, ticket.id, {"assignee_id": anna.id})
    anna.active = False
    update_ticket(db, ben, ticket.id, {"title": "New", "assignee_id": anna.id})
    assert ticket.title == "New"


def test_unknown_ticket(db, ben):
    for call in (
        lambda: get_ticket(db, 99),
        lambda: update_ticket(db, ben, 99, {"title": "x"}),
        lambda: add_comment(db, ben, 99, "x"),
    ):
        with pytest.raises(NotFound):
            call()


def test_comment(db, ben, ticket):
    ticket.updated_at -= timedelta(hours=1)
    db.commit()
    before = ticket.updated_at
    e = add_comment(db, ben, ticket.id, " two\nlines ")
    assert (e.kind, e.new) == (EventKind.comment, "two\nlines")
    assert ticket.updated_at > before
    with pytest.raises(ValidationFailed):
        add_comment(db, ben, ticket.id, "  \n")


def test_overlong_text_rejected(db, ben, ticket):
    with pytest.raises(ValidationFailed, match="20000"):
        add_comment(db, ben, ticket.id, "x" * 20_001)
    with pytest.raises(ValidationFailed, match="20000"):
        update_ticket(db, ben, ticket.id, {"description": "x" * 20_001})


def test_long_unicode_text_is_stored(db, ben, ticket):
    update_ticket(db, ben, ticket.id, {"description": "😀" * 20_000})
    db.commit()
    db.expire_all()
    assert ticket.description == "😀" * 20_000


def test_rename_keeps_history_text(db, ben, admin, ticket):
    c = create_category(db, admin, "Hardware")
    update_ticket(db, ben, ticket.id, {"category_id": c.id})
    update_category(db, admin, c.id, name="Devices")
    assert timeline(db, ticket.id)[-1].new == "Hardware"


def test_rollback_leaves_no_event(db, ben, ticket):
    update_ticket(db, ben, ticket.id, {"status": Status.closed})
    db.rollback()
    assert kinds(db, ticket) == ["created"]


def test_old_value_is_the_committed_one(db, factory, ben, ticket):
    assert ticket.status == "new"  # loaded here, then changed elsewhere
    with factory() as other:
        actor = other.get_one(User, ben.id)
        update_ticket(other, actor, ticket.id, {"status": Status.planned, "tags": ["x"]})
        other.commit()
    db.rollback()
    update_ticket(db, ben, ticket.id, {"status": Status.closed, "tags": ["x"]})
    assert [(e.kind, e.old) for e in timeline(db, ticket.id)][-1] == ("status", "planned")


def test_search_literals(db, ben):
    for title in ("100% sure", "100 sure", "a_b", "axb"):
        create_ticket(db, ben, {"title": title})
    assert titles(db, query="100%") == ["100% sure"]
    assert titles(db, query="A_B") == ["a_b"]


def test_search_description_and_number(db, ben):
    a = create_ticket(db, ben, {"title": "one", "description": "toner empty"})
    create_ticket(db, ben, {"title": "two"})
    assert titles(db, query="toner") == ["one"]
    assert titles(db, query=f"#{a.id}") == ["one"] == titles(db, query=str(a.id))
    assert titles(db, query="9" * 40) == []


def test_filters(db, ben, anna, admin):
    c = create_category(db, admin, "Hardware")
    create_ticket(db, ben, {"title": "cat", "category_id": c.id})
    create_ticket(db, ben, {"title": "tag", "tags": ["printer", "x"]})
    create_ticket(db, ben, {"title": "anna", "assignee_id": anna.id})
    create_ticket(db, ben, {"title": "low", "priority": Priority.low})
    create_ticket(db, ben, {"title": "closed", "status": Status.closed})
    assert titles(db, category_id=c.id) == ["cat"]
    assert titles(db, tag="Printer") == ["tag"]
    assert titles(db, assignee_id=anna.id) == ["anna"]
    assert titles(db, priority=Priority.low) == ["low"]
    assert "closed" not in titles(db)
    assert titles(db, statuses=[Status.closed]) == ["closed"]
    assert len(titles(db, statuses=list(Status))) == 5


def test_sort_order(db, ben):
    a = create_ticket(db, ben, {"title": "older"})
    create_ticket(db, ben, {"title": "newer"})
    create_ticket(db, ben, {"title": "low", "priority": Priority.low})
    create_ticket(db, ben, {"title": "high", "priority": Priority.high})
    create_ticket(db, ben, {"title": "urgent", "priority": Priority.urgent})
    a.updated_at -= timedelta(hours=1)
    assert titles(db) == ["urgent", "high", "newer", "older", "low"]


def test_total_ignores_limit(db, ben):
    for i in range(3):
        create_ticket(db, ben, {"title": str(i)})
    items, total = list_tickets(db, TicketFilter(), limit=1, offset=1)
    assert ([t.title for t in items], total) == (["1"], 3)


def test_browser_line_endings_are_no_change(db, ben, ticket):
    update_ticket(db, ben, ticket.id, {"description": "a\nb"})
    before = kinds(db, ticket)
    update_ticket(db, ben, ticket.id, {"description": "a\r\nb"})
    assert kinds(db, ticket) == before
