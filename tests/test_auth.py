import time
from urllib.parse import parse_qs, urlsplit

import pytest
from authlib.integrations.starlette_client import OAuth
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


def test_browser_language_is_updated_and_is_not_a_choice(db):
    upsert_oidc_user(db, CLAIMS, "de")
    user = upsert_oidc_user(db, CLAIMS, "en")
    assert (user.locale, user.browser_locale) == (None, "en")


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
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_ended_session_keeps_the_page_and_its_unsent_text(client):
    r = client.post("/tickets/1/comments", data={"body": "long text"}, headers=HX)
    assert r.status_code == 401 and "hx-redirect" not in r.headers
    assert r.headers["hx-retarget"] == "#flash"
    assert 'href="/login" target="_blank"' in r.text


@pytest.fixture
def oidc(app, ben, monkeypatch):
    """The real Authlib client with its state check; only the token request is replaced."""
    oauth = OAuth()
    oauth.register(
        "oidc", client_id="x", authorize_url="https://idp.example/authorize", client_kwargs={}
    )

    async def token(**kw):
        return {"userinfo": {"oid": ben.subject, "email": ben.email, "name": ben.name}}

    monkeypatch.setattr(oauth.oidc, "fetch_access_token", token)
    app.state.oauth = oauth


def start_login(client, path):
    """Opens a page while signed out; returns the state the identity provider sends back."""
    r = client.get(
        client.get(path, follow_redirects=False).headers["location"], follow_redirects=False
    )
    return parse_qs(urlsplit(r.headers["location"]).query)["state"][0]


def finish_login(client, state):
    params = {"state": state, "code": "c"}
    return client.get("/auth/callback", params=params, follow_redirects=False)


def test_every_tab_returns_to_its_own_page(client, oidc):
    first, second = start_login(client, "/tickets/1"), start_login(client, "/?q=a&status=all")
    assert finish_login(client, first).headers["location"] == "/tickets/1"
    assert finish_login(client, second).headers["location"] == "/?q=a&status=all"


def test_forgotten_login_of_a_signed_in_user_still_leads_to_the_page(client, oidc):
    state = start_login(client, "/tickets/1")
    client.cookies.clear()  # as when tabs start at the same moment and overwrite the cookie
    assert finish_login(client, state).status_code == 400
    assert finish_login(client, start_login(client, "/")).status_code == 303
    assert finish_login(client, state).headers["location"] == "/tickets/1"


@pytest.mark.parametrize("path", ["//evil.example", "/\\evil.example", "/" + "x" * 300])
def test_login_ignores_foreign_and_overlong_targets(client, oidc, path):
    r = client.get("/login", params={"next": path}, follow_redirects=False)
    state = parse_qs(urlsplit(r.headers["location"]).query)["state"][0]
    assert finish_login(client, state).headers["location"] == "/"


@pytest.mark.parametrize(
    "target", [None, "", "//evil.example/x", "/\\evil.example", "https://e.x", "/\t/evil.example"]
)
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
    assert client.get("/", follow_redirects=False).headers["location"].startswith("/login")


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


def test_language_follows_the_browser_without_a_choice(client, login, make_user, db):
    greta = make_user("Greta", locale=None)
    client.cookies.set("ticket-lang", "en")  # left over, not saved in the profile
    client.headers["Accept-Language"] = "de-CH,de;q=0.9,en;q=0.8"
    login(greta)
    assert 'lang="de"' in client.get("/").text
    db.refresh(greta)
    assert greta.browser_locale == "de"
    for other in ("en-US", "fr"):
        assert 'lang="en"' in client.get("/", headers={"Accept-Language": other}).text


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
