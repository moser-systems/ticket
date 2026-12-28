import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select

from ticket.db.models import WebhookEvent
from ticket.db.session import make_session_factory
from ticket.domain import Status
from ticket.services.reminders import set_reminder
from ticket.services.tickets import add_comment, create_ticket, update_ticket
from ticket.timeutil import utcnow
from ticket.webhook import make_client, send_due


class FakeN8n:
    def __init__(self):
        self.requests = []
        self.answer = lambda body: httpx.Response(200)

    def __call__(self, request):
        self.requests.append(request)
        return self.answer(json.loads(request.content))

    @property
    def bodies(self):
        return [json.loads(r.content) for r in self.requests]


@pytest.fixture
def n8n():
    return FakeN8n()


@pytest.fixture
def hooked(engine, factory):
    """Session of an app with a webhook."""
    with make_session_factory(engine, mail_enabled=True, webhook_enabled=True)() as s:
        yield s


@pytest.fixture
def send(factory, settings, n8n, hooked):
    """One round `minutes` from now; returns the bodies it posted."""
    settings.webhook_url = "https://n8n.example.com/webhook/ticket"
    settings.webhook_token = "s3cret"

    def do(minutes=0):
        hooked.commit()
        before = len(n8n.requests)
        with make_client(settings, httpx.MockTransport(n8n)) as client:
            send_due(factory, client, settings, utcnow() + timedelta(minutes=minutes))
        return n8n.bodies[before:]

    return do


def waiting(s):
    s.commit()
    return s.scalar(select(func.count()).select_from(WebhookEvent))


def test_event_is_posted_once(hooked, send, n8n, ben):
    ben = hooked.merge(ben)
    t = create_ticket(hooked, ben, {"title": "Printer", "tags": ["hw"]})
    [body] = send()
    assert body["event"] == "created" and body["actor"] == {
        "id": ben.id,
        "name": "Ben",
        "active": True,
    }
    assert body["ticket"]["id"] == t.id and body["ticket"]["tags"] == ["hw"]
    assert body["ticket"]["url"] == f"http://localhost:8000/tickets/{t.id}"
    assert body["created_at"].endswith("Z")
    assert ben.email not in n8n.requests[0].content.decode()
    assert str(n8n.requests[0].url) == "https://n8n.example.com/webhook/ticket"
    assert n8n.requests[0].headers["authorization"] == "Bearer s3cret"
    assert send() == [] and waiting(hooked) == 0


def test_changes_and_reminders_are_posted_in_order(hooked, send, ben):
    ben = hooked.merge(ben)
    t = create_ticket(hooked, ben, {"title": "t"})
    update_ticket(hooked, ben, t.id, {"status": Status.closed})
    add_comment(hooked, ben, t.id, "done")
    set_reminder(hooked, ben, t.id, utcnow() + timedelta(days=1))
    bodies = send()
    assert [b["event"] for b in bodies] == ["created", "status", "comment", "reminder_set"]
    assert (bodies[1]["old"], bodies[1]["new"]) == ("new", "closed")
    assert bodies[2]["new"] == "done"


def test_rolled_back_change_is_not_posted(hooked, send, ben):
    create_ticket(hooked, hooked.merge(ben), {"title": "t"})
    hooked.rollback()
    assert send() == []


def test_address_and_token_stay_out_of_the_log(hooked, send, n8n, caplog, ben):
    caplog.set_level("DEBUG")
    create_ticket(hooked, hooked.merge(ben), {"title": "t"})
    n8n.answer = lambda b: httpx.Response(500)
    assert len(send()) == 1
    assert "HTTP 500" in caplog.text
    assert "webhook/ticket" not in caplog.text and "s3cret" not in caplog.text


def test_no_authorization_without_token(settings, n8n):
    settings.webhook_url = "https://n8n.example.com/x"
    with make_client(settings, httpx.MockTransport(n8n)) as client:
        client.post(settings.webhook_url, json={})
    assert "authorization" not in n8n.requests[0].headers


@pytest.mark.parametrize("status", [302, 404, 500])
def test_refused_event_is_retried_and_does_not_block_others(hooked, send, n8n, ben, status):
    ben = hooked.merge(ben)
    create_ticket(hooked, ben, {"title": "bad"})
    create_ticket(hooked, ben, {"title": "good"})
    n8n.answer = lambda b: httpx.Response(status if b["ticket"]["title"] == "bad" else 200)
    assert [b["ticket"]["title"] for b in send()] == ["bad", "good"]
    assert send(minutes=1) == []
    n8n.answer = lambda b: httpx.Response(200)
    assert [b["ticket"]["title"] for b in send(minutes=16)] == ["bad"]
    assert waiting(hooked) == 0


def test_slow_answer_does_not_block_others(hooked, send, n8n, ben):
    ben = hooked.merge(ben)
    create_ticket(hooked, ben, {"title": "a"})
    create_ticket(hooked, ben, {"title": "b"})

    def slow(body):
        raise httpx.ReadTimeout("slow")

    n8n.answer = slow
    assert len(send()) == 2
    assert send(minutes=1) == []


def test_unreachable_server_stops_the_round(hooked, send, n8n, ben):
    ben = hooked.merge(ben)
    create_ticket(hooked, ben, {"title": "a"})
    create_ticket(hooked, ben, {"title": "b"})

    def down(body):
        raise httpx.ConnectError("refused")

    n8n.answer = down
    assert len(send()) == 1
    n8n.answer = lambda b: httpx.Response(204)
    assert [b["ticket"]["title"] for b in send()] == ["a", "b"]


def test_gives_up_after_a_day(hooked, send, caplog, ben):
    create_ticket(hooked, hooked.merge(ben), {"title": "t"})
    assert send(minutes=24 * 60 + 1) == []
    assert waiting(hooked) == 0
    assert "gave up" in caplog.text


def test_nothing_is_queued_without_webhook(db, ticket):
    assert waiting(db) == 0


def test_two_senders_post_once(hooked, factory, settings, send, n8n, ben):
    create_ticket(hooked, hooked.merge(ben), {"title": "t"})
    inner = []

    def answer(body):
        if not inner:  # a second replica runs while the first one is posting
            inner.append(True)
            with make_client(settings, httpx.MockTransport(n8n)) as client:
                send_due(factory, client, settings, utcnow())
        return httpx.Response(200)

    n8n.answer = answer
    assert len(send()) == 1
