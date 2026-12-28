from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker


def make_engine(url: str) -> Engine:
    # READ COMMITTED: after waiting for a ticket's row lock, reads must see the other commit.
    return create_engine(url, pool_pre_ping=True, isolation_level="READ COMMITTED")


def make_session_factory(engine: Engine, mail_enabled: bool) -> sessionmaker[Session]:
    """Services read session.info["mail_enabled"] to decide whether to queue emails."""
    return sessionmaker(engine, expire_on_commit=False, info={"mail_enabled": mail_enabled})
