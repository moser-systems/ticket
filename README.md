# ticket

A simple, self-hosted ticket system for one internal team, with a web interface, a GraphQL API and
an MCP server for AI agents. Everyone signs in with Microsoft Entra ID and sees all tickets.

## Features

- Create a ticket in seconds: only the title is required. Descriptions support Markdown.
- Status (new, in progress, waiting for response, planned, closed), priority, assignee, one category
  and any number of tags
- Reminders by email to whoever is assigned when they are due
- Watchers get an email about progress; quick successive changes arrive as one email
- Full history of every ticket
- English and German, light and dark mode
- One container plus MariaDB; the database is migrated on startup

There are no attachments, customer accounts or incoming emails.

## Try it

```sh
docker compose up --build
```

| | Address | Sign-in |
|---|---|---|
| App | http://localhost:8000 | `admin` / `admin` or `member` / `member` |
| Sent emails (Mailpit) | http://localhost:8026 | none |
| Keycloak, stands in for Entra | http://localhost:8182 | `kcadmin` / `kcadmin` |

This setup contains public passwords and is for local use only.

## Deployment

Image: `ghcr.io/moser-systems/ticket` for amd64 and arm64. Tags: `main`, versions such as `1.2.3` and
`1.2`, and `sha-<commit>`.

1. Create a MariaDB 12.3 database and user:

   ```sql
   CREATE DATABASE ticket CHARACTER SET utf8mb4;
   CREATE USER ticket IDENTIFIED BY '<password>';
   GRANT ALL ON ticket.* TO ticket;
   ```

2. Register the app in [Entra](#microsoft-entra-id).
3. Copy [`.env.example`](.env.example) to `.env`, fill it in and start the container:

   ```sh
   docker run -d --name ticket --restart unless-stopped --env-file .env \
     -p 127.0.0.1:8000:8000 ghcr.io/moser-systems/ticket:main
   curl -f http://127.0.0.1:8000/health
   ```

4. Put a reverse proxy with TLS in front. The app trusts `X-Forwarded-*` headers from anyone, so port
   8000 must only be reachable by the proxy.

With binary logging enabled, MariaDB needs `binlog_format` `ROW` or `MIXED`. Several containers can
share one database: they take turns migrating, and each email is sent by one of them.

`ticket serve` (the default command) migrates and starts the server; `ticket migrate` only migrates.
Browsers load Tabler and htmx from `cdn.jsdelivr.net`, so they need access to it.

### Configuration

Environment variables, or a `.env` file in the working directory.

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | local development database | `mysql+pymysql://user:password@host:3306/ticket` |
| `SESSION_SECRET` | required | At least 32 random characters. Changing it signs everyone out. |
| `BASE_URL` | `http://localhost:8000` | Public address, used for sign-in and links in emails |
| `OIDC_ISSUER` | empty | `https://login.microsoftonline.com/<tenant-id>/v2.0`. Nobody can sign in while it is empty. |
| `OIDC_CLIENT_ID` | empty | Application (client) ID |
| `OIDC_CLIENT_SECRET` | empty | Value of the client secret |
| `TIMEZONE` | `Europe/Zurich` | Time zone for display and input |
| `LOG_LEVEL` | `INFO` | |
| `SMTP_HOST` | empty | While it is empty, no emails are sent and reminders are unavailable |
| `SMTP_PORT` | `587` | |
| `SMTP_SECURITY` | `starttls` | `starttls`, `tls` (usually port 465) or `none` |
| `SMTP_USER`, `SMTP_PASSWORD` | empty | Leave both empty for a server without login |
| `SMTP_FROM` | required with `SMTP_HOST` | Sender address |

### Microsoft Entra ID

1. **App registrations → New registration**: accounts in this organizational directory only; redirect
   URI of type *Web*: `<BASE_URL>/auth/callback`.
2. **Certificates & secrets**: create a client secret. Note its expiry date: sign-in stops working
   when it expires.
3. **Token configuration → Add optional claim → ID**: `email`. Without it the app uses the sign-in
   name as the email address, which fails if that name is not a mailbox.
4. **App roles → Create app role**: allowed member types *Users/Groups*, value `admin`. Admins manage
   categories, tags and users, and can revoke any token.
5. **Enterprise applications → ticket → Properties**: set *Assignment required* to *Yes*. Under
   **Users and groups**, assign the team, and assign the `admin` role to the admins.

People appear in the app, and can be assigned, after their first sign-in. A changed admin role
applies at the next sign-in, at the latest after 12 hours in the web interface.

### When someone leaves

Removing the person in Entra is not enough: their API tokens keep working until they expire. An admin
must also deactivate them under **Admin → Users**. That blocks web access, tokens and emails at once.
Their tickets and history stay.

### Email

Any SMTP server works. If the server is down, emails wait and are sent later. An email that could not
be delivered is shown on its ticket, where it can be retried.

Microsoft is [phasing out password sign-in for SMTP](https://techcommunity.microsoft.com/blog/exchange/updated-exchange-online-smtp-auth-basic-authentication-deprecation-timeline/4489835)
in Exchange Online, and this app does not support OAuth for SMTP. With Microsoft 365, plan for an SMTP
relay or another mail service.

## API

Create a token under **Tokens**. It is shown once, acts in your name and expires after at most one
year. Send it as `Authorization: Bearer tkt_...`.

### GraphQL

Endpoint `/graphql`, schema in [`docs/schema.graphql`](docs/schema.graphql).

```sh
curl https://ticket.example.com/graphql \
  -H "Authorization: Bearer $TICKET_TOKEN" -H "Content-Type: application/json" \
  -d '{"query": "{ tickets(filter: {priority: urgent}) { total items { id title status } } }"}'
```

```graphql
mutation {
  createTicket(input: {title: "Printer offline", priority: high, tags: ["printer"]}) { id url }
}
```

In `updateTicket`, an omitted field stays unchanged and `null` clears it. Reminder times need a UTC
offset, such as `2027-01-31T08:00:00+01:00`.

### MCP

Endpoint `/mcp` (streamable HTTP). For Claude Code:

```sh
claude mcp add --transport http ticket https://ticket.example.com/mcp \
  --header "Authorization: Bearer $TICKET_TOKEN"
```

Agents can list, read, create and update tickets, comment, and manage watchers and reminders. They
cannot administer categories, tags, users or tokens. Connectors on claude.ai need OAuth and are not
supported.

## Development

Requires [uv](https://docs.astral.sh/uv/) and Docker or Podman.

```sh
cp .env.example .env
docker compose up -d mariadb keycloak mailpit
uv run ticket serve

uv run pytest
uv run ruff check && uv run ruff format --check && uv run mypy src
```

The tests empty their database, `ticket_test`, before each test. Never run two test runs against the
same database at once. The design is described in [`docs/SPEC.md`](docs/SPEC.md).

After changing the GraphQL API, update the schema file:

```sh
uv run python -m ticket.graphql_api > docs/schema.graphql
```

### Translations

After changing texts, update the catalogs, translate the new entries in the `.po` files and compile:

```sh
L=src/ticket/locale
uv run pybabel extract -F babel.cfg -k Msg --no-location --sort-output --project ticket -o $L/messages.pot src
uv run pybabel update --ignore-pot-creation-date -i $L/messages.pot -d $L
uv run pybabel compile -d $L
```

To add a language, for example French, run this between `extract` and `compile`, translate the new
file and add the language's name to `NATIVE_NAMES` in `src/ticket/i18n.py`:

```sh
uv run pybabel init -i $L/messages.pot -d $L -l fr
```

Commit the `.pot`, `.po` and `.mo` files. CI fails if one is out of date.

## License

[Apache-2.0](LICENSE)
