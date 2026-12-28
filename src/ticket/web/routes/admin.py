from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request, Response

from ticket.i18n import gettext, ngettext
from ticket.services import catalog
from ticket.services.auth import get_user, list_tokens, list_users, set_active
from ticket.web.deps import Db, WebAdmin, confirm, redirect, require_htmx, templates

router = APIRouter(prefix="/admin", dependencies=[Depends(require_htmx)])
Text = Annotated[str, Form()]


@router.get("/categories")
def categories(request: Request, db: Db, user: WebAdmin) -> Response:
    ctx = {"user": user, "categories": catalog.list_categories(db)}
    return templates.TemplateResponse(request, "admin/categories.html", ctx)


@router.get("/categories/new")
def new_category(request: Request, db: Db, user: WebAdmin) -> Response:
    ctx = {"category": None, "color": catalog.suggest_color(db)}
    return templates.TemplateResponse(request, "partials/category_form.html", ctx)


@router.post("/categories")
def create_category(db: Db, user: WebAdmin, color: Text, name: Text = "") -> Response:
    catalog.create_category(db, user, name, color)
    db.commit()
    return redirect("/admin/categories")


@router.get("/categories/{category_id}")
def edit_category(request: Request, db: Db, user: WebAdmin, category_id: int) -> Response:
    category = catalog.get_category(db, category_id)
    ctx = {"category": category, "color": category.color}
    return templates.TemplateResponse(request, "partials/category_form.html", ctx)


@router.post("/categories/{category_id}")
def save_category(
    db: Db, user: WebAdmin, category_id: int, color: Text, name: Text = ""
) -> Response:
    catalog.update_category(db, user, category_id, name, color)
    db.commit()
    return redirect("/admin/categories")


@router.get("/categories/{category_id}/delete")
def confirm_delete_category(request: Request, db: Db, user: WebAdmin, category_id: int) -> Response:
    category = catalog.get_category(db, category_id)
    return confirm(
        request,
        title=gettext("Delete category"),
        message=gettext("Delete the category “%(name)s”?") % {"name": category.name},
        action=gettext("Delete"),
        icon="trash",
        method="delete",
        url=f"/admin/categories/{category_id}",
    )


@router.delete("/categories/{category_id}")
def delete_category(db: Db, user: WebAdmin, category_id: int) -> Response:
    catalog.delete_category(db, user, category_id)
    db.commit()
    return redirect("/admin/categories")


@router.get("/tags")
def tags(request: Request, db: Db, user: WebAdmin) -> Response:
    ctx = {"user": user, "tags": catalog.list_tags(db)}
    return templates.TemplateResponse(request, "admin/tags.html", ctx)


@router.get("/tags/{tag_id}")
def edit_tag(request: Request, db: Db, user: WebAdmin, tag_id: int) -> Response:
    ctx = {"tag": catalog.get_tag(db, tag_id)}
    return templates.TemplateResponse(request, "partials/tag_form.html", ctx)


@router.post("/tags/{tag_id}")
def rename_tag(db: Db, user: WebAdmin, tag_id: int, name: Text = "") -> Response:
    catalog.rename_tag(db, user, tag_id, name)
    db.commit()
    return redirect("/admin/tags")


@router.get("/tags/{tag_id}/delete")
def confirm_delete_tag(request: Request, db: Db, user: WebAdmin, tag_id: int) -> Response:
    tag, n = catalog.get_tag(db, tag_id), catalog.tag_usage(db, tag_id)
    message = ngettext(
        "Delete the tag “%(name)s”? It is removed from %(n)s ticket.",
        "Delete the tag “%(name)s”? It is removed from %(n)s tickets.",
        n,
    )
    return confirm(
        request,
        title=gettext("Delete tag"),
        message=message % {"name": tag.name, "n": n},
        action=gettext("Delete"),
        icon="trash",
        method="delete",
        url=f"/admin/tags/{tag_id}",
    )


@router.delete("/tags/{tag_id}")
def delete_tag(db: Db, user: WebAdmin, tag_id: int) -> Response:
    catalog.delete_tag(db, user, tag_id)
    db.commit()
    return redirect("/admin/tags")


@router.get("/users")
def users(request: Request, db: Db, user: WebAdmin) -> Response:
    ctx = {"user": user, "users": list_users(db)}
    return templates.TemplateResponse(request, "admin/users.html", ctx)


@router.get("/users/{user_id}/deactivate")
def confirm_deactivate(request: Request, db: Db, user: WebAdmin, user_id: int) -> Response:
    return confirm(
        request,
        title=gettext("Deactivate user"),
        message=gettext("Sign-in, API tokens and emails stop at once. Tickets stay unchanged."),
        action=gettext("Deactivate"),
        icon="user-off",
        method="post",
        url=f"/admin/users/{user_id}",
        vals={"active": False},
    )


@router.post("/users/{user_id}")
def save_user(db: Db, user: WebAdmin, user_id: int, active: Annotated[bool, Form()]) -> Response:
    set_active(db, user, user_id, active)
    db.commit()
    return redirect("/admin/users")


@router.get("/users/{user_id}/tokens")
def user_tokens(request: Request, db: Db, user: WebAdmin, user_id: int) -> Response:
    owner = get_user(db, user_id)
    ctx = {"user": user, "owner": owner, "tokens": list_tokens(db, owner)}
    return templates.TemplateResponse(request, "tokens.html", ctx)
