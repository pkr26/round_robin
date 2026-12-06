from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from round_robin.configuration import settings
from .record_integrity import integrity_session_info

engine = create_engine(settings.database_url, pool_pre_ping=True, hide_parameters=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, info=integrity_session_info(settings.command_hash_key))


def configure_database(url: str, *, command_hash_key: str | None = None):
    global engine
    engine = create_engine(url, pool_pre_ping=True, hide_parameters=True, connect_args={"check_same_thread": False, "timeout": 30} if url.startswith("sqlite") else {})
    if engine.dialect.name == "sqlite":
        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _record):
            connection.execute("PRAGMA foreign_keys=ON")
    info = integrity_session_info(settings.command_hash_key if command_hash_key is None else command_hash_key)
    SessionLocal.configure(bind=engine, info=info)
    return engine, sessionmaker(bind=engine, expire_on_commit=False, info=info)


def get_session():
    with SessionLocal() as session:
        yield session
