import re
from datetime import datetime, timedelta

import pytest
from conftest import HX
from fastapi.testclient import TestClient
from sqlalchemy import select

from ticket.db.models import Ticket
from ticket.domain import Priority, Status
from ticket.services.auth import list_users
from ticket.services.catalog import create_category, get_or_create_tags, list_categories, list_tags
from ticket.services.mail import PermanentFailure
from ticket.services.outbox import failed_emails
from ticket.services.reminders import list_reminders, set_reminder
from ticket.services.tickets import (
    TicketFilter,
    add_comment,
    create_ticket,
    list_tickets,
    timeline,
    update_ticket,
)
from ticket.timeutil import utcnow


def test_list_shows_ticket(web, ticket):
    r = web.get("/?scope=all")
    assert ticket.title in r.text and f'href="/tickets/{ticket.id}"' in r.text


def test_list_opens_with_own_tickets(web, db, ben, anna):
    create_ticket(db, ben, {"title": "t-mine"})
    create_ticket(db, ben, {"title": "t-hers", "assignee_id": anna.id})
    create_ticket(db, ben, {"title": "t-nobody", "assignee_id": None})
    db.commit()
    for url in ("/", "/?scope=&q=t", "/?scope=x"):
        assert re.findall(r">(t-\w+)<", web.get(url).text) == ["t-mine"]
    everything = web.get("/?scope=all").text
    assert set(re.findall(r">(t-\w+)<", everything)) == {"t-mine", "t-hers", "t-nobody"}
    assert re.search(r'value="all" id="scope-all" checked', everything)


def test_empty_filters_mean_no_filter(web, ticket):
    r = web.get("/?scope=all&q=&status=&priority=&category=&tag=&page=")
    assert r.status_code == 200 and ticket.title in r.text


def test_garbage_filters_are_ignored(web, ticket):
    r = web.get("/?scope=all&status=x&priority=x&category=x&page=x")
    assert r.status_code == 200 and ticket.title in r.text


def test_filters_and_scope(web, db, ben, anna, admin):
    c = create_category(db, admin, "Hardware")
    create_ticket(db, ben, {"title": "t-mine", "assignee_id": ben.id, "tags": ["x"]})
    create_ticket(db, ben, {"title": "t-closed", "status": Status.closed, "category_id": c.id})
    db.commit()

    def shown(query):
        return set(re.findall(r">(t-\w+)<", web.get(f"/?{query}").text))

    assert shown("") == {"t-mine"}
    assert shown("scope=mine") == {"t-mine"}
    assert shown("tag=x") == {"t-mine"}
    assert shown("status=closed") == {"t-closed"}
    assert shown("status=all") == {"t-closed", "t-mine"}
    assert shown(f"status=all&category={c.id}") == {"t-closed"}
    assert shown("q=mine&status=all") == {"t-mine"}


def test_empty_list_message(web):
    assert "No tickets found" in web.get("/").text


def test_pages(web, db, ben):
    for i in range(51):
        create_ticket(db, ben, {"title": f"n{i:02d}"})
    db.commit()
    assert "1–50 of 51" in web.get("/?q=n").text
    assert "/?q=n&amp;page=2" in web.get("/?q=n").text
    for page in (2, 999):
        text = web.get(f"/?page={page}").text
        assert "51–51 of 51" in text and "n00" in text


def test_priority_badge_has_color_and_label(web, db, ben):
    create_ticket(db, ben, {"title": "t", "priority": Priority.urgent})
    db.commit()
    web.post("/language", data={"locale": "de"}, headers=HX)
    assert re.search(r'class="badge bg-red[^"]*">\s*Dringend', web.get("/").text)


def test_new_ticket_form_preselects_reporter(web, db, ben, anna):
    form = web.get("/tickets/new", headers=HX).text
    assert re.findall(r'value="(\d+)" selected', form) == [str(ben.id)]
    r = web.post("/tickets", data={"title": "t", "assignee_id": ""}, headers=HX)
    assert r.status_code < 400
    assert db.scalars(select(Ticket)).one().assignee is None


def test_create_ticket(web, db, admin):
    c = create_category(db, admin, "Hardware")
    db.commit()
    assert 'name="title"' in web.get("/tickets/new", headers=HX).text
    r = web.post(
        "/tickets",
        data={
            "title": "Toner",
            "description": "",
            "priority": "high",
            "status": "new",
            "category_id": str(c.id),
            "assignee_id": "",
            "tags": "printer, 2nd floor,",
        },
        headers=HX,
    )
    [t], _ = list_tickets(db, TicketFilter())
    assert r.headers["hx-redirect"] == f"/tickets/{t.id}"
    assert (t.title, t.priority, t.category, t.assignee) == ("Toner", "high", c, None)
    assert [x.name for x in t.tags] == ["2nd floor", "printer"]


def test_error_inside_modal(web):
    r = web.post("/tickets", data={"title": " "}, headers=HX | {"HX-Modal": "true"})
    assert r.status_code == 422 and r.headers["hx-retarget"] == "#modal-flash"
    assert "must not be empty" in r.text


def test_error_is_translated(web):
    web.post("/language", data={"locale": "de"}, headers=HX)
    r = web.post("/tickets", data={"title": "x" * 201}, headers=HX)
    assert "höchstens 200 Zeichen" in r.text


def test_ticket_page(web, db, ben, anna, ticket):
    update_ticket(db, ben, ticket.id, {"status": Status.planned, "assignee_id": anna.id})
    add_comment(db, anna, ticket.id, "see https://example.com/x <b>")
    db.commit()
    text = web.get(f"/tickets/{ticket.id}").text
    assert f"<title>#{ticket.id} {ticket.title}" in text
    assert "New → Planned" in text and "Anna" in text
    assert 'href="https://example.com/x"' in text and "&lt;b&gt;" in text


def test_unknown_ticket_is_404(web):
    r = web.get("/tickets/99")
    assert r.status_code == 404 and "ticket not found" in r.text


def test_description_renders_markdown(web, db, ben):
    md = "- **bold**\n- ~~old~~\n\n|a|b|\n|-|-|\n|1|2|\n\nhttps://example.com/x"
    t = create_ticket(db, ben, {"title": "t", "description": md})
    db.commit()
    text = web.get(f"/tickets/{t.id}").text
    for part in ("<li><strong>bold</strong></li>", "<s>old</s>", "<td>1</td>"):
        assert part in text
    assert 'href="https://example.com/x"' in text


def test_markdown_is_safe(web, db, ben):
    md = "<script>x</script> [a](javascript:alert) ![b](https://evil.example/t.png) <b onclick=x>"
    t = create_ticket(db, ben, {"title": "<i>t</i>", "description": md})
    db.commit()
    text = web.get(f"/tickets/{t.id}").text
    assert "<script>x" not in text and "<i>t" not in text and "<b onclick" not in text
    assert 'href="javascript' not in text and "<img" not in text


def test_sidebar_saves_one_field(web, db, ticket):
    r = web.post(f"/tickets/{ticket.id}", data={"priority": "high"}, headers=HX)
    db.refresh(ticket)
    assert (ticket.priority, ticket.status) == ("high", "new")
    assert "Medium → High" in r.text and 'id="sidebar"' in r.text


def test_edit_title_and_description(web, db, ticket):
    form = web.get(f"/tickets/{ticket.id}/edit", headers=HX).text
    assert ticket.title in form
    r = web.post(f"/tickets/{ticket.id}", data={"title": "New", "description": "# Hi"}, headers=HX)
    db.refresh(ticket)
    assert (ticket.title, ticket.description) == ("New", "# Hi")
    assert "<h1>Hi</h1>" in r.text and r.headers["hx-trigger"] == "closeModal"


def test_clear_assignee(web, db, ben, anna, ticket):
    update_ticket(db, ben, ticket.id, {"assignee_id": anna.id})
    db.commit()
    web.post(f"/tickets/{ticket.id}", data={"assignee_id": ""}, headers=HX)
    db.refresh(ticket)
    assert ticket.assignee_id is None


def test_bad_id_is_a_readable_error(web, ticket):
    r = web.post(f"/tickets/{ticket.id}", data={"assignee_id": "x"}, headers=HX)
    assert r.status_code == 422


def test_deactivated_assignee_stays_selected(web, db, ben, anna, ticket):
    update_ticket(db, ben, ticket.id, {"assignee_id": anna.id})
    anna.active = False
    db.commit()
    text = web.get(f"/tickets/{ticket.id}").text
    assert re.search(rf'<option value="{anna.id}" selected>\s*Anna', text)


def test_add_and_remove_tag(web, db, ticket):
    web.post(f"/tickets/{ticket.id}", data={"add_tag": "a"}, headers=HX)
    web.post(f"/tickets/{ticket.id}", data={"add_tag": "b"}, headers=HX)
    web.post(f"/tickets/{ticket.id}", data={"remove_tag": "a"}, headers=HX)
    db.expire_all()
    assert [t.name for t in ticket.tags] == ["b"]


def test_comment(web, db, ticket):
    r = web.post(f"/tickets/{ticket.id}/comments", data={"body": "done"}, headers=HX)
    assert "done" in r.text and 'id="comment-form"' in r.text
    assert timeline(db, ticket.id)[-1].new == "done"


def test_watchers(web, db, ben, anna, ticket):
    web.post(f"/tickets/{ticket.id}/watchers", data={"user_id": str(anna.id)}, headers=HX)
    web.delete(f"/tickets/{ticket.id}/watchers/{ben.id}", headers=HX)
    db.expire_all()
    assert ticket.watchers == [anna]


@pytest.mark.parametrize("url", ["categories", "categories/new", "tags", "users"])
def test_admin_pages_refuse_members(web, url):
    assert web.get(f"/admin/{url}").status_code == 403


def test_admin_menu_only_for_admins(web, client, login, admin):
    assert "/admin/users" not in web.get("/").text
    login(admin)
    assert "/admin/users" in client.get("/").text


def test_new_category_preselects_suggestion(admin_web):
    r = admin_web.get("/admin/categories/new", headers=HX)
    assert re.search(r'value="purple"[^>]*checked', r.text)
    assert r.text.count('type="radio"') == 12


def test_category_crud(admin_web, db):
    admin_web.post("/admin/categories", data={"name": "Hardware", "color": "teal"}, headers=HX)
    [c] = list_categories(db)
    assert (c.name, c.color) == ("Hardware", "teal")
    form = admin_web.get(f"/admin/categories/{c.id}", headers=HX).text
    assert re.search(r'value="teal"[^>]*checked', form)
    admin_web.post(f"/admin/categories/{c.id}", data={"name": "HW", "color": "red"}, headers=HX)
    db.refresh(c)
    assert (c.name, c.color) == ("HW", "red")
    assert "bg-red" in admin_web.get("/admin/categories").text
    admin_web.delete(f"/admin/categories/{c.id}", headers=HX)
    db.expire_all()
    assert list_categories(db) == []


def test_tag_admin(admin_web, db, admin):
    create_ticket(db, admin, {"title": "t", "tags": ["old"]})
    db.commit()
    [tag] = list_tags(db)
    assert "1 ticket" in admin_web.get(f"/admin/tags/{tag.id}/delete", headers=HX).text
    admin_web.post(f"/admin/tags/{tag.id}", data={"name": "new"}, headers=HX)
    assert "new" in admin_web.get("/admin/tags").text
    admin_web.delete(f"/admin/tags/{tag.id}", headers=HX)
    db.expire_all()
    assert list_tags(db) == []


def test_user_admin(admin_web, db, admin, anna):
    assert "anna@example.com" in admin_web.get("/admin/users").text
    admin_web.post(f"/admin/users/{anna.id}", data={"active": "false"}, headers=HX)
    db.expire_all()
    assert list_users(db, active_only=True) == [admin]
    admin_web.post(f"/admin/users/{anna.id}", data={"active": "true"}, headers=HX)
    db.expire_all()
    assert anna.active


def test_unused_tag_can_be_listed(admin_web, db):
    get_or_create_tags(db, ["lonely"])
    db.commit()
    assert "lonely" in admin_web.get("/admin/tags").text


def test_set_and_delete_reminder(web, db, ticket):
    assert 'type="datetime-local"' in web.get(f"/tickets/{ticket.id}/reminders/new").text
    url = f"/tickets/{ticket.id}/reminders"
    r = web.post(url, data={"remind_at": "2190-07-01T08:00", "note": "call"}, headers=HX)
    [reminder] = list_reminders(db, ticket.id)
    assert reminder.remind_at == datetime(2190, 7, 1, 6)
    assert "2190-07-01 08:00" in r.text and "call" in r.text
    web.delete(f"/reminders/{reminder.id}", headers=HX)
    db.expire_all()
    assert list_reminders(db, ticket.id) == []


def test_reminder_form_offers_dates_from_local_today(web, ticket, monkeypatch):
    # already the next day in Zurich
    monkeypatch.setattr("ticket.web.routes.tickets.utcnow", lambda: datetime(2026, 12, 28, 23, 30))
    form = web.get(f"/tickets/{ticket.id}/reminders/new").text
    assert re.findall(r'data-date="([^"]+)"[^>]*>([^<]+)<', form) == [
        ("2027-01-05", "In 7 days"),
        ("2027-01-12", "In 14 days"),
        ("2027-01-28", "In 30 days"),
        ("2027-02-27", "In 60 days"),
        ("2027-03-29", "In 90 days"),
    ]


def test_reminders_are_hidden_without_mail(web, app, ticket):
    assert "/reminders/new" in web.get(f"/tickets/{ticket.id}").text
    app.state.settings.smtp_host = ""
    assert "/reminders/new" not in web.get(f"/tickets/{ticket.id}").text


def test_failed_reminder_notice_and_retry(web, db, run, sender, ben, ticket):
    set_reminder(db, ben, ticket.id, utcnow() + timedelta(minutes=1))
    sender.fail["ben@example.com"] = PermanentFailure("unknown user")
    run(2)
    assert "could not be sent" in web.get("/").text
    [row] = failed_emails(db, ticket.id)
    assert f"/emails/{row.id}/retry" in web.get(f"/tickets/{ticket.id}").text
    r = web.post(f"/emails/{row.id}/retry", headers=HX)
    assert r.status_code == 200 and "could not be sent" not in r.text
    assert "could not be sent" not in web.get("/").text


@pytest.fixture
def broken_web(app, web):
    """Shows error pages instead of raising the exception in the test."""
    c = TestClient(app, raise_server_exceptions=False)
    c.cookies = web.cookies
    return c


def test_unexpected_error_is_shown_in_the_users_language(broken_web, monkeypatch, ticket):
    def boom(*a, **kw):
        raise RuntimeError("secret detail")

    monkeypatch.setattr("ticket.web.routes.tickets.svc.update_ticket", boom)
    headers = HX | {"Accept-Language": "de"}
    broken_web.cookies.delete("ticket-lang")
    r = broken_web.post(f"/tickets/{ticket.id}", data={"status": "closed"}, headers=headers)
    assert r.status_code == 500 and r.headers["hx-retarget"] == "#flash"
    assert "schiefgelaufen" in r.text and "secret" not in r.text


@pytest.mark.parametrize("path", ["/?page=9{0}", "/?q=9{0}", "/?category=9{0}", "/tickets/9{0}"])
def test_absurdly_long_numbers_are_no_server_error(broken_web, path):
    assert broken_web.get(path.format("9" * 5000)).status_code < 500
    assert broken_web.get(path.format("9" * 30)).status_code < 500


def test_absurdly_long_id_in_a_form_is_rejected(broken_web, ticket):
    r = broken_web.post(f"/tickets/{ticket.id}", data={"assignee_id": "9" * 5000}, headers=HX)
    assert r.status_code == 422
