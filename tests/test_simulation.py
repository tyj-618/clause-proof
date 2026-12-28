"""Offline protocol boundary. No credential loader, cache or outbound connection."""

import json
import os
import socket

import httpx
import pytest
from sqlalchemy.orm import sessionmaker
from test_service import BODY, request

from clauseproof import config, llm
from clauseproof.models import ClauseKey, Query
from clauseproof.service.api import create_app
from clauseproof.service.review import SAMPLE
from clauseproof.service.simulation import OfflineClient, Profile, Simulation, fixture

LAW = Query("x::GOVERNING_LAW", "x", ClauseKey.GOVERNING_LAW, "🙂 " + SAMPLE)
SIM = Profile("simulated", 6)


def test_no_network_or_disk(monkeypatch, tmp_path, caplog):
    def forbidden(*args, **kwargs):
        pytest.fail("real network, credential or cache access")

    monkeypatch.chdir(tmp_path)
    cache = tmp_path / "old.json"
    cache.write_text('{"text":"synthetic cached answer"}')
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(llm.HttpxTransport, "__init__", forbidden)
    monkeypatch.setattr(config, "load_config", forbidden)
    monkeypatch.setattr(llm.LLMClient, "_cache_read", forbidden)
    monkeypatch.setattr(llm.LLMClient, "_cache_write", forbidden)

    class GuardedEnvironment(dict):
        def __getitem__(self, key):
            if key == "ANTHROPIC_AUTH_TOKEN":
                forbidden()
            return super().__getitem__(key)

        def get(self, key, default=None):
            if key == "ANTHROPIC_AUTH_TOKEN":
                forbidden()
            return super().get(key, default)

    env = GuardedEnvironment(ANTHROPIC_AUTH_TOKEN="SYNTHETIC_SENTINEL", CP_JUDGE_MODE="simulated")
    monkeypatch.setattr(os, "environ", env)
    monkeypatch.setattr(config, "_parse_env_file", forbidden)
    calls = []

    def handle(req):
        assert req.url.host == "simulated.invalid" and req.method == "POST"
        assert "SYNTHETIC_SENTINEL" not in str(dict(req.headers)) + req.content.decode()
        body = json.loads(req.content)
        assert body["model"] == "simulated-v1" and body["max_tokens"] == 1024
        system, user = body["messages"]
        assert system["role"] == "system" and "合同初筛助手" in system["content"]
        assert user["role"] == "user" and LAW.contract_text in user["content"]
        assert "Governing Law" in user["content"] and "判定边界" in user["content"]
        calls.append(body)
        return fixture(req)

    with pytest.raises(ValueError):
        OfflineClient(None)
    with pytest.raises(ValueError):
        OfflineClient(object())
    sim = Simulation(Profile.configured(), httpx.MockTransport(handle))
    for _ in range(2):
        out = sim.run(LAW)
        assert out.data["present"] == "present" and out.data["initial_route"] == "auto_pass"
        assert out.data["spans"][0]["start"] == 2
        assert (out.input_tokens, out.output_tokens) == (100, 20)
    assert len(calls) == 2 and calls[0] == calls[1]
    assert list(tmp_path.iterdir()) == [cache] and "cached answer" in cache.read_text()
    assert "SYNTHETIC_SENTINEL" not in caplog.text and SAMPLE not in caplog.text


def test_only_server_owned_profiles(monkeypatch):
    for mode in ("", "real", "openai"):
        monkeypatch.setenv("CP_JUDGE_MODE", mode)
        with pytest.raises(ValueError):
            create_app(sessionmaker())
    for limit in (True, 7, -1, 1.0):
        with pytest.raises(ValueError):
            Profile("simulated", limit)
    app = create_app(sessionmaker(), SIM)
    for key in ("endpoint", "api_key", "judge_mode", "max_retries", "call_limit", "execution"):
        r = request(app, body=BODY | {key: "SYNTHETIC_SENTINEL"})
        assert r.status_code == 422 and "SYNTHETIC_SENTINEL" not in r.text


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("429", "HTTP_429"),
        ("500", "HTTP_500"),
        ("503", "HTTP_503"),
        ("timeout", "TIMEOUT"),
        ("connect", "TRANSPORT_ERROR"),
        ("protocol", "INVALID_PROTOCOL"),
        ("business", "INVALID_BUSINESS"),
    ],
)
def test_no_retries(case, code):
    sent = []

    def handle(req):
        sent.append(req)
        return fixture(req, case)

    out = Simulation(SIM, httpx.MockTransport(handle)).run(LAW)
    assert len(sent) == 1 and out.error == code and out.data is None
    assert (out.input_tokens, out.output_tokens) == (
        (100, 20) if case == "business" else (None, None)
    )


@pytest.mark.parametrize(
    "usage",
    [
        None,
        {},
        {"prompt_tokens": 1},
        False,
        *[{"prompt_tokens": x, "completion_tokens": 0} for x in (True, -1, 0.2, "0", 2**31)],
    ],
)
def test_invalid_usage_is_unknown(usage):
    def handle(req):
        return httpx.Response(200, json=fixture(req).json() | {"usage": usage})

    out = Simulation(SIM, httpx.MockTransport(handle)).run(LAW)
    assert out.data["present"] == "present" and out.input_tokens is out.output_tokens is None


def test_untrusted_messages_are_not_logged(caplog):
    def handle(req):
        raise httpx.ConnectError("SYNTHETIC_SENTINEL")

    result = Simulation(SIM, httpx.MockTransport(handle)).run(LAW)
    assert result.error == "TRANSPORT_ERROR"
    assert "SYNTHETIC_SENTINEL" not in caplog.text + repr(result)


def test_wrong_model_and_non_json_are_not_protocol_success():
    for response in (
        httpx.Response(200, text="private non JSON"),
        httpx.Response(
            200,
            json={
                "model": "wrong",
                "choices": [
                    {"finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}
                ],
            },
        ),
    ):
        sim = Simulation(SIM, httpx.MockTransport(lambda req, r=response: r))
        result = sim.run(LAW)
        assert result.error == "INVALID_PROTOCOL" and result.data is None
