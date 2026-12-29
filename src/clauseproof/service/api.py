"""Local-only synchronous HTTP interface. Run uvicorn with --factory."""

import hashlib
import json
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import defer, sessionmaker

from clauseproof.models import ClauseKey
from clauseproof.service import resolution
from clauseproof.service.db import Item, Job, Sessions, engine
from clauseproof.service.review import audit, call_details
from clauseproof.service.simulation import Profile

ROOT = "/api/v1/review-jobs"


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)
    contract_text: str = Field(min_length=1, max_length=100_000)
    max_reviews: StrictInt = Field(ge=0, le=6)

    @field_validator("title", "contract_text")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("invalid text")
        value.encode("utf8")
        return value

    def digest(self) -> str:
        raw = json.dumps(self.model_dump(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()


class Receipt(BaseModel):
    job_id: UUID
    status: str
    total_items: int
    created_at: datetime
    judge_mode: Literal["mock", "simulated", "live"]
    execution: dict


class Progress(Receipt):
    usage: dict
    title: str
    completed_items: int
    success_items: int
    failed_items: int
    max_reviews: int
    effective_max_reviews: int
    review_version: int
    updated_at: datetime
    finished_at: datetime | None
    error_code: str | None


class Evidence(BaseModel):
    quote: str
    start: int | None
    end: int | None
    valid: bool
    matched: str
    occurrences: int


class Outcome(BaseModel):
    call: dict
    clause: str
    status: str
    present: str | None = None
    confidence: float | None = None
    spans: list[Evidence] = Field(default_factory=list)
    initial_route: str | None = None
    initial_reason: str | None = None
    review_route: str | None
    review_reason: str | None
    error_code: str | None


class Summary(BaseModel):
    mandatory: int
    extra: int
    human: int | None
    auto: int | None
    shortfall: int


class Results(Progress):
    summary: Summary | None
    items: list[Outcome]


def submit(
    db: Sessions, body: Submission, key: str, response: Response, profile: Profile
) -> Receipt:
    if type(profile) is not Profile or key.startswith("r07:"):
        raise HTTPException(422, "Invalid local submission")
    digest = body.digest()
    with db.begin() as session:
        stmt = insert(Job).values(
            **body.model_dump(),
            request_hash=digest,
            idempotency_key=key,
            execution=profile.identity,
        )
        job = session.scalar(
            stmt.on_conflict_do_nothing(index_elements=[Job.idempotency_key]).returning(Job)
        )
        replay = job is None
        if replay:
            job = session.scalar(select(Job).where(Job.idempotency_key == key))
            if job.request_hash != digest:
                raise HTTPException(409, "Key already used for another request")
        else:
            session.add_all(Item(job_id=job.id, clause=c.name) for c in ClauseKey)
        response.headers["Location"] = f"{ROOT}/{job.id}"
        response.headers["Idempotency-Replayed"] = str(replay).lower()
        return Receipt(
            judge_mode=job.execution["judge_mode"],
            execution=job.execution,
            job_id=job.id,
            status=job.status,
            total_items=len(ClauseKey),
            created_at=job.created_at,
        )


def poll(db: Sessions, job_id: UUID) -> Progress:
    count = func.count(Item.clause)
    ok = count.filter(Item.status == "SUCCEEDED")
    failed = count.filter(Item.status == "FAILED")
    stmt = (
        select(
            Job.id.label("job_id"),
            Job.execution,
            func.count(Item.call_id).label("reserved"),
            count.filter(Item.call_state == "RESPONSE").label("responses"),
            func.coalesce(func.sum(Item.input_tokens), 0).label("known_input"),
            func.coalesce(func.sum(Item.output_tokens), 0).label("known_output"),
            func.count(Item.call_id).filter(Item.input_tokens.is_(None)).label("unknown"),
            Job.status,
            Job.title,
            Job.max_reviews,
            func.coalesce(Job.adjusted_budget, Job.max_reviews).label("effective_max_reviews"),
            Job.review_version,
            Job.created_at,
            Job.updated_at,
            Job.finished_at,
            Job.error_code,
            count.label("total_items"),
            ok.label("success_items"),
            failed.label("failed_items"),
            (ok + failed).label("completed_items"),
        )
        .outerjoin(Item)
        .where(Job.id == job_id)
        .group_by(Job.id)
    )
    with db() as session:
        row = session.execute(stmt).mappings().one_or_none()
        if row is None:
            raise HTTPException(404, "Job not found")
        usage = {
            k: row[k] for k in ("reserved", "responses", "known_input", "known_output", "unknown")
        }
        return Progress(**row, judge_mode=row["execution"]["judge_mode"], usage=usage)


def read(db: Sessions, job_id: UUID) -> Results:
    # One statement snapshot even if a worker commits during this request.
    with db() as session:
        rows = session.execute(
            select(Job, Item)
            .options(defer(Job.contract_text))
            .join(Item)
            .where(Job.id == job_id)
            .order_by(Item.clause)
        ).all()
        if not rows:
            raise HTTPException(404, "Job not found")
        job = rows[0][0]
        ok = sum(i.status == "SUCCEEDED" for _, i in rows)
        failed = sum(i.status == "FAILED" for _, i in rows)
        progress = Progress(
            judge_mode=job.execution["judge_mode"],
            execution=job.execution,
            usage=audit([i for _, i in rows]),
            job_id=job.id,
            status=job.status,
            title=job.title,
            total_items=len(rows),
            completed_items=ok + failed,
            success_items=ok,
            failed_items=failed,
            max_reviews=job.max_reviews,
            effective_max_reviews=job.effective_max_reviews,
            review_version=job.review_version,
            created_at=job.created_at,
            updated_at=job.updated_at,
            finished_at=job.finished_at,
            error_code=job.error_code,
        )
        if job.status in ("QUEUED", "RUNNING"):
            raise HTTPException(409, "Results not ready")
        return Results(
            **progress.model_dump(),
            summary=job.result_summary,
            items=[
                Outcome(
                    clause=i.clause,
                    call=call_details(i),
                    status=i.status,
                    review_route=i.review_route,
                    review_reason=i.review_reason,
                    error_code=i.error_code,
                    **(i.judgment or {}),
                )
                for _, i in rows
            ],
        )


def create_app(db: Sessions | None = None, profile: Profile | None = None) -> FastAPI:
    profile = profile or Profile.configured()
    if type(profile) is not Profile:
        raise ValueError("Offline service only")
    db = db or sessionmaker(engine())
    app = FastAPI(title="ClauseProof · local offline")

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        return JSONResponse(status_code=422, content={"detail": "Invalid request"})

    @app.exception_handler(SQLAlchemyError)
    async def unavailable(request, exc):
        return JSONResponse(status_code=503, content={"detail": "Database unavailable"})

    @app.get("/health")
    def health() -> dict:
        with db() as session:
            session.execute(select(Job.execution, Item.call_state).join(Item).limit(1))
        return {
            "status": "ok",
            "database": "ok",
            "judge_mode": profile.mode,
            "execution": profile.identity,
        }

    @app.post(ROOT, status_code=202)
    def create(
        request: Request,
        body: Submission,
        response: Response,
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128)],
    ) -> Receipt:
        if request.query_params or any(
            k in request.headers
            for k in ("authorization", "x-api-key", "api-key", "x-provider-key")
        ):
            raise HTTPException(422, "Invalid local submission")
        if not idempotency_key.strip() or "\x00" in idempotency_key:
            raise HTTPException(422, "Invalid key")
        return submit(db, body, idempotency_key, response, profile)

    @app.get(ROOT + "/{job_id}")
    def progress(job_id: UUID) -> Progress:
        return poll(db, job_id)

    @app.get(ROOT + "/{job_id}/results", response_model=Results)
    def results(job_id: UUID) -> Progress:
        return read(db, job_id)

    @app.get(ROOT + "/{job_id}/review")
    def workspace(job_id: UUID) -> dict:
        return resolution.view(db, job_id, final=False)

    @app.get(ROOT + "/{job_id}/final-report")
    def final_report(job_id: UUID) -> dict:
        return resolution.view(db, job_id, final=True)

    @app.post(ROOT + "/{job_id}/budget-adjustments")
    def adjust(
        job_id: UUID,
        body: resolution.Adjustment,
        response: Response,
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128)],
    ) -> dict:
        result, replay = resolution.write(db, job_id, idempotency_key, body)
        response.headers["Idempotency-Replayed"] = str(replay).lower()
        return result

    @app.post(ROOT + "/{job_id}/items/{clause}/resolution")
    def resolve(
        job_id: UUID,
        clause: str,
        body: resolution.Decision,
        response: Response,
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128)],
    ) -> dict:
        result, replay = resolution.write(db, job_id, idempotency_key, body, clause)
        response.headers["Idempotency-Replayed"] = str(replay).lower()
        return result

    return app
