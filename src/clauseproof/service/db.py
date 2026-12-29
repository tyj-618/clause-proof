"""Local PostgreSQL only. Test sessions can select a fresh, isolated schema."""

import os
import re
from datetime import datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker


def engine(test: bool = False, schema: str | None = None) -> sa.Engine:
    password = os.environ.get("CP_PG_PASSWORD")
    if not password:
        raise RuntimeError("CP_PG_PASSWORD is required")
    args = {"connect_timeout": 3}
    if schema:
        if not test or not re.fullmatch("cp_test_[a-f0-9]{32}", schema):
            raise ValueError("unsafe test schema")
        args["options"] = f"-csearch_path={schema}"
    url = sa.URL.create(
        "postgresql+psycopg",
        username="clauseproof",
        password=password,
        host="127.0.0.1",
        port=55432 if test else 55431,
        database="clauseproof_test" if test else "clauseproof_dev",
    )
    return sa.create_engine(url, hide_parameters=True, pool_pre_ping=True, connect_args=args)


type Sessions = sessionmaker[Session]


class Base(DeclarativeBase):
    type_annotation_map = {datetime: sa.DateTime(timezone=True), dict: JSONB}


class Job(Base):
    __tablename__ = "review_jobs"
    __table_args__ = (
        sa.CheckConstraint("max_reviews BETWEEN 0 AND 6"),
        sa.CheckConstraint("status IN ('QUEUED','RUNNING','PLANNED','BUDGET_INFEASIBLE','FAILED')"),
        sa.Index("ix_review_claim", "status", "created_at", "id"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    idempotency_key: Mapped[str] = mapped_column(sa.String(128), unique=True)
    request_hash: Mapped[str] = mapped_column(sa.String(64))
    title: Mapped[str] = mapped_column(sa.String(200))
    execution: Mapped[dict] = mapped_column(server_default=sa.FetchedValue())
    stop_reason: Mapped[str | None]
    contract_text: Mapped[str]
    max_reviews: Mapped[int]
    review_version: Mapped[int] = mapped_column(server_default="0")
    adjusted_budget: Mapped[int | None]

    status: Mapped[str] = mapped_column(server_default="QUEUED")
    lease_owner: Mapped[str | None]
    lease_until: Mapped[datetime | None]
    claim_version: Mapped[int] = mapped_column(server_default="0")
    attempt_count: Mapped[int] = mapped_column(server_default="0")
    result_summary: Mapped[dict | None]
    error_code: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=sa.func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=sa.func.now())
    finished_at: Mapped[datetime | None]

    @property
    def effective_max_reviews(self) -> int:
        return self.max_reviews if self.adjusted_budget is None else self.adjusted_budget


class Item(Base):
    __tablename__ = "review_items"
    __table_args__ = (sa.CheckConstraint("status IN ('PENDING','SUCCEEDED','FAILED')"),)
    job_id: Mapped[UUID] = mapped_column(sa.ForeignKey("review_jobs.id"), primary_key=True)
    clause: Mapped[str] = mapped_column(primary_key=True)
    status: Mapped[str] = mapped_column(server_default="PENDING")
    judgment: Mapped[dict | None]
    review_route: Mapped[str | None]
    review_reason: Mapped[str | None]
    error_code: Mapped[str | None]
    completed_at: Mapped[datetime | None]
    call_id: Mapped[UUID | None] = mapped_column(unique=True)
    call_version: Mapped[int | None]
    reserved_at: Mapped[datetime | None]
    prompt_hash: Mapped[str | None]
    call_state: Mapped[str] = mapped_column(server_default="NONE")
    latency_ms: Mapped[float | None]
    dispatched_at: Mapped[datetime | None]
    reserve_micro: Mapped[int | None] = mapped_column(sa.BigInteger)
    estimated_micro: Mapped[int | None] = mapped_column(sa.BigInteger)
    cached_tokens: Mapped[int | None]
    input_tokens: Mapped[int | None]
    output_tokens: Mapped[int | None]


class Operation(Base):
    """One immutable receipt per successful write, including the business decision."""

    __tablename__ = "review_operations"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["job_id", "clause"], ["review_items.job_id", "review_items.clause"]
        ),
        sa.UniqueConstraint("job_id", "version"),
        sa.UniqueConstraint("job_id", "clause"),
    )
    job_id: Mapped[UUID] = mapped_column(sa.ForeignKey("review_jobs.id"), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(sa.String(128), primary_key=True)
    request_hash: Mapped[str] = mapped_column(sa.String(64))
    version: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(server_default=sa.func.clock_timestamp())
    action: Mapped[str]
    clause: Mapped[str | None]
    final_present: Mapped[str | None]
    evidence: Mapped[list[dict]] = mapped_column(JSONB)
    note: Mapped[str | None] = mapped_column(sa.String(2000))
    old_budget: Mapped[int | None]
    new_budget: Mapped[int | None]
