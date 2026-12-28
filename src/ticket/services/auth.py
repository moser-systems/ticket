import hashlib
import secrets
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ticket.db.models import ApiToken, OutboxEmail, User
from ticket.domain import (
    NAME_MAX,
    Msg,
    NotFound,
    PermissionDenied,
    Role,
    ValidationFailed,
    clean_line,
)
from ticket.timeutil import utcnow

TOKEN_PREFIX = "tkt_"
TOKEN_MAX_DAYS = 365


def upsert_oidc_user(s: Session, claims: Mapping[str, Any], browser_locale: str) -> User:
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
    user.browser_locale = browser_locale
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


def get_user(s: Session, user_id: int) -> User:
    user = s.get(User, user_id)
    if user is None:
        raise NotFound(Msg("user not found"))
    return user


def set_active(s: Session, actor: User, user_id: int, active: bool) -> None:
    require_admin(actor)
    user = get_user(s, user_id)
    if user.id == actor.id:
        raise PermissionDenied(Msg("you cannot deactivate yourself"))
    user.active = active
    if not active:
        s.execute(
            delete(OutboxEmail).where(OutboxEmail.user_id == user.id, OutboxEmail.sent_at.is_(None))
        )


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def create_token(s: Session, user: User, name: str, days: int = 90) -> tuple[ApiToken, str]:
    """The token and its secret, which is not stored and cannot be shown again."""
    if not 1 <= days <= TOKEN_MAX_DAYS:
        raise ValidationFailed(Msg("a token is valid for 1 to %(max)s days", max=TOKEN_MAX_DAYS))
    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    now = utcnow()
    token = ApiToken(
        user=user,
        name=clean_line(name, NAME_MAX),
        token_hash=_hash(raw),
        created_at=now,
        expires_at=now + timedelta(days=days),
    )
    s.add(token)
    s.flush()
    return token, raw


def list_tokens(s: Session, user: User) -> list[ApiToken]:
    query = select(ApiToken).where(ApiToken.user_id == user.id).order_by(ApiToken.id)
    return list(s.scalars(query))


def get_token(s: Session, actor: User, token_id: int) -> ApiToken:
    """A token the actor may revoke: their own, or any for admins."""
    token = s.get(ApiToken, token_id)
    if token is None:
        raise NotFound(Msg("token not found"))
    if token.user_id != actor.id:
        require_admin(actor)
    return token


def revoke_token(s: Session, actor: User, token_id: int) -> None:
    s.delete(get_token(s, actor, token_id))
    s.flush()


def user_for_token(s: Session, raw: str) -> User | None:
    token = s.scalars(select(ApiToken).where(ApiToken.token_hash == _hash(raw))).one_or_none()
    now = utcnow()
    if token is None or token.expires_at <= now or not token.user.active:
        return None
    token.last_used_at = now
    return token.user
