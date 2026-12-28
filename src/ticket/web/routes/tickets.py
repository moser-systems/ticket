from datetime import timedelta
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, Form, Request, Response
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from ticket.db.models import User
from ticket.domain import Msg, Priority, Status, ValidationFailed, parse_id
from ticket.services import outbox, reminders, watchers
from ticket.services import tickets as svc
from ticket.services.auth import list_users
from ticket.services.catalog import list_categories, list_tags
from ticket.timeutil import local_to_utc, utc_to_local, utcnow
from ticket.web.deps import CLOSE_MODAL, Db, WebUser, redirect, require_htmx, templates
from ticket.web.pagination import PER_PAGE, Page

router = APIRouter(dependencies=[Depends(require_htmx)])


async def _form(request: Request) -> FormData:
    """Raw form: FastAPI's Form() cannot tell an empty field (clear it) from a missing one."""
    return await request.form()


RawForm = Annotated[FormData, Depends(_form)]


def _optional_id(value: str) -> int | None:
    number = parse_id(value)
    if value and number is None:
        raise ValidationFailed(Msg("unknown value: %(value)s", value=value[:20]))
    return number


def _patch(form: FormData) -> svc.TicketPatch:
    patch: dict[str, Any] = {
        k: str(form[k]) for k in ("title", "description", "status", "priority") if k in form
    }
    for key in ("category_id", "assignee_id"):
        if key in form:
            patch[key] = _optional_id(str(form[key]))
    return cast(svc.TicketPatch, patch)


def _choices(db: Session) -> dict[str, Any]:
    return {
        "categories": list_categories(db),
        "users": list_users(db, active_only=True),
        "all_tags": list_tags(db),
    }


@router.get("/")
def index(
    request: Request,
    db: Db,
    user: WebUser,
    scope: str = "all",
    q: str = "",
    status: str = "open",
    priority: str = "",
    category: str = "",
    tag: str = "",
    page: str = "1",
) -> Response:
    # anything unknown counts as "not set": links may outlive a category or a status
    statuses = {"all": list(Status)} | {s.value: [s] for s in Status}
    flt = svc.TicketFilter(
        query=q,
        statuses=statuses.get(status),
        priority=Priority(priority) if priority in Priority else None,
        category_id=parse_id(category),
        tag=tag or None,
        assignee_id=user.id if scope == "mine" else None,
    )
    pager = Page(parse_id(page) or 1, 0)
    tickets, total = svc.list_tickets(db, flt, PER_PAGE, pager.offset)
    pager = Page(pager.page, total)
    if pager.page > pager.pages:
        pager = Page(pager.pages, total)
        tickets, _ = svc.list_tickets(db, flt, PER_PAGE, pager.offset)
    params = {
        "scope": "mine" if scope == "mine" else "",
        "q": q,
        "status": status if status in statuses else "",
        "priority": flt.priority or "",
        "category": category,
        "tag": tag,
    }
    ctx = {"user": user, "tickets": tickets, "page": pager}
    ctx |= {"params": params, "link_params": {k: v for k, v in params.items() if v}}
    ctx |= _choices(db)
    return templates.TemplateResponse(request, "tickets/list.html", ctx)


@router.get("/tickets/new")
def new(request: Request, db: Db, user: WebUser) -> Response:
    ctx = {"ticket": None, "user": user} | _choices(db)
    return templates.TemplateResponse(request, "partials/ticket_form.html", ctx)


@router.post("/tickets")
def create(db: Db, user: WebUser, form: RawForm) -> Response:
    data = _patch(form)
    data["tags"] = [t for t in str(form.get("tags", "")).split(",") if t.strip()]
    ticket = svc.create_ticket(db, user, data)
    db.commit()
    return redirect(f"/tickets/{ticket.id}")


def _context(db: Session, user: User, ticket_id: int) -> dict[str, Any]:
    return {
        "user": user,
        "ticket": svc.get_ticket(db, ticket_id),
        "events": svc.timeline(db, ticket_id),
        # sent ones are in the history
        "reminders": [r for r in reminders.list_reminders(db, ticket_id) if r.fired_at is None],
        "failed_emails": outbox.failed_emails(db, ticket_id),
    } | _choices(db)


def _update(
    request: Request, db: Session, user: User, ticket_id: int, commented: bool = False
) -> Response:
    """Fresh header, sidebar and history, swapped out of band."""
    ctx = _context(db, user, ticket_id) | {"commented": commented}
    request.state.failed_reminders = reminders.failed_reminders(db, user)
    return templates.TemplateResponse(
        request, "partials/ticket_update.html", ctx, headers=CLOSE_MODAL
    )


@router.get("/tickets/{ticket_id}")
def detail(request: Request, db: Db, user: WebUser, ticket_id: int) -> Response:
    ctx = _context(db, user, ticket_id)
    return templates.TemplateResponse(request, "tickets/detail.html", ctx)


@router.get("/tickets/{ticket_id}/edit")
def edit(request: Request, db: Db, user: WebUser, ticket_id: int) -> Response:
    ctx = {"ticket": svc.get_ticket(db, ticket_id)}
    return templates.TemplateResponse(request, "partials/ticket_form.html", ctx)


@router.post("/tickets/{ticket_id}")
def save(request: Request, db: Db, user: WebUser, ticket_id: int, form: RawForm) -> Response:
    patch = _patch(form)
    if "add_tag" in form or "remove_tag" in form:
        # one tag at a time on the locked ticket, so parallel edits do not undo each other
        names = [t.name for t in svc.lock_ticket(db, ticket_id).tags]
        if "add_tag" in form:
            names.append(str(form["add_tag"]))
        patch["tags"] = [n for n in names if n != form.get("remove_tag")]
    svc.update_ticket(db, user, ticket_id, patch)
    db.commit()
    return _update(request, db, user, ticket_id)


@router.post("/tickets/{ticket_id}/comments")
def comment(
    request: Request, db: Db, user: WebUser, ticket_id: int, body: Annotated[str, Form()] = ""
) -> Response:
    svc.add_comment(db, user, ticket_id, body)
    db.commit()
    return _update(request, db, user, ticket_id, commented=True)


@router.post("/tickets/{ticket_id}/watchers")
def add_watcher(
    request: Request, db: Db, user: WebUser, ticket_id: int, user_id: Annotated[int, Form()]
) -> Response:
    watchers.add_watcher(db, user, ticket_id, user_id)
    db.commit()
    return _update(request, db, user, ticket_id)


@router.delete("/tickets/{ticket_id}/watchers/{user_id}")
def remove_watcher(
    request: Request, db: Db, user: WebUser, ticket_id: int, user_id: int
) -> Response:
    watchers.remove_watcher(db, user, ticket_id, user_id)
    db.commit()
    return _update(request, db, user, ticket_id)


@router.get("/tickets/{ticket_id}/reminders/new")
def new_reminder(request: Request, db: Db, user: WebUser, ticket_id: int) -> Response:
    today = utc_to_local(utcnow(), request.app.state.settings.timezone).date()
    ctx = {
        "ticket": svc.get_ticket(db, ticket_id),
        "quick_dates": {days: today + timedelta(days=days) for days in (7, 14, 30, 60, 90)},
    }
    return templates.TemplateResponse(request, "partials/reminder_form.html", ctx)


@router.post("/tickets/{ticket_id}/reminders")
def set_reminder(
    request: Request,
    db: Db,
    user: WebUser,
    ticket_id: int,
    remind_at: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
) -> Response:
    utc = local_to_utc(remind_at, request.app.state.settings.timezone)
    reminders.set_reminder(db, user, ticket_id, utc, note)
    db.commit()
    return _update(request, db, user, ticket_id)


@router.delete("/reminders/{reminder_id}")
def delete_reminder(request: Request, db: Db, user: WebUser, reminder_id: int) -> Response:
    ticket_id = reminders.get_reminder(db, reminder_id).ticket_id
    reminders.delete_reminder(db, user, reminder_id)
    db.commit()
    return _update(request, db, user, ticket_id)


@router.post("/emails/{outbox_id}/retry")
def retry_email(request: Request, db: Db, user: WebUser, outbox_id: int) -> Response:
    ticket_id = outbox.retry_email(db, user, outbox_id).ticket_id
    db.commit()
    return _update(request, db, user, ticket_id)
