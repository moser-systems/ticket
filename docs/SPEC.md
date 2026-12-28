# Ticket: specification

## Context

A new, simple, self-hosted ticket system for one internal team. Everyone signs in with a Microsoft account from the same Entra tenant and sees all tickets. The need is quick ticket creation, assignment, status, priority, categories, tags, email reminders, watchers who are kept informed by email, and a visible ticket history, reachable from a web UI, GraphQL and MCP.

`/home/resmo/Projects/moser-systems/ticket` is empty and not yet a git repository. The sibling project `/home/resmo/Projects/resmo/octodns-webui` ("the reference" below) runs nearly the same stack, so its structure and patterns are reused.

All code, comments, specs and docs are in English. Only the UI and the emails are translated.

## Goals

- Create a ticket in seconds: only the title is required.
- Same business rules in web, GraphQL and MCP.
- One container plus MariaDB; migrations run on startup.
- English and German; another language needs only a new catalog and its display name.

**Non-goals:** attachments, external customers, inbound email, REST API, per-user notification settings, SLA, time tracking, teams or projects.

**Anti-goals:** a mandatory form with many fields; behaviour that differs between UI and APIs; emails lost without a trace.

## Approaches considered

| Approach | Trade-off | Result |
|---|---|---|
| **A. Shared services**, thin web/GraphQL/MCP adapters, email sending in the app process | One set of rules, one container; replicas must coordinate sending | **Chosen by the user** |
| B. As A, with a separate email worker | Better isolation, more to operate for a small team's email volume | Rejected |
| C. GraphQL as the core, web and MCP go through it | Guaranteed API parity, clumsy forms, errors and translations | Rejected |

## Stack

- Python `>=3.14`, uv, FastAPI, Jinja2, SQLAlchemy 2.1 (sync, PyMySQL), Alembic, pydantic-settings, Babel
- `strawberry-graphql[fastapi]`, `mcp` 2.x, Authlib
- Tabler `1.8.6`, htmx `4.0.2`, pinned jsDelivr URLs. htmx 4 is stable but tagged `next` on npm, so Renovate uses `followTag: next`.
- MariaDB **12.3 LTS** (supported until June 2029)
- Dev: pytest, httpx2, ruff, mypy strict

## Domain

Timestamps are naive UTC in the database. Input and display use the `TIMEZONE` setting (default `Europe/Zurich`).

| Table | Columns |
|---|---|
| `users` | `subject` (unique), `email`, `name`, `role` (member/admin), `active`, `locale?`, `browser_locale?`, `created_at` |
| `api_tokens` | `user_id`, `name`, `token_hash` (sha256, unique), `expires_at`, `last_used_at`, `created_at` |
| `categories` | `name` (unique), `color` |
| `tags` | `name` (unique) |
| `tickets` | `title` (200), `description`, `status`, `priority`, `category_id?`, `assignee_id?`, `created_by`, `created_at`, `updated_at` |
| `ticket_tags` | `ticket_id`, `tag_id` |
| `ticket_watchers` | `ticket_id`, `user_id` |
| `ticket_events` | `ticket_id`, `actor_id`, `kind`, `old?`, `new?`, `created_at` |
| `reminders` | `ticket_id`, `created_by`, `remind_at`, `note`, `fired_at?` |
| `outbox` | `user_id`, `ticket_id`, `event_id?`, `reminder_id?`, `created_at`, `next_attempt_at`, `sent_at?`, `failed_at?`, `error?` |
| `webhook_events` | `event_id`, `next_attempt_at` |

- **Status:** `new` (default), `in_progress`, `waiting_for_response`, `planned`, `closed`. Any transition is allowed; closed tickets can be reopened.
- **Priority:** `urgent`, `high`, `medium` (default), `low`. Shown everywhere as a colored Tabler badge: urgent red, high orange, medium blue, low gray. The label is always visible, so color is never the only signal; colors must be readable in light and dark theme.
- **Category color:** admins pick one of Tabler's 12 named colors (blue, azure, indigo, purple, pink, red, orange, yellow, lime, green, teal, cyan) from labelled swatches, and can change it later. The form preselects a suggestion: the least-used color, trying the priority colors (red, orange, blue) last. Two categories may share a color. GraphQL applies the same suggestion when no color is given. Categories are shown as a colored dot plus name, so they are not mistaken for priority badges.
- **Reporter:** the user who created the ticket (`created_by`). Fixed, and shown on the ticket.
- **Assignee:** a new ticket is assigned to its reporter unless another person, or explicitly nobody, is chosen.
- The ticket number shown to users is the primary key (`#42`).
- The description is Markdown (CommonMark plus tables, strikethrough and automatic links), rendered with `markdown-it-py`. Raw HTML is shown as text, unsafe link schemes are refused, and images are not embedded because they would load from foreign servers. APIs, history and emails carry the Markdown source. Comments are plain text, with links made clickable by Jinja's `urlize`. Comments are events of kind `comment` and are append-only.
- Tickets are closed, never deleted.

### Permissions

| Action | Member | Admin |
|---|---|---|
| View, create and edit any ticket; comment; create tags inline | yes | yes |
| Add or remove any watcher; set or delete any reminder on a ticket | yes | yes |
| Own API tokens | yes | yes |
| Manage categories; rename or delete tags | no | yes |
| Deactivate users; revoke any token | no | yes |

- Deleting a category that is in use is refused with the number of tickets. Deleting a tag removes it from its tickets after a confirmation showing the count.
- Only active users who have signed in at least once can be assigned or added as watchers; there is no directory sync.
- Admins cannot deactivate themselves. Deactivation blocks the session, tokens and emails to that user at once. Existing assignments and watcher entries stay visible.

### History

- Every change writes a `ticket_events` row in the same transaction as the change, with who, when, old and new value. One timeline shows comments and changes together, oldest first.
- Kinds: `created`, `comment`, `title`, `description`, `status`, `priority`, `category`, `assignee`, `tag_added`, `tag_removed`, `watcher_added`, `watcher_removed`, `reminder_set`, `reminder_deleted`, `reminder_sent` (no actor).
- Names (people, categories, tags) are stored as text at that moment, so later renames do not rewrite history. Status and priority are stored as codes and translated on display. Old descriptions are collapsed by default.
- Services lock the ticket row while updating, so old values are correct. Setting a field to its current value writes nothing.
- History cannot be edited or deleted. Deleting a tag globally writes no event per ticket.

### Watchers

- The reporter is added automatically and can be removed like any other watcher. A newly assigned person is also added automatically, so they learn about the assignment; they stay a watcher after reassignment until removed.
- Watchers are emailed about: comment, status, assignee, priority, title and description. Changes to category, tags, watchers and reminders appear only in the history.
- Nobody is emailed about their own action. Creating a ticket emails only an assignee who is not the reporter.
- Events are held for 2 minutes and combined into one email per person and ticket, so changing several fields does not send several emails. Being removed as a watcher discards unsent updates.

### Reminders

- Any user can set several reminders per ticket, each with a future time and optional note. All reminders are visible on the ticket.
- The email goes to whoever is **assigned when it fires**. If nobody is assigned, or the assignee is deactivated, it goes to the person who set it. If that person is deactivated too, nothing is sent and the log says so.
- A reminder still fires if the ticket was closed; the email shows the current status.

### Email delivery

- Watcher updates and reminders share the `outbox`. Updates are queued in the same transaction as the event. A due reminder gets its outbox row, `fired_at` and history event in one transaction.
- A loop in the app runs every 30 s in a thread. It claims due rows with `FOR UPDATE SKIP LOCKED`, sends, sets `sent_at` and commits. This is safe with several replicas and needs no leader election.
- Server-wide errors (unreachable, login failure, sender refused): log, stop this round, retry on the next one. Nothing is marked failed.
- Errors for one recipient or message never hold up the others. Temporary (4xx): retry every 15 minutes and give up 24 hours after the row was queued. Permanent (5xx): give up at once. Giving up stores `failed_at` and `error`.
- Failed emails are listed on the ticket with retry. The person who set a reminder also sees a notice on every page while its email is failed, until they retry or dismiss it by deleting the reminder. GraphQL and MCP return the delivery state and error of reminders.
- A crash between send and commit can send one email twice. That is preferred over losing it.
- Transport is `smtplib` with a timeout. If `SMTP_HOST` is empty, the loop does not run, updates are not queued, the UI hides the reminder form and the service refuses new reminders. Watchers and history still work.
- Emails are plain text in the recipient's language: ticket number and title, what changed and by whom or the reminder note, current status and link.

### Webhook

- With `WEBHOOK_URL` set, every history event is posted there as JSON with the ticket's current fields and, if set, `WEBHOOK_TOKEN` as a bearer token. Filtering is left to the receiver.
- Events are queued in `webhook_events` in the transaction of the change and deleted once accepted (2xx). A loop of its own sends them every 30 s, oldest first, with `FOR UPDATE SKIP LOCKED`.
- An unreachable server ends the round; any other failure retries that event after 15 minutes without holding up the others. After 24 hours an event is dropped and logged.
- An event can arrive twice, or late after a retry; its `id` is unique and increasing.

## Sign-in and security

- OIDC through Authlib with a tenant-specific issuer: `https://login.microsoftonline.com/<tenant-id>/v2.0`. Startup refuses `common`, `organizations` and `consumers`.
- User key: the `oid` claim, falling back to `sub` for the development Keycloak. Email comes from `email`, else `preferred_username`; it is used only for display and delivery. This assumes that address receives mail; the README explains adding the optional `email` claim in Entra.
- **Difference from the reference:** admin comes from the Entra app role `admin` in the `roles` claim and is refreshed on every login. `ADMIN_EMAILS` plus `email_verified` is not reused, because Entra does not document that claim.
- Who may sign in at all is controlled in Entra with "Assignment required".
- Sessions end 12 hours after login (`login_at` in the session, not only a rolling cookie), so role changes reach the web within that time.
- API tokens never trigger a login, so Entra changes do not reach them. Every token therefore has a mandatory expiry (default 90 days, maximum 1 year), and offboarding includes deactivating the user in the app. A lost admin role reaches tokens at the next web login; deactivation is immediate. The README documents this.
- Web routes accept only the session cookie; mutating requests need `HX-Request` (`require_htmx`, SameSite=lax).
- `/graphql` and `/mcp` accept only bearer tokens with prefix `tkt_`, shown once and stored hashed.
- claude.ai connectors need OAuth and are out of scope. Claude Code and scripts work with tokens.

## Surfaces

**Web**

```
Ticket   [Tickets] [Tokens] [Admin v]                 [+ New ticket]  DE  user
------------------------------------------------------------------------------
[Mine | All]  Search [________]  Status[Open v] Priority[v] Category[v] Tag[v]

#42  Printer on 2nd floor offline     urgent  In progress   Anna   2h ago
#39  Renew certificate                high    Planned       -      1d ago

#42 Printer on 2nd floor offline                    Status    [In progress v]
Reported by Ben, 27.12. 09:58                       Priority  [Urgent v]  (red)
Description ...                                     Assignee  [Anna v]
History                                             Category  [Hardware v]
  10:05  Ben assigned Anna                          Tags      [printer x] [+]
  10:12  Ben: Waiting for the supplier              Watchers  [Ben x] [Anna x] [+]
  10:13  Ben: New -> In progress                    Reminders 29.12. 08:00 [x]
  [ write a comment...            ] [Send]                    [+ Set reminder]
```

- `/` opens on Mine (tickets assigned to the user), open tickets only, sorted by priority then last update. Filters live in the URL.
- New ticket is a modal with the title first and every other field optional.
- On the ticket page each sidebar field saves itself on change, so two people editing different fields do not overwrite each other. The timeline refreshes with it.
- Other pages: tokens; admin categories, tags and users.
- Light and dark mode on every page. The navbar switch offers light, dark and system (default, follows the OS), is remembered per browser and is applied before first paint, so nothing flashes.
- The language switcher posts to the server, which sets the cookie and `users.locale`. The saved choice wins: login restores the cookie from the profile. Without a choice the UI follows the browser on every request, with English as the fallback; login stores the detected language in `users.browser_locale`, which emails use.

**GraphQL** (`/graphql`)
- Queries: `me`, `ticket`, `tickets(filter, limit<=100, offset)`, `users`, `categories`, `tags`. Only `ticket` returns history, watchers and reminders; the list does not.
- Mutations: `createTicket`, `updateTicket`, `addComment`, `addWatcher`, `removeWatcher`, `setReminder`, `deleteReminder`, create/update/delete for categories (name, color) and rename/delete for tags; ticket mutations create missing tags
- Types have no links back to tickets, so nesting is bounded. Tickets load relations with `selectinload`.
- Resolvers are async and run service calls through `anyio.to_thread` with their own session: Strawberry runs sync resolvers on the event loop.
- `docs/schema.graphql` is exported and checked in CI.

**MCP** (`/mcp`, streamable HTTP)
- Tools: `list_tickets`, `get_ticket`, `create_ticket`, `update_ticket`, `add_comment`, `add_watcher`, `remove_watcher`, `set_reminder`, `delete_reminder`, `list_options` (users, categories, tags, statuses, priorities)
- Category, tag, user and token administration is deliberately not exposed to agents.

In both APIs, an omitted field in an update stays unchanged and an explicit null clears it. Reminder times require a UTC offset. API errors are in English.

## Layout

```
src/ticket/
  __main__.py  app.py  config.py  domain.py  i18n.py
  db/          models.py session.py migrations/
  services/    auth.py tickets.py catalog.py watchers.py reminders.py mail.py
  web/         deps.py pagination.py routes/ templates/
  graphql_api.py  mcp_server.py  webhook.py
  locale/      messages.pot  de/LC_MESSAGES/
tests/  docs/SPEC.md  docs/schema.graphql  docker/keycloak/
Dockerfile compose.yaml pyproject.toml babel.cfg renovate.json .env.example
README.md CLAUDE.md .github/workflows/{ci,docker}.yml
```

### Reuse from the reference (`src/octodns_webui/`)

| Take | From |
|---|---|
| Locale negotiation, middleware, translated service errors | `i18n.py` |
| Login and callback, token create/verify/revoke | `web/routes/auth.py`, `services/auth.py` |
| Session dependency, `require_htmx`, bearer handling, modal helpers | `web/deps.py` |
| Error rendering, lifespan, mounting MCP as a `Route` | `app.py` |
| Token verifier and session context manager | `mcp_server.py` |
| `READ COMMITTED` engine, Alembic env, model test | `db/`, `tests/test_models.py` |
| Base layout, theme switch, modal, pager, empty state | `web/templates/`, `web/pagination.py` |
| Test fixtures, Dockerfile, compose, CI, Renovate | repository root, `tests/conftest.py` |

Drop everything about DNS, providers, changesets, health checks, metrics and audit. Replace the `odw` prefixes and the green "Kelp" theme with Tabler defaults.

## Operations

- `ticket serve` always migrates first. A MariaDB `GET_LOCK` around the upgrade keeps two starting replicas from migrating together. If a migration fails, the app does not start. `ticket migrate` runs it alone.
- Settings: `DATABASE_URL`, `SESSION_SECRET` (32+ characters), `BASE_URL`, `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `TIMEZONE`, `LOG_LEVEL`, `SMTP_HOST`, `SMTP_PORT` (587), `SMTP_SECURITY` (`starttls` default, `tls`, `none`), `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `WEBHOOK_URL`, `WEBHOOK_TOKEN`.
- Compose for development: MariaDB, Keycloak with an admin and a member account, Mailpit for emails, and the app.
- `ci.yml`: ruff, mypy, translation catalogs, GraphQL schema, pytest against MariaDB 12.3.
- `docker.yml`: build on pull requests; push `ghcr.io/moser-systems/ticket` for amd64 and arm64 from `main` and `v*` tags, only after the checks pass.
- `README.md` covers Entra setup (app registration, redirect URI `/auth/callback`, app role `admin`, assignment required), configuration, tokens, MCP client setup and adding a language.

## Build order

Each step ends with passing tests and one commit.

1. `git init`, project scaffold, settings, compose, CI
2. Models, first migration, startup migration with lock
3. Sign-in, session expiry, roles, base layout, language switcher
4. Ticket, history, watcher, category and tag services with tests
5. Web UI: list with filters, create modal, ticket page, admin pages
6. Email: outbox, sending loop, watcher updates, reminders, UI
7. API tokens, GraphQL, schema export
8. MCP server
9. German catalog, Dockerfile, image workflow, README, CLAUDE.md

The detailed implementation plan lives in `docs/superpowers/plans/`. Creating the GitHub repository and pushing stay with the user.

## Verification

**Automated**
- Services: filters, permissions, category color suggestion and rejection of unknown colors, category deletion in use, omitted versus null updates, literal `%` and `_` in search
- History: every change kind, no event for an unchanged value, no event if the change rolls back
- Watchers: reporter and assignee added automatically, reporter can be removed, no email for own actions, several quick changes combined into one email
- Email: reminder recipient (assignee, reassigned before firing, unassigned, deactivated), due and not due, two concurrent senders send once, retry after a connection error, one recipient's temporary or permanent error does not block others, give-up after 24 hours, retry of a failed email, timezone conversion across a DST change
- Auth: role from claims, 12-hour expiry, deactivated user, expired or revoked token, cookie refused on `/graphql` and `/mcp`, token refused on web routes, missing `HX-Request`
- The same ticket flow through web, GraphQL and MCP; `alembic check`; upgrade from an empty database; complete German catalog

**By hand**
1. `docker compose up --build`, sign in as both Keycloak users.
2. Create, assign, comment on, filter and close a ticket, and check its history and priority colors in both themes, in English and German, in a desktop and a phone-width browser.
3. Set a reminder two minutes ahead and read it in Mailpit; stop Mailpit, set another, restart it and confirm delivery. Change a ticket as one user and check that the watcher gets one combined email.
4. Create a token; run a GraphQL query and connect Claude Code to `/mcp`.
5. Before go-live, sign in once against the real Entra tenant, including the `admin` role. Keycloak cannot prove this part.

## Calls made without asking

- Admin role from Entra instead of a list of email addresses
- Reminder without an assignee goes to the person who set it
- A newly assigned person becomes a watcher automatically
- Watchers get no email for category, tag, watcher or reminder changes, nor for their own actions
- Updates are combined and sent after about 2 minutes
- Any team member can add or remove any watcher
- API tokens always expire; when someone leaves, an admin must also deactivate them in the app
- One category per ticket, category names not translated
- License Apache-2.0, as in the reference; easy to drop before the first push
