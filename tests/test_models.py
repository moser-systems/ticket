import threading
from collections.abc import Iterator

import pytest
from alembic import command
from conftest import TEST_DATABASE_URL
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from ticket.__main__ import alembic_config, run_migrations
from ticket.db.models import Base, Tag

SERVER, _, _ = TEST_DATABASE_URL.rpartition("/")
MIGR_URL = f"{SERVER}/ticket_migr_test"  # used by this file only


@pytest.fixture
def empty_url() -> Iterator[str]:
    root = create_engine(f"{SERVER}/", isolation_level="AUTOCOMMIT")
    with root.connect() as c:
        c.execute(text("DROP DATABASE IF EXISTS ticket_migr_test"))
        c.execute(text("CREATE DATABASE ticket_migr_test"))
        yield MIGR_URL
        c.execute(text("DROP DATABASE ticket_migr_test"))
    root.dispose()


def test_migrations_match_models(empty_url):
    run_migrations(empty_url)
    command.check(alembic_config(empty_url))


def test_detected_languages_are_no_longer_choices(empty_url):
    cfg = alembic_config(empty_url)
    command.upgrade(cfg, "0001")
    eng = create_engine(empty_url)
    with eng.begin() as c:
        c.execute(
            text(
                "INSERT INTO users (subject, email, name, role, active, locale, created_at)"
                " VALUES ('s', 'e', 'n', 'member', 1, 'de', NOW())"
            )
        )
    command.upgrade(cfg, "head")
    with eng.connect() as c:
        assert c.execute(text("SELECT locale, browser_locale FROM users")).one() == (None, "de")
    eng.dispose()


def test_migrate_twice_is_noop(empty_url):
    run_migrations(empty_url)
    run_migrations(empty_url)


def test_parallel_migrations(empty_url):
    errors: list[Exception] = []

    def work() -> None:
        try:
            run_migrations(empty_url)
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=work) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    eng = create_engine(empty_url)
    assert set(Base.metadata.tables) <= set(inspect(eng).get_table_names())
    eng.dispose()


def test_tag_names_ignore_case_but_not_accents(db):
    db.add_all([Tag(name="schon"), Tag(name="schön")])
    db.commit()
    db.add(Tag(name="SCHON"))
    with pytest.raises(IntegrityError):
        db.commit()
