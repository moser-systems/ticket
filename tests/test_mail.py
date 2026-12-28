import smtplib
import threading

import pytest
from sqlalchemy import select

from ticket.db.models import OutboxEmail
from ticket.db.session import make_session_factory
from ticket.domain import Priority, Status, ValidationFailed
from ticket.services import mail
from ticket.services.auth import set_active
from ticket.services.catalog import create_category
from ticket.services.mail import (
    PermanentFailure,
    ServerUnavailable,
    SmtpSender,
    TemporaryFailure,
    run_once,
)
from ticket.services.outbox import failed_emails, retry_email
from ticket.services.tickets import add_comment, create_ticket, get_ticket, update_ticket
from ticket.services.watchers import add_watcher, remove_watcher
from ticket.timeutil import utcnow

DAY = 24 * 60


@pytest.fixture
def watched(db, ben, anna, ticket):
    """Reported by Ben, also watched by Anna."""
    add_watcher(db, ben, ticket.id, anna.id)
    db.commit()
    return ticket


def test_quick_changes_become_one_email(db, run, ben, anna, watched):
    update_ticket(db, ben, watched.id, {"status": Status.planned})
    update_ticket(db, ben, watched.id, {"priority": Priority.high})
    assert run(minutes=1) == []
    [msg] = run(minutes=3)
    assert msg["To"] == anna.email
    assert msg["Subject"] == f"[#{watched.id}] Printer offline"
    text = msg.get_content()
    assert "New → Planned" in text and "Medium → High" in text and "Ben" in text
    assert f"http://localhost:8000/tickets/{watched.id}" in text
    assert msg["Date"] and msg["Message-ID"] and msg["Auto-Submitted"] == "auto-generated"
    assert run(minutes=10) == []


def test_no_email_for_own_action(db, run, ben, ticket):
    add_comment(db, ben, ticket.id, "done")
    assert run(minutes=3) == []


def test_comment_and_description_text_are_included(db, run, ben, watched):
    add_comment(db, ben, watched.id, "line one\nline two")
    update_ticket(db, ben, watched.id, {"description": "**bold**"})
    [msg] = run(minutes=3)
    assert "line two" in msg.get_content() and "**bold**" in msg.get_content()


def test_each_ticket_gets_its_own_email(db, run, ben, anna, watched):
    other = create_ticket(db, ben, {"title": "other"})
    add_watcher(db, ben, other.id, anna.id)
    add_comment(db, ben, other.id, "a")
    add_comment(db, ben, watched.id, "b")
    assert len(run(minutes=3)) == 2


def test_unmailed_kinds(db, run, ben, admin, watched):
    c = create_category(db, admin, "Hardware")
    update_ticket(db, ben, watched.id, {"category_id": c.id, "tags": ["x"]})
    add_watcher(db, ben, watched.id, admin.id)
    assert run(minutes=3) == []


def test_assignee_learns_about_assignment(db, run, ben, anna, ticket):
    update_ticket(db, ben, ticket.id, {"assignee_id": anna.id})
    [msg] = run(minutes=3)
    assert msg["To"] == anna.email and "Anna" in msg.get_content()


def test_create_notifies_only_assignee(db, run, ben, anna):
    create_ticket(db, ben, {"title": "a"})
    create_ticket(db, ben, {"title": "b", "assignee_id": ben.id})
    create_ticket(db, ben, {"title": "c", "assignee_id": anna.id, "description": "why"})
    [msg] = run(minutes=3)
    assert msg["To"] == anna.email and "why" in msg.get_content()


def test_removed_watcher_gets_nothing(db, run, ben, anna, watched):
    add_comment(db, ben, watched.id, "x")
    remove_watcher(db, ben, watched.id, anna.id)
    assert run(minutes=3) == []


def test_deactivated_watcher_gets_nothing(db, run, ben, anna, admin, watched):
    add_comment(db, ben, watched.id, "before")
    set_active(db, admin, anna.id, False)
    add_comment(db, ben, watched.id, "after")
    assert run(minutes=3) == []


@pytest.mark.parametrize(("chosen", "browser"), [("de", "en"), (None, "de")])
def test_email_in_recipient_language(db, run, ben, make_user, ticket, chosen, browser):
    german = make_user("Greta", locale=chosen)
    german.browser_locale = browser
    add_watcher(db, ben, ticket.id, german.id)
    update_ticket(db, ben, ticket.id, {"status": Status.closed})
    [msg] = run(minutes=3)
    assert "Neu → Geschlossen" in msg.get_content()


def test_nothing_is_queued_without_mail(db, engine, ben, watched):
    with make_session_factory(engine, mail_enabled=False)() as s:
        add_comment(s, s.merge(ben), watched.id, "x")
        s.commit()
        assert s.scalars(select(OutboxEmail)).all() == []


@pytest.fixture
def two_due(db, ben, anna, carl, ticket):
    """Carl's comment is due for Anna and Ben."""
    add_watcher(db, ben, ticket.id, anna.id)
    add_comment(db, carl, ticket.id, "x")
    db.commit()
    return ticket


@pytest.mark.parametrize("error", [TemporaryFailure("full"), PermanentFailure("unknown")])
def test_one_bad_recipient_does_not_block(two_due, sender, run, error):
    sender.fail["anna@example.com"] = error
    assert [m["To"] for m in run(3)] == ["ben@example.com"]


def test_outage_marks_nothing_failed(two_due, sender, run, db):
    sender.fail_all = ServerUnavailable("down")
    assert run(3) == [] == run(2 * DAY)
    assert failed_emails(db, two_due.id) == []
    sender.fail_all = None
    assert len(run(3)) == 2


def test_temporary_failure_is_retried_then_given_up(two_due, sender, run, db):
    sender.fail["anna@example.com"] = TemporaryFailure("mailbox full")
    run(3)
    assert failed_emails(db, two_due.id) == []
    run(DAY - 30)
    assert failed_emails(db, two_due.id) == []
    run(DAY - 5)  # the next attempt would come after 24 h
    [row] = failed_emails(db, two_due.id)
    assert (row.user.name, row.error) == ("Anna", "mailbox full")


def test_temporary_failure_waits_before_retry(two_due, sender, run):
    sender.fail["anna@example.com"] = TemporaryFailure("later")
    run(3)
    sender.fail.clear()
    assert run(10) == []
    assert [m["To"] for m in run(19)] == ["anna@example.com"]


def test_retry_failed_email(two_due, sender, run, db, ben, carl):
    add_comment(db, carl, two_due.id, "second")
    sender.fail["anna@example.com"] = PermanentFailure("unknown")
    run(3)
    [row] = failed_emails(db, two_due.id)  # one entry per person, not per change
    sender.fail.clear()
    retry_email(db, ben, row.id)
    [msg] = run()
    assert "second" in msg.get_content() and "x" in msg.get_content()
    assert failed_emails(db, two_due.id) == []


def test_retry_refuses_deactivated_recipient(two_due, sender, run, db, ben, anna):
    sender.fail["anna@example.com"] = PermanentFailure("unknown")
    run(3)
    [row] = failed_emails(db, two_due.id)
    anna.active = False
    with pytest.raises(ValidationFailed):
        retry_email(db, ben, row.id)


def test_render_error_does_not_block_queue(two_due, run, db, anna):
    anna.email = "anna@example.com\nBcc: x@example.com"
    assert [m["To"] for m in run(3)] == ["ben@example.com"]
    assert len(failed_emails(db, two_due.id)) == 1


def test_two_workers_send_once(db, factory, settings, sender, two_due):
    entered, release = threading.Event(), threading.Event()
    original = sender.send

    def slow(msg):
        entered.set()
        release.wait(timeout=5)
        original(msg)

    sender.send = slow
    now = utcnow() + mail.timedelta(minutes=3)
    first = threading.Thread(target=run_once, args=(factory, sender, settings, now))
    first.start()
    assert entered.wait(timeout=5)
    second = threading.Thread(target=run_once, args=(factory, sender, settings, now))
    second.start()
    release.set()
    first.join()
    second.join()
    assert sorted(m["To"] for m in sender.sent) == ["anna@example.com", "ben@example.com"]


REFUSED = {"a@example.com": (550, b"unknown user")}


@pytest.mark.parametrize(
    "error,expected",
    [
        (smtplib.SMTPRecipientsRefused(REFUSED), PermanentFailure),
        (smtplib.SMTPRecipientsRefused({"a": (451, b"greylisted")}), TemporaryFailure),
        (smtplib.SMTPDataError(554, b"spam"), PermanentFailure),
        (smtplib.SMTPDataError(451, b"later"), TemporaryFailure),
        (smtplib.SMTPNotSupportedError("SMTPUTF8"), PermanentFailure),
        (smtplib.SMTPSenderRefused(550, b"no", "x"), ServerUnavailable),
        (smtplib.SMTPServerDisconnected("gone"), ServerUnavailable),
        (TimeoutError("slow"), ServerUnavailable),
    ],
    ids=lambda v: getattr(v, "__name__", None),
)
def test_smtp_error_mapping(settings, monkeypatch, error, expected):
    class Fake:
        def __init__(self, *a, **kw): ...
        def starttls(self, **kw): ...
        def quit(self): ...
        def close(self): ...
        def send_message(self, msg):
            raise error

    monkeypatch.setattr(smtplib, "SMTP", Fake)
    with pytest.raises(expected):
        SmtpSender(settings).send(mail.EmailMessage())


@pytest.mark.parametrize(
    "error", [ConnectionRefusedError(), smtplib.SMTPAuthenticationError(535, b"no")]
)
def test_connection_problems_are_server_wide(settings, monkeypatch, error):
    def fail(*a, **kw):
        raise error

    monkeypatch.setattr(smtplib, "SMTP", fail)
    with pytest.raises(ServerUnavailable):
        SmtpSender(settings).send(mail.EmailMessage())


def test_error_while_closing_does_not_cause_a_resend(settings, monkeypatch):
    class Fake:
        def __init__(self, *a, **kw): ...
        def starttls(self, **kw): ...
        def send_message(self, msg): ...
        def close(self): ...
        def quit(self):
            raise TimeoutError

    monkeypatch.setattr(smtplib, "SMTP", Fake)
    SmtpSender(settings).send(mail.EmailMessage())


def test_closed_status_in_email(db, run, ben, watched):
    update_ticket(db, ben, watched.id, {"status": Status.closed})
    [msg] = run(3)
    assert "Status: Closed" in msg.get_content()
    assert get_ticket(db, watched.id).status == "closed"
