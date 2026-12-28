import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from urllib.parse import quote

from authlib.integrations.starlette_client import OAuth
from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from mcp.server.transport_security import TransportSecuritySettings
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.routing import Route

from ticket.config import Settings
from ticket.db.session import make_engine, make_session_factory
from ticket.domain import (
    ConflictError,
    DomainError,
    Msg,
    NotFound,
    PermissionDenied,
    ValidationFailed,
)
from ticket.graphql_api import build_router
from ticket.i18n import N_, LocaleMiddleware, request_locale, translate, use_locale
from ticket.mcp_server import build_mcp
from ticket.services.mail import SmtpSender, run_loop, run_once
from ticket.timeutil import utcnow
from ticket.web.deps import LoginRequired, is_htmx, templates
from ticket.web.routes import admin, auth, tickets, tokens
from ticket.webhook import make_client, send_due

STATUS_CODES: dict[type[DomainError], int] = {
    NotFound: 404,
    PermissionDenied: 403,
    ConflictError: 409,
    ValidationFailed: 422,
}
# messages of plain HTTP errors, translated when shown
HTTP_ERRORS = (
    N_("Not Found"),
    N_("Method Not Allowed"),
    N_("missing HX-Request header"),
    N_("sign-in failed, please try again"),
    N_("sign-in is not configured"),
    N_("web pages accept session login only"),
)


def _oauth(settings: Settings) -> OAuth | None:
    if not settings.oidc_issuer:
        return None
    oauth = OAuth()
    oauth.register(
        "oidc",
        client_id=settings.oidc_client_id,
        client_secret=settings.oidc_client_secret,
        server_metadata_url=f"{settings.oidc_issuer.rstrip('/')}/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )
    return oauth


def _error_page(
    request: Request,
    code: int,
    messages: Sequence[str],
    headers: Mapping[str, str] | None = None,
    sign_in: bool = False,
) -> Response:
    ctx = {
        "level": "danger",
        "messages": [translate(m) for m in messages],
        "sign_in": sign_in,
    }
    if not is_htmx(request):
        return templates.TemplateResponse(
            request, "error.html", ctx, status_code=code, headers=headers
        )
    # htmx 4 swaps error responses too: send them to the flash area of the page, or of the open
    # modal (requests from inside it carry HX-Modal, see base.html)
    hx = {
        "HX-Retarget": "#modal-flash" if request.headers.get("hx-modal") else "#flash",
        "HX-Reswap": "innerHTML",
        # the requesting element's hx-select would filter the message out
        "HX-Reselect": ".flash-messages",
    }
    return templates.TemplateResponse(
        request, "partials/flash.html", ctx, status_code=code, headers=hx | dict(headers or {})
    )


def create_app(settings: Settings, start_loops: bool = True) -> FastAPI:
    engine = make_engine(settings.database_url)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        stop = asyncio.Event()
        factory = app.state.session_factory
        loops = []
        if start_loops and settings.mail_enabled:
            sender = SmtpSender(settings)
            loops.append(run_loop(lambda: run_once(factory, sender, settings, utcnow()), stop))
        if start_loops and settings.webhook_url:
            # a loop of its own, so that a slow webhook does not delay emails
            client = make_client(settings)
            loops.append(run_loop(lambda: send_due(factory, client, settings, utcnow()), stop))
        tasks = [asyncio.create_task(loop) for loop in loops]
        async with mcp.session_manager.run():
            yield
        stop.set()
        await asyncio.gather(*tasks)
        engine.dispose()

    app = FastAPI(
        title="Ticket", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.settings = settings
    app.state.session_factory = make_session_factory(
        engine, settings.mail_enabled, bool(settings.webhook_url)
    )
    app.state.oauth = _oauth(settings)
    mcp = build_mcp(app.state.session_factory, settings)
    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        # Bearer-only: a rebinding page cannot attach the token, so Host checks add nothing
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    app.add_middleware(LocaleMiddleware)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret,
        same_site="lax",  # strict would drop the cookie on the redirect back from the IdP
        https_only=settings.base_url.startswith("https"),
    )

    @app.exception_handler(DomainError)
    async def domain_error(request: Request, exc: DomainError) -> Response:
        return _error_page(request, STATUS_CODES[type(exc)], exc.errors)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if request.url.path == "/graphql":
            return await http_exception_handler(request, exc)
        return _error_page(request, exc.status_code, [str(exc.detail)], exc.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> Response:
        fields = ", ".join(str(e["loc"][-1]) for e in exc.errors())
        return _error_page(request, 422, [Msg("invalid input: %(fields)s", fields=fields)])

    @app.exception_handler(LoginRequired)
    async def login_required(request: Request, exc: LoginRequired) -> Response:
        if is_htmx(request):
            # no redirect: it would throw away what the user has typed
            ended = Msg("Your session has ended. Sign in in a new tab, then try again here.")
            return _error_page(request, 401, [ended], sign_in=True)
        query = f"?{request.url.query}" if request.url.query else ""
        target = quote(request.url.path + query) if request.method == "GET" else "/"
        return RedirectResponse(f"/login?next={target}", status_code=303)

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception) -> Response:
        # runs outside the middlewares; the server logs the exception afterwards
        if request.url.path in ("/graphql", "/mcp"):
            return JSONResponse({"detail": "internal error"}, status_code=500)
        with use_locale(request_locale(request.headers)):
            failed = Msg("Something went wrong. Reload the page to see what was saved.")
            return _error_page(request, 500, [failed])

    app.include_router(auth.router)
    app.include_router(tickets.router)
    app.include_router(admin.router)
    app.include_router(tokens.router)
    app.include_router(build_router(), prefix="/graphql")
    # A Route, not a Mount: a Mount would redirect /mcp to /mcp/. The sub-app's own lifespan is
    # not run; its session manager runs in ours.
    app.router.routes.append(Route("/mcp", mcp_app, include_in_schema=False))
    return app
