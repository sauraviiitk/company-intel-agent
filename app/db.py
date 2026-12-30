"""Database schema and session handling.

Uniqueness is enforced by the database, not by careful code: one company per key, one signal
per (company, source), one verdict per (company, evidence hash). A rerun can only update.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    delete,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.types import TypeDecorator

from app.config import get_settings


def now() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator):
    """SQLite drops time zones; put UTC back on the way out."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_result_value(self, value, dialect):
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value


class Base(DeclarativeBase):
    type_annotation_map = {datetime: UTCDateTime, dict: JSON, list: JSON}


class Company(Base):
    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(255), unique=True)
    name: Mapped[str] = mapped_column(String(255))
    domain: Mapped[str] = mapped_column(String(255), default="")
    domain_inferred: Mapped[bool] = mapped_column(default=False)
    active: Mapped[bool] = mapped_column(default=True)  # still listed in the Sheet
    # queued -> processing -> done | waiting_llm | failed
    status: Mapped[str] = mapped_column(String(20), default="queued")
    attempts: Mapped[int] = mapped_column(default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    next_check_at: Mapped[datetime] = mapped_column(default=now)
    last_checked_at: Mapped[datetime | None]
    verdict_id: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(default=now)


class Signal(Base):
    __tablename__ = "signals"
    __table_args__ = (UniqueConstraint("company_id", "source"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    source: Mapped[str] = mapped_column(String(30))
    # ok | empty | blocked | failed | stale (refresh failed, older facts kept)
    status: Mapped[str] = mapped_column(String(20))
    facts: Mapped[list] = mapped_column(default=list)  # [{id, text, url}]
    note: Mapped[str] = mapped_column(Text, default="")
    fetched_at: Mapped[datetime] = mapped_column(default=now)


class Verdict(Base):
    __tablename__ = "verdicts"
    __table_args__ = (UniqueConstraint("company_id", "input_hash"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    input_hash: Mapped[str] = mapped_column(String(64))
    fit: Mapped[str] = mapped_column(String(30))
    confidence: Mapped[int]
    detail: Mapped[dict]
    model: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(default=now)


class Run(Base):
    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    trigger: Mapped[str] = mapped_column(String(30))
    # running | succeeded | partial | failed | interrupted
    status: Mapped[str] = mapped_column(String(20), default="running")
    counts: Mapped[dict] = mapped_column(default=dict)
    error: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[datetime] = mapped_column(default=now)
    finished_at: Mapped[datetime | None]


class Lock(Base):
    __tablename__ = "locks"

    name: Mapped[str] = mapped_column(String(50), primary_key=True)
    owner: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime]


_factory: sessionmaker[Session] | None = None


def init_db(url: str | None = None) -> None:
    global _factory
    url = url or get_settings().sqlalchemy_url
    args = {"check_same_thread": False, "timeout": 30} if url.startswith("sqlite") else {}
    # pre_ping: serverless Postgres closes idle connections when it scales to zero.
    engine = create_engine(url, pool_pre_ping=True, connect_args=args)
    Base.metadata.create_all(engine)
    _factory = sessionmaker(engine, expire_on_commit=False)


@contextmanager
def session() -> Iterator[Session]:
    if _factory is None:
        init_db()
    with _factory() as s, s.begin():
        yield s


# --- Run lock: a lease row, so a killed container frees it by simply not renewing. ---

LEASE = timedelta(seconds=120)


def acquire_lock(name: str, owner: str) -> bool:
    try:
        with session() as s:
            taken = s.execute(
                update(Lock)
                .where(Lock.name == name, Lock.expires_at < now())
                .values(owner=owner, expires_at=now() + LEASE)
            )
            if taken.rowcount:
                return True
            s.add(Lock(name=name, owner=owner, expires_at=now() + LEASE))
        return True
    except IntegrityError:
        return False


def renew_lock(name: str, owner: str) -> bool:
    with session() as s:
        result = s.execute(
            update(Lock)
            .where(Lock.name == name, Lock.owner == owner)
            .values(expires_at=now() + LEASE)
        )
        return bool(result.rowcount)


def release_lock(name: str, owner: str) -> None:
    with session() as s:
        s.execute(delete(Lock).where(Lock.name == name, Lock.owner == owner))
