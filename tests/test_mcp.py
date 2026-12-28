from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from ticket.services import tickets
from ticket.services.auth import create_token
from ticket.services.catalog import create_category

TOOLS = {
    "list_tickets",
    "get_ticket",
    "create_ticket",
    "update_ticket",
    "add_comment",
    "add_watcher",
    "remove_watcher",
    "set_reminder",
    "delete_reminder",
    "list_options",
}


@pytest.fixture
def connect(app, db, ben):
    """connect() is an MCP client signed in as Ben, over the real HTTP stack in-process."""
    _, raw = create_token(db, ben, "mcp")
    db.commit()

    @asynccontextmanager
    async def do() -> AsyncIterator[Client]:
        http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), headers={"Authorization": f"Bearer {raw}"}
        )
        url = "http://testserver/mcp"
        async with (
            app.router.lifespan_context(app),
            http,
            Client(streamable_http_client(url, http_client=http)) as c,
        ):
            yield c

    return do


async def call(c: Client, name: str, **args: Any) -> Any:
    result = await c.call_tool(name, args)
    assert not result.is_error, result.content
    data = result.structured_content
    return data["result"] if set(data) == {"result"} else data


async def error(c: Client, name: str, **args: Any) -> str:
    result = await c.call_tool(name, args)
    assert result.is_error, result.content
    return result.content[0].text


def test_requires_token(client, login, ben):
    login(ben)  # a session cookie does not count
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    for headers in ({}, {"Authorization": "Bearer tkt_wrong"}):
        assert client.post("/mcp", json=body, headers=headers).status_code == 401


async def test_tool_list(connect):
    async with connect() as c:
        assert {t.name for t in (await c.list_tools()).tools} == TOOLS


async def test_new_ticket_is_assigned_to_token_owner(connect):
    async with connect() as c:
        assert (await call(c, "create_ticket", title="t"))["assignee"]["name"] == "Ben"
        assert (await call(c, "create_ticket", title="t", assignee_id=None))["assignee"] is None
        [tool] = [t for t in (await c.list_tools()).tools if t.name == "create_ticket"]
        assert tool.input_schema["required"] == ["title"]


async def test_ticket_flow(connect, db, admin, anna, ben):
    category = create_category(db, admin, "Hardware")
    db.commit()
    async with connect() as c:
        options = await call(c, "list_options")
        assert options["me"]["name"] == "Ben" and options["timezone"] == "Europe/Zurich"
        assert [x["name"] for x in options["categories"]] == ["Hardware"]
        assert "waiting_for_response" in options["statuses"] and "urgent" in options["priorities"]
        created = await call(
            c, "create_ticket", title="Printer", category_id=category.id, tags=["office"]
        )
        tid = created["id"]
        assert created["url"].endswith(f"/tickets/{tid}")
        changes = {"status": "in_progress", "assignee_id": anna.id}
        await call(c, "update_ticket", ticket_id=tid, changes=changes)
        await call(c, "add_comment", ticket_id=tid, body="hi")
        await call(c, "remove_watcher", ticket_id=tid, user_id=ben.id)
        await call(c, "add_watcher", ticket_id=tid, user_id=admin.id)
        at = "2190-01-01T08:00:00+01:00"
        await call(c, "set_reminder", ticket_id=tid, remind_at=at, note="call")
        t = await call(c, "get_ticket", ticket_id=tid)
        assert (t["status"], t["assignee"]["name"]) == ("in_progress", "Anna")
        assert [w["name"] for w in t["watchers"]] == ["Ada", "Anna"]
        assert t["events"][0]["kind"] == "created" and t["events"][-1]["kind"] == "reminder_set"
        [reminder] = t["reminders"]
        assert (reminder["note"], reminder["state"]) == ("call", "pending")
        await call(c, "delete_reminder", reminder_id=reminder["id"])
        page = await call(c, "list_tickets", query="printer", tag="office")
        assert (page["total"], page["items"][0]["title"]) == (1, "Printer")
        assert (await call(c, "list_tickets", statuses=["closed"]))["total"] == 0


async def test_omitted_and_null(connect, db, ben, anna, ticket):
    tickets.update_ticket(db, ben, ticket.id, {"assignee_id": anna.id})
    db.commit()
    async with connect() as c:
        t = await call(c, "update_ticket", ticket_id=ticket.id, changes={"title": "New"})
        assert t["assignee"]["name"] == "Anna"
        t = await call(c, "update_ticket", ticket_id=ticket.id, changes={"assignee_id": None})
        assert t["assignee"] is None and t["title"] == "New"


async def test_errors(connect, ticket, monkeypatch):
    async with connect() as c:
        assert "ticket not found" in await error(c, "get_ticket", ticket_id=99)
        assert "limit" in await error(c, "list_tickets", limit=101)
        assert "typo" in await error(c, "update_ticket", ticket_id=ticket.id, changes={"typo": "x"})
        naive = {"ticket_id": ticket.id, "remind_at": "2190-01-01T08:00:00"}
        assert "UTC offset" in await error(c, "set_reminder", **naive)

        def boom(*a: Any, **kw: Any) -> None:
            raise RuntimeError("secret detail")

        monkeypatch.setattr(tickets, "list_tickets", boom)
        assert "secret" not in await error(c, "list_tickets")
