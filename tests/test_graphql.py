from pathlib import Path

import pytest
from sqlalchemy import event

from ticket import graphql_api
from ticket.graphql_api import schema
from ticket.services.auth import create_token, set_active
from ticket.services.tickets import create_ticket, update_ticket

TICKET = """query($id: Int!) { ticket(id: $id) {
  id title description status priority url
  reporter { name } assignee { name } category { name color }
  tags watchers { name } events { kind old new actor { name } }
  reminders { id remindAt note state error createdBy { name } } } }"""
UPDATE = """mutation($id: Int!, $input: TicketUpdateInput!) {
  updateTicket(id: $id, input: $input) { id title } }"""


@pytest.fixture
def token(db):
    def make(user):
        _, raw = create_token(db, user, "test")
        db.commit()
        return raw

    return make


@pytest.fixture
def post(client, token, ben):
    def do(query, user=None, **variables):
        r = client.post(
            "/graphql",
            json={"query": query, "variables": variables},
            headers={"Authorization": f"Bearer {token(user or ben)}"},
        )
        assert r.status_code == 200, r.text
        return r.json()

    return do


@pytest.fixture
def gql(post):
    def do(query, user=None, **variables):
        body = post(query, user, **variables)
        assert "errors" not in body, body
        return body["data"]

    return do


@pytest.fixture
def code(post):
    def do(query, user=None, **variables):
        [error] = post(query, user, **variables)["errors"]
        return error["extensions"]["code"]

    return do


def test_cookie_refused(client, login, ben):
    login(ben)
    assert client.post("/graphql", json={"query": "{me{name}}"}).status_code == 401


def test_bad_tokens_refused(client, token, db, admin, ben):
    raw = token(ben)
    set_active(db, admin, ben.id, False)
    db.commit()
    for value in ("", "Bearer", "Bearer tkt_x", f"Bearer {raw}"):
        r = client.post("/graphql", json={"query": "{me{name}}"}, headers={"Authorization": value})
        assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"


def test_no_browser_ide_and_no_get(client, token, ben):
    headers = {"Authorization": f"Bearer {token(ben)}"}
    r = client.get("/graphql?query={me{name}}", headers=headers | {"Accept": "text/html"})
    assert r.status_code in (400, 404, 405)


def test_full_flow(gql, ben, anna):
    created = gql(
        """mutation($input: TicketCreateInput!) { createTicket(input: $input) { id status } }""",
        input={"title": "Printer", "priority": "urgent", "tags": ["a"], "assigneeId": anna.id},
    )["createTicket"]
    assert created["status"] == "new"
    tid = created["id"]
    gql(UPDATE, id=tid, input={"status": "waiting_for_response"})
    gql('mutation($id: Int!) { addComment(ticketId: $id, body: "hi") { new } }', id=tid)
    gql(
        "mutation($id: Int!, $u: Int!) { removeWatcher(ticketId: $id, userId: $u) { id } }",
        id=tid,
        u=ben.id,
    )
    gql(
        """mutation($id: Int!) { setReminder(ticketId: $id, remindAt: "2190-01-01T08:00:00+01:00",
        note: "call") { id } }""",
        id=tid,
    )
    t = gql(TICKET, id=tid)["ticket"]
    assert (t["status"], t["priority"], t["tags"]) == ("waiting_for_response", "urgent", ["a"])
    assert t["url"] == f"http://localhost:8000/tickets/{tid}"
    assert t["watchers"] == [{"name": "Anna"}] and t["assignee"] == {"name": "Anna"}
    [reminder] = t["reminders"]
    assert reminder["remindAt"] == "2190-01-01T07:00:00+00:00"
    assert (reminder["state"], reminder["error"]) == ("pending", None)
    assert [e["kind"] for e in t["events"]] == [
        "created",
        "watcher_added",
        "status",
        "comment",
        "watcher_removed",
        "reminder_set",
    ]
    gql("mutation($id: Int!) { deleteReminder(id: $id) }", id=reminder["id"])
    gql(
        "mutation($id: Int!, $u: Int!) { addWatcher(ticketId: $id, userId: $u) { id } }",
        id=tid,
        u=ben.id,
    )
    t = gql(TICKET, id=tid)["ticket"]
    assert t["reminders"] == [] and len(t["watchers"]) == 2


def test_omitted_and_null(gql, db, ben, anna, ticket):
    update_ticket(db, ben, ticket.id, {"assignee_id": anna.id})
    db.commit()
    gql(UPDATE, id=ticket.id, input={"title": "New"})
    assert gql(TICKET, id=ticket.id)["ticket"]["assignee"] is not None
    gql(UPDATE, id=ticket.id, input={"assigneeId": None})
    assert gql(TICKET, id=ticket.id)["ticket"]["assignee"] is None


def test_list_and_filter(gql, db, ben):
    for i in range(3):
        create_ticket(db, ben, {"title": f"t{i}", "tags": ["x"] if i else []})
    db.commit()
    data = gql('{ tickets(filter: {tag: "x"}, limit: 1) { total items { title } } }')
    assert data["tickets"] == {"total": 2, "items": [{"title": "t2"}]}
    data = gql("{ tickets(filter: {statuses: [closed]}) { total } }")
    assert data["tickets"]["total"] == 0


def test_catalog_and_users(gql, admin, ben):
    created = gql('mutation { createCategory(name: "HW") { id color } }', admin)["createCategory"]
    assert created["color"] == "purple"
    updated = gql(
        "mutation($id: Int!) { updateCategory(id: $id, color: red) { name color } }",
        admin,
        id=created["id"],
    )
    assert updated["updateCategory"] == {"name": "HW", "color": "red"}
    gql('mutation { createTicket(input: {title: "t", tags: ["a"]}) { id } }')
    [tag] = gql("{ tags { id name } }")["tags"]
    gql('mutation($id: Int!) { renameTag(id: $id, name: "b") { name } }', admin, id=tag["id"])
    gql("mutation($id: Int!) { deleteTag(id: $id) }", admin, id=tag["id"])
    gql("mutation($id: Int!) { deleteCategory(id: $id) }", admin, id=created["id"])
    data = gql("{ me { name role } users { name } categories { id } tags { id } }")
    assert data["me"] == {"name": "Ben", "role": "member"}
    assert [u["name"] for u in data["users"]] == ["Ada", "Ben"]
    assert data["categories"] == [] == data["tags"]


def test_new_ticket_is_assigned_to_token_owner(gql):
    m = "mutation($i: TicketCreateInput!) { createTicket(input: $i) { assignee { name } } }"
    assert gql(m, i={"title": "t"})["createTicket"]["assignee"] == {"name": "Ben"}
    assert gql(m, i={"title": "t", "assigneeId": None})["createTicket"]["assignee"] is None


def test_error_codes(code, ticket, admin):
    assert code(TICKET, id=99) == "NOT_FOUND"
    assert code('mutation { createCategory(name: "x") { id } }') == "FORBIDDEN"
    assert code(UPDATE, id=ticket.id, input={"title": " "}) == "INVALID"
    assert code(UPDATE, id=ticket.id, input={"title": None}) == "INVALID"
    assert code("{ tickets(limit: 101) { total } }") == "INVALID"
    assert code("{ tickets(offset: -1) { total } }") == "INVALID"
    naive = (
        'mutation($id: Int!) { setReminder(ticketId: $id, remindAt: "2190-01-01T08:00") { id } }'
    )
    assert code(naive, id=ticket.id) == "INVALID"


def test_conflict_code(gql, code, admin):
    gql('mutation { createCategory(name: "x") { id } }', admin)
    assert code('mutation { createCategory(name: "x") { id } }', admin) == "CONFLICT"


def test_failed_mutation_changes_nothing(code, db, ticket):
    assert code(UPDATE, id=ticket.id, input={"title": "New", "assigneeId": 99}) == "INVALID"
    db.refresh(ticket)
    assert ticket.title == "Printer offline"


def test_unexpected_error_is_hidden(post, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(graphql_api.tickets, "list_tickets", boom)
    body = post("{ tickets { total } }")
    assert "secret" not in str(body)
    assert body["errors"][0]["message"] == "internal error"


def test_syntax_error_is_explained(post):
    assert "nope" in post("{ nope }")["errors"][0]["message"]


def test_list_uses_a_constant_number_of_queries(gql, db, engine, app, ben, anna):
    def add(n):
        for i in range(n):
            create_ticket(db, ben, {"title": "t", "assignee_id": anna.id, "tags": [f"t{i}"]})
        db.commit()

    counts = []
    app_engine = app.state.session_factory.kw["bind"]
    for n in (5, 15):
        add(n)
        seen = []
        listener = lambda *a, seen=seen: seen.append(a[2])  # noqa: E731
        event.listen(app_engine, "before_cursor_execute", listener)
        gql("{ tickets { items { reporter { name } assignee { name } category { name } tags } } }")
        event.remove(app_engine, "before_cursor_execute", listener)
        counts.append(len(seen))
    assert counts[0] == counts[1]


def test_schema_file_is_current():
    path = Path(__file__).parent.parent / "docs" / "schema.graphql"
    assert path.read_text() == schema.as_str() + "\n"


def test_private_data_only_about_oneself(gql, post, anna):
    assert gql("{ me { email role } }")["me"] == {"email": "ben@example.com", "role": "member"}
    for field in ("email", "role"):
        assert field in post("{ users { %s } }" % field)["errors"][0]["message"]  # noqa: UP031


def test_work_per_request_is_bounded(post):
    aliases = " ".join(f"a{i}: tickets(limit: 100) {{ total }}" for i in range(50))
    assert "aliases" in post(f"{{ {aliases} }}")["errors"][0]["message"].lower()
    assert post("{ " + "me { name } " * 3000 + "}")["errors"]
