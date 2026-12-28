from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker


def make_engine(url: str) -> Engine:
    # READ COMMITTED: after waiting for a ticket's row lock, reads must see the other commit.
    return create_engine(url, pool_pre_ping=True, isolation_level="READ COMMITTED")


def make_session_factory(
    engine: Engine, mail_enabled: bool, webhook_enabled: bool = False
) -> sessionmaker[Session]:
    """Services read session.info to decide whether to queue emails and webhook events."""
    info = {"mail_enabled": mail_enabled, "webhook_enabled": webhook_enabled}
    return sessionmaker(engine, expire_on_commit=False, info=info)
