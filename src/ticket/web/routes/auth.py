import secrets
import time
from typing import Annotated, Any

from authlib.integrations.base_client import OAuthError
from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from joserfc.errors import JoseError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from ticket import i18n
from ticket.db.models import User
from ticket.domain import Msg, PermissionDenied, ValidationFailed
from ticket.services.auth import upsert_oidc_user
from ticket.web.deps import Db, require_htmx, safe_next, templates

router = APIRouter()


def _oidc(request: Request) -> Any:
    if request.app.state.oauth is None:
        raise HTTPException(503, "sign-in is not configured")
    return request.app.state.oauth.oidc


def _set_language(request: Request, response: Response, locale: str | None) -> None:
    """None follows the browser."""
    if locale is None:
        response.delete_cookie(i18n.COOKIE)
        return
    secure = request.app.state.settings.base_url.startswith("https")
    response.set_cookie(
        i18n.COOKIE, locale, max_age=31536000, samesite="lax", httponly=True, secure=secure
    )


@router.get("/login")
async def login(request: Request, next: str = "/") -> Response:
    redirect_uri = request.app.state.settings.base_url.rstrip("/") + "/auth/callback"
    # the page to return to travels in the state, so every tab gets its own
    state = secrets.token_urlsafe(16) + safe_next(next)
    resp: Response = await _oidc(request).authorize_redirect(request, redirect_uri, state=state)
    return resp


@router.get("/auth/callback")
async def callback(request: Request, db: Db, state: str = "") -> Response:
    _, slash, path = state.partition("/")
    target = safe_next(slash + path)
    try:
        claims = (await _oidc(request).authorize_access_token(request))["userinfo"]
        browser_locale = i18n.negotiate(request.headers.get("accept-language", ""))
        user = upsert_oidc_user(db, claims, browser_locale)
    except (OAuthError, JoseError, KeyError, ValidationFailed) as e:
        if isinstance(e, OAuthError) and "user_id" in request.session:
            # another tab signed in at the same moment and replaced the cookie
            return RedirectResponse(target, status_code=303)
        raise HTTPException(400, "sign-in failed, please try again") from e
    if not user.active:
        raise PermissionDenied(Msg("your account is deactivated"))
    db.commit()
    request.session.update(user_id=user.id, login_at=int(time.time()))
    response = RedirectResponse(target, status_code=303)
    _set_language(request, response, user.locale)
    return response


@router.post("/logout", dependencies=[Depends(require_htmx)])
def logout(request: Request) -> Response:
    request.session.clear()
    return Response(headers={"HX-Redirect": "/signed-out"})


@router.get("/signed-out")
def signed_out(request: Request) -> Response:
    # not /login: Microsoft would sign the user straight back in
    return templates.TemplateResponse(request, "signed_out.html")


@router.post("/language", dependencies=[Depends(require_htmx)])
def language(request: Request, db: Db, locale: Annotated[str, Form()]) -> Response:
    if locale != "auto" and locale not in i18n.available_locales():
        raise ValidationFailed(Msg("unknown language"))
    choice = None if locale == "auto" else locale
    if user := db.get(User, request.session.get("user_id", 0)):
        user.locale = choice
        db.commit()
    response = Response(headers={"HX-Refresh": "true"})
    _set_language(request, response, choice)
    return response


@router.get("/health")
def health(db: Db) -> Response:
    try:
        db.execute(text("SELECT 1"))
    except SQLAlchemyError:
        return JSONResponse({"status": "error"}, status_code=503)
    return JSONResponse({"status": "ok"})
