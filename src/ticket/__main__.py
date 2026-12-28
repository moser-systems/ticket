import argparse
import hashlib
import logging
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from ticket.config import get_settings

LOCK_TIMEOUT = 300  # seconds


def alembic_config(database_url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).parent / "db" / "migrations"))
    cfg.attributes["url"] = database_url
    return cfg


def run_migrations(database_url: str) -> None:
    """Upgrade to the newest schema. Replicas starting together take turns."""
    engine = create_engine(database_url)
    # MariaDB lock names are server-wide and at most 64 characters long
    name = "ticket:" + hashlib.sha256((engine.url.database or "").encode()).hexdigest()[:40]
    try:
        with engine.connect() as conn:
            if conn.scalar(text("SELECT GET_LOCK(:n, :t)"), {"n": name, "t": LOCK_TIMEOUT}) != 1:
                raise RuntimeError("another instance is still migrating the database")
            command.upgrade(alembic_config(database_url), "head")
    finally:
        engine.dispose()  # closing the connection frees the lock


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ticket")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="migrate the database, then run the web server")
    sub.add_parser("migrate", help="only migrate the database")
    args = parser.parse_args(argv)
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    run_migrations(settings.database_url)
    if args.command == "serve":
        import uvicorn

        from ticket.app import create_app

        # shortcut: trusts X-Forwarded-* from any peer, assumes a trusted reverse proxy in front;
        # restrict forwarded_allow_ips if the port is ever reachable directly.
        uvicorn.run(
            create_app(settings),
            host="0.0.0.0",
            port=8000,
            proxy_headers=True,
            forwarded_allow_ips="*",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
