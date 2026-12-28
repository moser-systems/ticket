import time
from collections.abc import Iterator
from datetime import datetime
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Any

import jinja2
from fastapi import Depends, HTTPException, Request, Response
from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt
from markupsafe import Markup
from sqlalchemy.orm import Session

from ticket import i18n
from ticket.db.models import TicketEvent, User
from ticket.domain import Color, Priority, Status
from ticket.history import describe, local_time
from ticket.services.auth import require_admin, user_for_token
from ticket.services.reminders import failed_reminders
from ticket.timeutil import utcnow

SESSION_SECONDS = 12 * 3600

templates = Jinja2Templates(
    env=jinja2.Environment(
        loader=jinja2.FileSystemLoader(Path(__file__).parent / "templates"),
        autoescape=True,
        extensions=["jinja2.ext.i18n"],
    )
)
templates.env.policies["ext.i18n.trimmed"] = True  # {% trans %} whitespace as in the catalog
# request-scoped callables rather than install_gettext_translations(): the locale varies
templates.env.install_gettext_callables(  # type: ignore[attr-defined]
    i18n.gettext, i18n.ngettext, newstyle=True
)
templates.env.globals.update(
    html_lang=i18n.html_lang,
    languages=i18n.languages,
    label=i18n.label,
    LANG_COOKIE=i18n.COOKIE,
    app_version=version("ticket"),
)
templates.env.globals.update(Status=Status, Priority=Priority, Color=Color, utcnow=utcnow)

# raw HTML stays text; unsafe link schemes are refused by markdown-it itself
_markdown = (
    MarkdownIt("commonmark", {"html": False, "linkify": True, "breaks": True})
    .enable(["table", "strikethrough", "linkify"])
    .disable("image")  # would load from foreign servers
)


def _tz(context: jinja2.runtime.Context) -> str:
    tz: str = context["request"].app.state.settings.timezone
    return tz


@jinja2.pass_context
def _localtime(context: jinja2.runtime.Context, value: datetime) -> str:
    return local_time(value, _tz(context))


@jinja2.pass_context
def _describe(context: jinja2.runtime.Context, event: TicketEvent) -> str:
    return describe(event, _tz(context))


templates.env.filters.update(
    markdown=lambda text: Markup(_markdown.render(text)), localtime=_localtime, describe=_describe
)
# htmx event (HX-Trigger response header) that closes the shared modal (script in base.html)
CLOSE_MODAL = {"HX-Trigger": "closeModal"}


class LoginRequired(Exception):
    """Unauthenticated: redirect to /login (handler in app.py)."""


def redirect(url: str) -> Response:
    """Full-page navigation after a successful htmx request."""
    return Response(headers={"HX-Redirect": url})


def confirm(request: Request, **ctx: Any) -> Response:
    """Confirm modal; ctx: title, message, action, icon, method, url (+vals). The action button
    issues the real (mutating) request."""
    return templates.TemplateResponse(request, "partials/confirm.html", {"status": "danger"} | ctx)


def get_db(request: Request) -> Iterator[Session]:
    with request.app.state.session_factory() as s:
        yield s


Db = Annotated[Session, Depends(get_db)]


def web_user(request: Request, db: Db) -> User:
    """Session cookie only: API tokens must not reach web routes (e.g. to mint new tokens)."""
    if "authorization" in request.headers:
        raise HTTPException(401, "web pages accept session login only")
    # counted from login: the cookie itself is renewed with every response
    fresh = time.time() - request.session.get("login_at", 0) < SESSION_SECONDS
    user = db.get(User, request.session.get("user_id", 0)) if fresh else None
    if user is None or not user.active:
        # not clear(): other tabs may be in the middle of signing in
        request.session.pop("user_id", None)
        raise LoginRequired
    request.state.failed_reminders = failed_reminders(db, user)  # notice in base.html
    return user


WebUser = Annotated[User, Depends(web_user)]


def web_admin(user: WebUser) -> User:
    require_admin(user)
    return user


WebAdmin = Annotated[User, Depends(web_admin)]


def api_user(request: Request) -> int:
    """Id of the bearer token's user. No cookies, hence no CSRF surface."""
    scheme, _, raw = request.headers.get("authorization", "").partition(" ")
    with request.app.state.session_factory.begin() as s:  # commits last_used_at
        user = user_for_token(s, raw.strip()) if scheme.lower() == "bearer" else None
        if user is None:
            raise HTTPException(
                401, "valid bearer token required", headers={"WWW-Authenticate": "Bearer"}
            )
        return user.id


def is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def require_htmx(request: Request) -> None:
    # CSRF guard for cookie auth, with SameSite=lax (so GETs must never mutate)
    if request.method not in ("GET", "HEAD") and not is_htmx(request):
        raise HTTPException(403, "missing HX-Request header")


def safe_next(target: str | None) -> str:
    """Page to show after login; anything but a path on this site becomes the start page."""
    if (
        target
        and target.startswith("/")
        and not target.startswith(("//", "/\\"))
        and target.isprintable()  # browsers drop tabs and line breaks: "/<tab>/evil.example"
        and len(target) <= 200  # part of the state in the session cookie, at most 4 KB in all
    ):
        return target
    return "/"
