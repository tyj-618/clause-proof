"""Offline HTTP validation and deterministic mock, no DB or model credentials."""

import asyncio

import httpx
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from clauseproof.models import ClauseKey, Query
from clauseproof.service.api import ROOT, Submission, create_app
from clauseproof.service.review import SAMPLE, FakeJudge, evaluate

BODY = {"title": "License", "contract_text": "  " + SAMPLE + "\n", "max_reviews": 2}


def request(app, method="POST", url=ROOT, key="key", body=None):
    async def send():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.request(
                method, url, headers={"Idempotency-Key": key} if key is not None else {}, json=body
            )

    return asyncio.run(send())


def test_api_validation():
    app = create_app(sessionmaker())
    for change in [
        {"title": " "},
        {"title": "x" * 201},
        {"contract_text": "\u3000"},
        {"contract_text": "x" * 100001},
        {"contract_text": "\0"},
        {"max_reviews": True},
        {"max_reviews": 1.0},
        {"max_reviews": "2"},
        {"max_reviews": -1},
        {"max_reviews": 7},
        {"lease_owner": "private"},
    ]:
        result = request(app, body=BODY | change)
        assert (
            result.status_code == 422 and SAMPLE not in result.text and "private" not in result.text
        )
    for key in (None, "", " ", "x" * 129):
        assert request(app, key=key, body=BODY).status_code == 422
    assert request(app, "GET", "/docs").status_code == 200
    assert ROOT in request(app, "GET", "/openapi.json").json()["paths"]


def test_health_down():
    def down():
        raise OperationalError("private", {}, Exception("private"))

    result = request(create_app(down), "GET", "/health")
    assert result.status_code == 503 and "private" not in result.text


def test_digest_identity():
    body = Submission(**BODY)
    assert body.digest() == Submission(**dict(reversed(BODY.items()))).digest()
    for change in [{"title": "other"}, {"max_reviews": 1}, {"contract_text": SAMPLE}]:
        assert body.digest() != Submission(**(BODY | change)).digest()


def test_mock_original_offsets():
    data = evaluate(
        FakeJudge(), Query("j::GOVERNING_LAW", "j", ClauseKey.GOVERNING_LAW, BODY["contract_text"])
    )
    assert data["present"] == "present" and data["initial_route"] == "auto_pass"
    assert data["spans"][0]["start"] == 2 and data["spans"][0]["end"] == 2 + len(SAMPLE)
    assert "raw_output" not in data
