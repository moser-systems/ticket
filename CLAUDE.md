# CLAUDE.md

ticket: ticket system for one internal team. FastAPI, Jinja2, htmx 4 and Tabler (no SPA), GraphQL
(Strawberry), MCP, MariaDB. The spec is `docs/SPEC.md`; setup and deployment are in `README.md`.

## Commands

```sh
docker compose up -d mariadb keycloak mailpit   # ports 3308, 8182, 8026 (SMTP 1026)
uv run ticket serve                             # :8000, reads .env
uv run pytest -q                                # needs MariaDB; TEST_DATABASE_URL selects the database
uv run ruff check && uv run ruff format --check && uv run mypy src   # mypy is strict
uv run python -m ticket.graphql_api > docs/schema.graphql            # after GraphQL changes
```

- Tests empty every table before each test. Never run two pytest processes against one database.
- Every model change needs a migration in `src/ticket/db/migrations/versions/`; a test runs
  `alembic check`.
- After changing UI or email texts, follow "Translations" in the README. German uses "Sie".

## Rules

- Code, comments, docs, logs and API messages are in English. Only the UI and emails are translated.
- `web/`, `graphql_api.py` and `mcp_server.py` are thin adapters. Business rules and permissions live
  in `services/`, so all three behave the same.
- Services never commit; adapters do. Exception: the email loop (`services/mail.py`) owns its
  transactions.
- Every ticket change locks the ticket row and writes its `ticket_events` row in the same transaction.
  Setting a field to its current value writes nothing. History is never edited.
- Timestamps are naive UTC in the database (`timeutil.utcnow`). Convert only for display and input.
- Raise `domain.Msg` errors with a fixed msgid plus values, so that the web can translate them.
- Outgoing email goes through the `outbox` table (`services/outbox.py`), never directly to SMTP.
- `tickets.record_event` also queues each event for the webhook (`webhook.py`).
- The APIs show other people's names but not their email address or role (`User` versus `Me`).
- `/graphql` and `/mcp` accept only `tkt_` bearer tokens, web routes only the session cookie. Mutating
  web routes need `require_htmx`, the CSRF guard.

## htmx 4

- Attribute inheritance is explicit: `hx-target:inherited`.
- 204 responses are not swapped. Return 200 with an empty body to remove an element.
- Error responses are swapped too; `app.py` retargets them to the flash area.
- An htmx request with an ended session gets a message, never a redirect: typed text must survive.
- Ticket page updates answer with out-of-band swaps for header, sidebar and history, so a comment
  draft survives.
- Frontend assets are pinned jsDelivr URLs in `base.html`, updated by Renovate.
