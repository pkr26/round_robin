from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker

from round_robin.configuration import settings

engine = create_engine(settings.database_url, pool_pre_ping=True, hide_parameters=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def bound_lock_waits(session, seconds: int) -> None:
    """Bound every lock wait in the session's current transaction to ``seconds`` (PostgreSQL ``SET LOCAL lock_timeout``).

    A wait that runs out raises a database error (SQLSTATE 55P03), which the caller handles like any other: the worker's
    claim yields without sending and its receipt retries (docs-eng-failure-ops-7). The setting ends with the transaction.
    SQLite keeps its own busy timeout.
    """
    if type(seconds) is not int or not 1 <= seconds <= 3600:
        raise ValueError("lock wait bound must be a whole number of seconds from 1 to 3600")
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text(f"SET LOCAL lock_timeout = '{seconds}s'"))


def configure_database(url: str):
    global engine
    engine = create_engine(url, pool_pre_ping=True, hide_parameters=True, connect_args={"check_same_thread": False, "timeout": 30} if url.startswith("sqlite") else {})
    if engine.dialect.name == "sqlite":
        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _record):
            connection.execute("PRAGMA foreign_keys=ON")
    SessionLocal.configure(bind=engine)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


def get_session():
    with SessionLocal() as session:
        yield session
