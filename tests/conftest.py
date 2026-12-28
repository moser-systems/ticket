import os
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from ticket.db.models import Base, User
from ticket.db.session import make_engine, make_session_factory
from ticket.domain import Role

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "mysql+pymysql://root:test@127.0.0.1:3308/ticket_test"
)
ZRH = "Europe/Zurich"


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
            conn.execute(text(f"TRUNCATE TABLE `{table.name}`"))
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
