"""Offline request contracts, including failures before any database access."""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.orm import sessionmaker
from test_service import request

from clauseproof.service.api import ROOT, create_app
from clauseproof.service.resolution import Correct

BASE = f"{ROOT}/{uuid4()}"
URL = BASE + "/items/GOVERNING_LAW/resolution"
VALID = dict(
    expected_version=0,
    action="CORRECT",
    present="PRESENT",
    note="Checked",
    evidence=[dict(start=0, end=1, quote="A")],
)


def test_strict_http_inputs():
    app = create_app(sessionmaker())
    for change in (
        {"present": "UNCERTAIN"},
        {"present": "ABSENT"},
        {"evidence": []},
        {"expected_version": True},
        {"expected_version": -1},
        {"note": "\u3000"},
        {"note": "a\0b"},
        {"note": "z" * 2001},
        {"action": "CONFIRM"},
        {"unexpected": 0},
        {"evidence": VALID["evidence"] * 2},
        {"evidence": VALID["evidence"] * 11},
    ):
        assert request(app, url=URL, body=VALID | change).status_code == 422
    for edit in (
        {"start": True},
        {"end": 1.0},
        {"start": -1},
        {"end": "1"},
        {"quote": ""},
        {"quote": "  "},
        {"quote": "\u3000"},
        {"quote": "x" * 4001},
        {"quote": "A\x00"},
        {"valid": True},
    ):
        res = request(app, url=URL, body=VALID | {"evidence": [VALID["evidence"][0] | edit]})
        assert res.status_code == 422
    for value in (-1, True, 2.0, 7, "3"):
        assert (
            request(
                app,
                url=BASE + "/budget-adjustments",
                body=dict(expected_version=0, max_reviews=value),
            ).status_code
            == 422
        )
    for key in (" ", None, "x" * 129):
        assert request(app, url=URL, key=key, body=VALID).status_code == 422


def test_invalid_unicode():
    async def send():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(sessionmaker())), base_url="http://test"
        ) as client:
            for field in ("note", "quote"):
                body = VALID | (
                    {"note": "\ud800"}
                    if field == "note"
                    else {"evidence": [dict(start=0, end=1, quote="\udfff")]}
                )
                r = await client.post(
                    URL,
                    content=json.dumps(body),
                    headers={"Idempotency-Key": "key", "Content-Type": "application/json"},
                )
                assert r.status_code == 422 and "Checked" not in r.text

    asyncio.run(send())


def test_exact_offsets():
    text = "x🙂\n中文\u2028xyz"
    q = text[1:7]
    body = Correct(**(VALID | {"evidence": [dict(start=1, end=7, quote=q)]}))
    assert body.evidence[0].quote == "🙂\n中文\u2028x"
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        body.verify("x🙂 中文\u2028xyz")
    assert exc.value.status_code == 422
