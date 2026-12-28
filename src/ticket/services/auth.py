from collections.abc import Mapping
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ticket.db.models import OutboxEmail, User
from ticket.domain import Msg, NotFound, PermissionDenied, Role, ValidationFailed


def upsert_oidc_user(s: Session, claims: Mapping[str, Any], locale: str) -> User:
    """User for verified ID token claims. Entra's `oid` never changes; other providers send only
    `sub`. The admin role is an Entra app role and follows the claim on every login."""
    subject = claims.get("oid") or claims.get("sub")
    email = claims.get("email") or claims.get("preferred_username")
    if not subject or not email:
        raise ValidationFailed("the identity provider sent no user id or no email address")
    user = s.scalars(select(User).where(User.subject == subject)).one_or_none()
    if user is None:
        user = User(subject=subject, active=True)
        s.add(user)
    user.email = email
    user.name = claims.get("name") or email
    user.role = Role.admin if "admin" in (claims.get("roles") or []) else Role.member
    user.locale = user.locale or locale
    s.flush()
    return user


def require_admin(user: User) -> None:
    if user.role != Role.admin:
        raise PermissionDenied(Msg("only admins may do this"))


def list_users(s: Session, active_only: bool = False) -> list[User]:
    query = select(User).order_by(User.name, User.id)
    return list(s.scalars(query.where(User.active) if active_only else query))


def get_active_user(s: Session, user_id: int) -> User:
    user = s.get(User, user_id)
    if user is None or not user.active:
        raise ValidationFailed(Msg("this person does not exist or is deactivated"))
    return user


def set_active(s: Session, actor: User, user_id: int, active: bool) -> None:
    require_admin(actor)
    user = s.get(User, user_id)
    if user is None:
        raise NotFound(Msg("user not found"))
    if user.id == actor.id:
        raise PermissionDenied(Msg("you cannot deactivate yourself"))
    user.active = active
    if not active:
        s.execute(
            delete(OutboxEmail).where(OutboxEmail.user_id == user.id, OutboxEmail.sent_at.is_(None))
        )
