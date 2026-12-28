from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request, Response

from ticket.i18n import gettext
from ticket.services.auth import create_token, get_token, list_tokens, revoke_token
from ticket.web.deps import Db, WebUser, confirm, redirect, require_htmx, templates

router = APIRouter(prefix="/tokens", dependencies=[Depends(require_htmx)])


@router.get("")
def index(request: Request, db: Db, user: WebUser) -> Response:
    ctx = {"user": user, "owner": user, "tokens": list_tokens(db, user)}
    return templates.TemplateResponse(request, "tokens.html", ctx)


@router.get("/new")
def new(request: Request, user: WebUser) -> Response:
    return templates.TemplateResponse(request, "partials/token_form.html")


@router.post("")
def create(
    request: Request,
    db: Db,
    user: WebUser,
    name: Annotated[str, Form()] = "",
    days: Annotated[int, Form()] = 90,
) -> Response:
    _, raw = create_token(db, user, name, days)
    db.commit()
    return templates.TemplateResponse(
        request, "partials/token_created.html", {"raw": raw}, headers={"Cache-Control": "no-store"}
    )


@router.get("/{token_id}/revoke")
def confirm_revoke(request: Request, db: Db, user: WebUser, token_id: int) -> Response:
    token = get_token(db, user, token_id)
    message = gettext("Programs using the token “%(name)s” lose access at once.")
    return confirm(
        request,
        title=gettext("Revoke token"),
        message=message % {"name": token.name},
        action=gettext("Revoke"),
        icon="key-off",
        method="delete",
        url=f"/tokens/{token_id}",
    )


@router.delete("/{token_id}")
def revoke(db: Db, user: WebUser, token_id: int) -> Response:
    owner_id = get_token(db, user, token_id).user_id
    revoke_token(db, user, token_id)
    db.commit()
    return redirect("/tokens" if owner_id == user.id else f"/admin/users/{owner_id}/tokens")
