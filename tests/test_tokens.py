import re
from datetime import timedelta

import pytest
from conftest import HX

from ticket.domain import NotFound, PermissionDenied, ValidationFailed
from ticket.services.auth import create_token, list_tokens, revoke_token, user_for_token
from ticket.timeutil import utcnow


def test_token_lifetime(db, ben):
    token, raw = create_token(db, ben, "cli")
    assert raw.startswith("tkt_") and raw not in token.token_hash
    assert (token.expires_at - token.created_at).days == 90
    for days in (0, 366):
        with pytest.raises(ValidationFailed):
            create_token(db, ben, "x", days)
    with pytest.raises(ValidationFailed):
        create_token(db, ben, " ")


def test_token_identifies_user_until_expired(db, ben):
    token, raw = create_token(db, ben, "cli")
    assert user_for_token(db, raw) == ben and token.last_used_at is not None
    assert user_for_token(db, raw + "x") is None
    token.expires_at = utcnow() - timedelta(seconds=1)
    assert user_for_token(db, raw) is None


def test_deactivated_owner(db, ben):
    _, raw = create_token(db, ben, "cli")
    ben.active = False
    assert user_for_token(db, raw) is None


def test_revoke(db, ben, anna, admin):
    mine, raw = create_token(db, ben, "a")
    other, _ = create_token(db, ben, "b")
    with pytest.raises(PermissionDenied):
        revoke_token(db, anna, mine.id)
    revoke_token(db, ben, mine.id)
    revoke_token(db, admin, other.id)
    assert list_tokens(db, ben) == [] and user_for_token(db, raw) is None
    with pytest.raises(NotFound):
        revoke_token(db, ben, 99)


def test_token_page(web, db, ben):
    r = web.post("/tokens", data={"name": "cli", "days": "30"}, headers=HX)
    raw = re.search(r"tkt_[\w-]+", r.text)[0]
    assert user_for_token(db, raw) == ben
    db.commit()
    text = web.get("/tokens").text
    assert "cli" in text and raw not in text
    [token] = list_tokens(db, ben)
    assert web.get(f"/tokens/{token.id}/revoke", headers=HX).status_code == 200
    web.delete(f"/tokens/{token.id}", headers=HX)
    db.expire_all()
    assert list_tokens(db, ben) == []


def test_admin_sees_and_revokes_tokens_of_a_user(admin_web, web, db, ben, client, login, admin):
    token, _ = create_token(db, ben, "bens-script")
    db.commit()
    assert web.get(f"/admin/users/{ben.id}/tokens").status_code == 403
    login(admin)
    assert "bens-script" in client.get(f"/admin/users/{ben.id}/tokens").text
    r = client.delete(f"/tokens/{token.id}", headers=HX)
    assert r.headers["hx-redirect"] == f"/admin/users/{ben.id}/tokens"
    db.expire_all()
    assert list_tokens(db, ben) == []
