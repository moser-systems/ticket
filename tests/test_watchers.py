import pytest

from ticket.domain import NotFound, ValidationFailed
from ticket.services.tickets import timeline, update_ticket
from ticket.services.watchers import add_watcher, remove_watcher


def test_reporter_can_be_removed_as_watcher(db, anna, ben, ticket):
    remove_watcher(db, anna, ticket.id, ben.id)
    assert ben not in ticket.watchers and ticket.reporter == ben
    e = timeline(db, ticket.id)[-1]
    assert (e.kind, e.old, e.actor_id) == ("watcher_removed", "Ben", anna.id)


def test_add_and_remove_are_idempotent(db, anna, ben, ticket):
    add_watcher(db, ben, ticket.id, anna.id)
    add_watcher(db, ben, ticket.id, anna.id)
    remove_watcher(db, ben, ticket.id, anna.id)
    remove_watcher(db, ben, ticket.id, anna.id)
    assert [e.kind for e in timeline(db, ticket.id)] == [
        "created",
        "watcher_added",
        "watcher_removed",
    ]


def test_deactivated_user_cannot_be_added_but_removed(db, ben, anna, ticket):
    add_watcher(db, ben, ticket.id, anna.id)
    anna.active = False
    remove_watcher(db, ben, ticket.id, anna.id)
    assert ticket.watchers == [ben]
    with pytest.raises(ValidationFailed):
        add_watcher(db, ben, ticket.id, anna.id)


def test_assignee_who_watches_is_not_added_twice(db, ben, ticket):
    update_ticket(db, ben, ticket.id, {"assignee_id": ben.id})
    assert ticket.watchers == [ben]
    assert [e.kind for e in timeline(db, ticket.id)] == ["created", "assignee"]


def test_unknown_ticket(db, ben):
    with pytest.raises(NotFound):
        add_watcher(db, ben, 99, ben.id)
