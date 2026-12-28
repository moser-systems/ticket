import os
from collections.abc import Callable, Iterator
from datetime import timedelta
from email.message import EmailMessage
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from ticket.app import create_app
from ticket.config import Settings
from ticket.db.models import Base, Ticket, User
from ticket.db.session import make_engine, make_session_factory
from ticket.domain import Role
from ticket.services.mail import run_once
from ticket.services.tickets import create_ticket
from ticket.timeutil import utcnow

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "mysql+pymysql://root:test@127.0.0.1:3308/ticket_test"
)
# a test that blocks itself on a row lock should fail fast
TEST_DATABASE_URL += "?init_command=SET innodb_lock_wait_timeout=5"
ZRH = "Europe/Zurich"
HX = {"HX-Request": "true"}


@pytest.fixture(scope="session")
def engine() -> Iterator[Engine]:
    eng = make_engine(TEST_DATABASE_URL)
    assert (eng.url.database or "").endswith("_test"), "refusing to drop a non-test database"
    Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def factory(engine: Engine) -> Any:
    """Session factory on an emptied database."""
    with engine.begin() as conn:
        conn.execute(text("SET FOREIGN_KEY_CHECKS=0"))
        for table in Base.metadata.sorted_tables:
            conn.execute(text(f"DELETE FROM `{table.name}`"))
        conn.execute(text("SET FOREIGN_KEY_CHECKS=1"))
    return make_session_factory(engine, mail_enabled=True)


@pytest.fixture
def db(factory: Any) -> Iterator[Session]:
    with factory() as session:
        yield session


@pytest.fixture
def make_user(db: Session) -> Callable[..., User]:
    def make(
        name: str, role: Role = Role.member, active: bool = True, locale: str | None = "en"
    ) -> User:
        user = User(
            subject=name,
            email=f"{name.lower()}@example.com",
            name=name,
            role=role,
            active=active,
            locale=locale,
        )
        db.add(user)
        db.commit()
        return user

    return make


@pytest.fixture
def ben(make_user: Callable[..., User]) -> User:
    return make_user("Ben")


@pytest.fixture
def anna(make_user: Callable[..., User]) -> User:
    return make_user("Anna")


@pytest.fixture
def carl(make_user: Callable[..., User]) -> User:
    return make_user("Carl")


@pytest.fixture
def admin(make_user: Callable[..., User]) -> User:
    return make_user("Ada", role=Role.admin)


class _FakeOIDC:
    """Stands in for the Authlib client: the callback returns fixed claims."""

    def __init__(self) -> None:
        self.claims: dict[str, Any] = {}

    async def authorize_access_token(self, request: object) -> dict[str, object]:
        return {"userinfo": self.claims}


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=TEST_DATABASE_URL,
        session_secret="test-session-secret-0123456789abcdef",
        smtp_host="mail.invalid",
        smtp_from="ticket@example.com",
    )


@pytest.fixture
def app(factory: Any, settings: Settings) -> Any:
    app = create_app(settings, start_mailer=False)
    app.state.oauth = SimpleNamespace(oidc=_FakeOIDC())
    return app


@pytest.fixture
def client(app: Any) -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


@pytest.fixture
def login(client: TestClient, app: Any) -> Callable[..., Any]:
    """Runs the OIDC callback for a user and returns its response."""

    def do(user: User, **claims: Any) -> Any:
        app.state.oauth.oidc.claims = {
            "oid": user.subject,
            "email": user.email,
            "name": user.name,
            "roles": ["admin"] if user.role == Role.admin else [],
        } | claims
        r = client.get("/auth/callback", follow_redirects=False)
        assert r.status_code == 303, r.text
        return r

    return do


@pytest.fixture
def ticket(db: Session, ben: User) -> Ticket:
    t = create_ticket(db, ben, {"title": "Printer offline", "assignee_id": None})
    db.commit()
    return t


@pytest.fixture
def web(client: TestClient, login: Callable[..., Any], ben: User) -> TestClient:
    """Client signed in as Ben, a member."""
    login(ben)
    return client


@pytest.fixture
def admin_web(client: TestClient, login: Callable[..., Any], admin: User) -> TestClient:
    login(admin)
    return client


class FakeSender:
    def __init__(self) -> None:
        self.sent: list[EmailMessage] = []
        self.fail: dict[str, Exception] = {}
        self.fail_all: Exception | None = None

    def send(self, msg: EmailMessage) -> None:
        if error := self.fail_all or self.fail.get(msg["To"]):
            raise error
        self.sent.append(msg)


@pytest.fixture
def sender() -> FakeSender:
    return FakeSender()


@pytest.fixture
def run(factory: Any, sender: FakeSender, settings: Settings, db: Session) -> Callable[..., Any]:
    """Commits, runs one delivery round `minutes` from now and returns the emails it sent."""

    def do(minutes: float = 0) -> list[EmailMessage]:
        db.commit()
        before = len(sender.sent)
        run_once(factory, sender, settings, utcnow() + timedelta(minutes=minutes))
        db.expire_all()
        return sender.sent[before:]

    return do
