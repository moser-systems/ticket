import time

import pytest
from conftest import HX
from sqlalchemy import select

from ticket.db.models import OutboxEmail, Ticket, User
from ticket.domain import PermissionDenied, Role, ValidationFailed
from ticket.services.auth import get_active_user, list_users, set_active, upsert_oidc_user
from ticket.web.deps import safe_next

CLAIMS = {"sub": "s1", "email": "x@example.com", "name": "X"}


def test_oid_preferred_over_sub(db):
    assert upsert_oidc_user(db, CLAIMS | {"oid": "o1"}, "en").subject == "o1"


def test_sub_is_the_fallback(db):
    assert upsert_oidc_user(db, CLAIMS, "en").subject == "s1"


def test_email_falls_back_to_preferred_username(db):
    claims = {"sub": "s1", "preferred_username": "anna@example.com"}
    user = upsert_oidc_user(db, claims, "en")
    assert (user.email, user.name) == ("anna@example.com", "anna@example.com")


@pytest.mark.parametrize("claims", [{"sub": "s1"}, {"email": "x@example.com"}])
def test_claims_without_id_or_address_rejected(db, claims):
    with pytest.raises(ValidationFailed):
        upsert_oidc_user(db, claims, "en")


def test_admin_role_follows_claim(db):
    assert upsert_oidc_user(db, CLAIMS | {"roles": ["admin"]}, "en").role == Role.admin
    assert upsert_oidc_user(db, CLAIMS, "en").role == Role.member


def test_saved_locale_wins_over_detected(db):
    upsert_oidc_user(db, CLAIMS, "de")
    assert upsert_oidc_user(db, CLAIMS, "en").locale == "de"


def test_admin_cannot_deactivate_self(db, admin):
    with pytest.raises(PermissionDenied):
        set_active(db, admin, admin.id, False)


def test_member_cannot_deactivate(db, ben, anna):
    with pytest.raises(PermissionDenied):
        set_active(db, ben, anna.id, False)


def test_deactivation_drops_unsent_emails_and_hides_user(db, admin, ben):
    ticket = Ticket(title="t", created_by=admin.id)
    db.add(ticket)
    db.flush()
    db.add(OutboxEmail(user_id=ben.id, ticket_id=ticket.id))
    db.flush()
    set_active(db, admin, ben.id, False)
    assert db.scalars(select(OutboxEmail)).all() == []
    assert list_users(db, active_only=True) == [admin]
    with pytest.raises(ValidationFailed):
        get_active_user(db, ben.id)


def test_anonymous_is_sent_to_login(client):
    r = client.get("/", follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/login")
    r = client.get("/", headers=HX, follow_redirects=False)
    assert (r.status_code, r.headers["hx-redirect"]) == (401, "/login")


def test_login_returns_to_requested_page(client, login, ben):
    client.get("/?x=1", follow_redirects=False)
    assert login(ben).headers["location"] == "/?x=1"
    assert login(ben).headers["location"] == "/"


@pytest.mark.parametrize("target", [None, "", "//evil.example/x", "/\\evil.example", "https://e.x"])
def test_login_never_leaves_the_site(target):
    assert safe_next(target) == "/"


def test_failed_login_is_400(client, app):
    app.state.oauth.oidc.claims = {}
    assert client.get("/auth/callback").status_code == 400


def test_login_without_issuer_is_503(client, app):
    app.state.oauth = None
    assert client.get("/login").status_code == 503


def test_session_expires_12h_after_login_even_when_used(client, login, ben, monkeypatch):
    login(ben)
    start = time.time()
    monkeypatch.setattr("ticket.web.deps.time.time", lambda: start + 11 * 3600)
    assert client.get("/", follow_redirects=False).status_code == 200
    monkeypatch.setattr("ticket.web.deps.time.time", lambda: start + 12 * 3600 + 2)
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"


def test_deactivated_user_is_logged_out(client, login, ben, db):
    login(ben)
    ben.active = False
    db.commit()
    assert client.get("/", follow_redirects=False).status_code == 303


def test_deactivated_user_cannot_sign_in(client, app, make_user):
    user = make_user("Gone", active=False)
    app.state.oauth.oidc.claims = {"oid": user.subject, "email": user.email}
    r = client.get("/auth/callback")
    assert r.status_code == 403 and "deactivated" in r.text


def test_mutation_without_hx_request_is_403(client, login, ben):
    login(ben)
    assert client.post("/logout").status_code == 403
    assert client.get("/", follow_redirects=False).status_code == 200


def test_logout(client, login, ben):
    login(ben)
    r = client.post("/logout", headers=HX)
    assert r.headers["hx-redirect"] == "/signed-out"
    assert client.get("/signed-out").status_code == 200
    assert client.get("/", follow_redirects=False).status_code == 303


def test_bearer_refused_on_web_routes(client, login, ben):
    login(ben)
    assert client.get("/", headers={"Authorization": "Bearer x"}).status_code == 401


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_language_choice_is_saved_and_restored(client, login, ben, db):
    login(ben)
    r = client.post("/language", data={"locale": "de"}, headers=HX)
    assert r.headers["hx-refresh"] == "true"
    assert 'lang="de"' in client.get("/").text
    db.refresh(ben)
    assert ben.locale == "de"
    client.cookies.clear()
    login(ben)
    assert 'lang="de"' in client.get("/").text


def test_automatic_language_forgets_choice(client, login, ben, db):
    login(ben)
    client.post("/language", data={"locale": "de"}, headers=HX)
    client.post("/language", data={"locale": "auto"}, headers=HX)
    assert 'lang="en"' in client.get("/").text
    assert db.scalar(select(User.locale)) is None


def test_unknown_language_rejected(client, login, ben):
    login(ben)
    assert client.post("/language", data={"locale": "xx"}, headers=HX).status_code == 422


def test_theme_is_set_before_the_stylesheets(client, login, ben):
    login(ben)
    html = client.get("/").text
    assert html.index("ticket-theme") < html.index("tabler.min.css")
    assert all(f'data-theme-opt="{t}"' in html for t in ("light", "dark", "auto"))
