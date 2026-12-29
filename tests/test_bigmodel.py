"""Network-free contract, authorization and wire checks."""

import asyncio
import json
import os
import time

import httpx
import pytest
from sqlalchemy.orm import sessionmaker
from test_service import BODY, request

from clauseproof.judge import build_prompt
from clauseproof.models import ClauseKey, Query
from clauseproof.service import bigmodel as glm
from clauseproof.service.api import ROOT, create_app
from clauseproof.service.controlled import Controlled, identity
from clauseproof.service.review import SAMPLE
from clauseproof.service.simulation import Profile

LAW = ClauseKey.GOVERNING_LAW
QUERY = Query("sample::GOVERNING_LAW", "sample", LAW, glm.CONTRACT.read_text())
USAGE = dict(
    prompt_tokens=100,
    completion_tokens=20,
    total_tokens=120,
    prompt_tokens_details=dict(cached_tokens=40),
    completion_tokens_details=dict(reasoning_tokens=8),
)


def permit(run, **kw):
    return identity(run, int(time.time()) + 3600, "0" * 40, "offline_test", **kw)


def payload(present="present", quotes=None):
    content = json.dumps(
        dict(present=present, confidence=0.99, quotes=[SAMPLE] if quotes is None else quotes)
    )
    return dict(
        model="glm-5.3",
        choices=[
            dict(
                finish_reason="stop",
                message=dict(role="assistant", content=content, reasoning_content="private"),
            )
        ],
        usage=USAGE.copy(),
    )


def run(handler):
    seen = []

    async def count(req):
        seen.append(req)
        return handler(req)

    outcome = asyncio.run(
        glm.exchange(
            QUERY,
            glm.request(QUERY, "sentinel"),
            httpx.MockTransport(count),
            before_send=lambda: None,
        )
    )
    assert len(seen) == 1
    return outcome


def test_contract_and_wire(monkeypatch):
    original = os._Environ.__getitem__

    def guard(self, key):
        assert key not in {"CP_R07_BIGMODEL_KEY", "CLAUSEPROOF_API_KEY"}
        return original(self, key)

    monkeypatch.setattr(os._Environ, "__getitem__", guard)
    monkeypatch.delenv("CP_JUDGE_MODE", raising=False)
    assert Profile.configured().mode == "mock"
    report = glm.preflight()
    expected = json.loads(glm.CONTRACT.with_name("expected.json").read_bytes())
    assert expected["sha256"] == report["binding"]["contract_sha256"]
    assert set(expected["labels"]) == {c.name for c in ClauseKey}
    assert not report["authorized"] and report["no_cache_estimate_micro"] < 1_000_000
    for label, quote in expected["labels"].values():
        assert (quote in QUERY.contract_text) if label != "absent" else quote is None

    def inspect(req):
        assert str(req.url) == "https://open.bigmodel.cn/api/paas/v4/chat/completions"
        assert req.method == "POST" and req.headers["authorization"] == "Bearer sentinel"
        assert req.headers["content-type"] == "application/json"
        system, user = build_prompt(QUERY)
        assert json.loads(req.content) == dict(
            model="glm-5.3",
            thinking=dict(type="enabled"),
            reasoning_effort="low",
            stream=False,
            max_tokens=2048,
            messages=[dict(role="system", content=system), dict(role="user", content=user)],
        )
        return httpx.Response(200, json=payload())

    result = run(inspect)
    assert result.cost == 1120 and result.cached_tokens == 40
    assert result.data["spans"][0]["valid"] and result.data["present"] == "present"
    data = payload()
    del data["usage"]["prompt_tokens_details"]
    result = run(lambda req: httpx.Response(200, json=data))
    assert result.cost == 1360 and result.cached_tokens is None


def test_entry(monkeypatch):
    db = sessionmaker()
    app = create_app(db, Profile())
    for field in ("judge_mode", "model", "endpoint", "api_key", "call_limit"):
        assert request(app, body=BODY | {field: "live"}).status_code == 422
    assert request(app, url=ROOT + "?judge_mode=live", body=BODY).status_code == 422

    async def headers():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client:
            return await client.post(
                ROOT, json=BODY, headers={"Authorization": "sentinel", "Idempotency-Key": "test"}
            )

    assert asyncio.run(headers()).status_code == 422
    monkeypatch.setenv("CP_JUDGE_MODE", "live")
    with pytest.raises(ValueError):
        create_app(db)
    auth = permit("approval")
    mock = httpx.MockTransport(lambda req: pytest.fail("sent"))
    for invalid in [
        None,
        {},
        auth | {"expires": 1},
        auth | {"call_limit": 7},
        auth | {"budget_micro": True},
        *(
            auth | {key: "different"}
            for key in (
                "tree",
                "model",
                "protocol",
                "source",
                "version",
                "contract_sha256",
                "prompts",
                "prompt_version",
            )
        ),
    ]:
        with pytest.raises(PermissionError):
            Controlled(db, invalid, mock)
    monkeypatch.setattr("clauseproof.service.controlled.current_tree", lambda: "0" * 40)
    with pytest.raises(PermissionError, match=glm.BLOCK):
        Controlled(db, auth | {"source": "provider"})
    with pytest.raises(PermissionError):
        Controlled(db, auth, httpx.ASGITransport(app=app))


@pytest.mark.parametrize("code", [302, 401, 403, 429, 500, 502, 503])
def test_http(code):
    outcome = run(lambda req: httpx.Response(code, headers={"Location": "https://invalid.invalid"}))
    assert outcome.error == f"HTTP_{code}" and outcome.cost is None and outcome.data is None


@pytest.mark.parametrize(
    "error", [httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError]
)
def test_interrupt(error, caplog):
    def fail(req):
        raise error("sentinel " + QUERY.contract_text)

    result = run(fail)
    assert result.error == ("TIMEOUT" if error == httpx.ReadTimeout else "TRANSPORT_ERROR")
    assert "sentinel" not in repr(result) + caplog.text and SAMPLE not in caplog.text


def test_wall_clock(monkeypatch):
    monkeypatch.setattr(glm, "DEADLINE", 0.03)

    async def slow(req):
        await asyncio.sleep(2)
        pytest.fail("deadline")

    result = asyncio.run(
        glm.exchange(
            QUERY, glm.request(QUERY, ""), httpx.MockTransport(slow), before_send=lambda: None
        )
    )
    assert result.error == "TIMEOUT" and result.latency_ms < 1000


def test_protocol_and_business():
    assert run(lambda req: httpx.Response(200, content=b"{")).error == "INVALID_PROTOCOL"
    for field, value, error in [
        ("model", "other", "MODEL_MISMATCH"),
        ("choices", [], "INVALID_PROTOCOL"),
        ("choices", None, "INVALID_PROTOCOL"),
        ("finish_reason", "length", "INCOMPLETE"),
        ("finish_reason", "tool_calls", "INCOMPLETE"),
        ("content", "", "INVALID_PROTOCOL"),
        ("content", None, "INVALID_PROTOCOL"),
        ("content", "[]", "INVALID_BUSINESS"),
        ("content", '{"present":"absent"}', "INVALID_BUSINESS"),
        ("content", "prefix " + payload()["choices"][0]["message"]["content"], "INVALID_BUSINESS"),
    ]:
        data = payload()
        choice = data["choices"][0]
        choice["message"]["reasoning_content"] = choice["message"]["content"]
        target = data if field in data else choice if field in choice else choice["message"]
        target[field] = value
        outcome = run(lambda req, data=data: httpx.Response(200, json=data))
        assert outcome.error == error and not outcome.data
        assert (outcome.input_tokens, outcome.output_tokens, outcome.cached_tokens) == (100, 20, 40)
        if error == "MODEL_MISMATCH":
            assert outcome.cost is None
        else:
            assert outcome.cost == 1120


def test_untrusted_usage():
    for u in [
        None,
        {},
        dict(prompt_tokens=1),
        USAGE | {"total_tokens": 1},
        *(USAGE | {"completion_tokens": n, "total_tokens": 100 + n} for n in [True, -1, 20.0]),
        *(
            USAGE | {"prompt_tokens_details": {"cached_tokens": n}}
            for n in [101, -1, False, None, 1.0]
        ),
    ]:
        result = run(lambda req, u=u: httpx.Response(200, json=payload() | {"usage": u}))
        assert result.error == "UNKNOWN_USAGE" and result.cost is None and not result.data


def test_guard_failure_is_not_a_transport_result():
    def expired():
        raise PermissionError("expired")

    transport = httpx.MockTransport(lambda req: pytest.fail("dispatch after failed guard"))
    with pytest.raises(PermissionError, match="expired"):
        asyncio.run(glm.exchange(QUERY, glm.request(QUERY, ""), transport, before_send=expired))
