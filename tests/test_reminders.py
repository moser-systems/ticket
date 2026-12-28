from datetime import timedelta

import pytest

from ticket.db.session import make_session_factory
from ticket.domain import NotFound, Status, ValidationFailed
from ticket.services.mail import PermanentFailure
from ticket.services.outbox import failed_emails, retry_email
from ticket.services.reminders import (
    delete_reminder,
    delivery,
    failed_reminders,
    list_reminders,
    set_reminder,
)
from ticket.services.tickets import timeline, update_ticket
from ticket.timeutil import utcnow


def soon():
    return utcnow() + timedelta(minutes=30)


@pytest.fixture
def reminder(db, ben, ticket):
    r = set_reminder(db, ben, ticket.id, soon(), "call\nback")
    db.commit()
    return r


@pytest.mark.parametrize(
    "case,expected",
    [
        ("assigned", ["anna@example.com"]),
        ("reassigned", ["carl@example.com"]),
        ("unassigned", ["ben@example.com"]),
        ("assignee_deactivated", ["ben@example.com"]),
        ("both_deactivated", []),
    ],
)
def test_reminder_recipient(db, run, ben, anna, carl, ticket, reminder, case, expected):
    if case != "unassigned":
        update_ticket(db, anna, ticket.id, {"assignee_id": anna.id})
    if case == "reassigned":
        update_ticket(db, carl, ticket.id, {"assignee_id": carl.id})
    if case.endswith("deactivated"):
        anna.active = False
    if case == "both_deactivated":
        ben.active = False
    msgs = [m for m in run(31) if m["Subject"].startswith("Reminder: ")]
    assert [m["To"] for m in msgs] == expected
    state = "sent" if expected else "skipped"
    assert delivery(db, reminder) == (state, None)
    assert ("reminder_sent" in [e.kind for e in timeline(db, ticket.id)]) == bool(expected)


def test_not_sent_early_and_only_once(db, run, reminder):
    assert run(29) == []
    assert delivery(db, reminder) == ("pending", None)
    [msg] = run(31)
    assert "call back" in msg.get_content() and "Status: New" in msg.get_content()
    assert run(60) == []


def test_reminder_history(db, run, ben, ticket, reminder):
    other = set_reminder(db, ben, ticket.id, soon())
    delete_reminder(db, ben, other.id)
    run(31)
    events = [(e.kind, e.actor_id) for e in timeline(db, ticket.id)][1:]
    assert events == [
        ("reminder_set", ben.id),
        ("reminder_set", ben.id),
        ("reminder_deleted", ben.id),
        ("reminder_sent", None),
    ]
    assert timeline(db, ticket.id)[-1].new == "Ben"


def test_closed_ticket_still_reminds(db, run, ben, ticket, reminder):
    update_ticket(db, ben, ticket.id, {"status": Status.closed})
    [msg] = run(31)
    assert "Status: Closed" in msg.get_content()


def test_past_reminder_rejected(db, ben, ticket):
    with pytest.raises(ValidationFailed):
        set_reminder(db, ben, ticket.id, utcnow() - timedelta(minutes=1))


def test_reminder_needs_mail(engine, ben, ticket):
    with make_session_factory(engine, mail_enabled=False)() as s, pytest.raises(ValidationFailed):
        set_reminder(s, s.merge(ben), ticket.id, soon())


def test_note_limit_and_unknown_ids(db, ben, ticket):
    with pytest.raises(ValidationFailed):
        set_reminder(db, ben, ticket.id, soon(), "x" * 501)
    with pytest.raises(NotFound):
        set_reminder(db, ben, 99, soon())
    with pytest.raises(NotFound):
        delete_reminder(db, ben, 99)


def test_failed_reminder_is_reported_to_its_creator(db, run, sender, ben, anna, ticket, reminder):
    update_ticket(db, anna, ticket.id, {"assignee_id": anna.id})
    sender.fail["anna@example.com"] = PermanentFailure("unknown user")
    run(31)
    assert delivery(db, reminder) == ("failed", "unknown user")
    assert failed_reminders(db, ben) == [reminder] and failed_reminders(db, anna) == []
    sender.fail.clear()
    [row] = failed_emails(db, ticket.id)
    retry_email(db, anna, row.id)
    assert delivery(db, reminder) == ("sending", None) and failed_reminders(db, ben) == []
    assert len(run()) == 1


def test_deleting_a_failed_reminder_dismisses_it(db, run, sender, ben, ticket, reminder):
    sender.fail["ben@example.com"] = PermanentFailure("unknown user")
    run(31)
    delete_reminder(db, ben, reminder.id)
    db.commit()
    assert failed_reminders(db, ben) == [] and list_reminders(db, ticket.id) == []
    assert failed_emails(db, ticket.id) == []
