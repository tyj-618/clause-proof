"""Server-owned execution profiles and an exclusively in-memory OpenAI adapter."""

import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from clauseproof.config import LLMConfig
from clauseproof.judge import LLMJudge, build_prompt, prompt_digest
from clauseproof.llm import OpenAIBackend
from clauseproof.models import ClauseKey, Query
from clauseproof.service.review import SAMPLE, checked_result

CONFIG = LLMConfig("", "offline-placeholder", "simulated-v1", 1024, "low", 0.0, 0, Path("."))
MOCK = dict(
    judge_mode="mock",
    model="fake",
    protocol="none",
    version="mock-v1",
    prompt_version="none",
    call_limit=0,
)


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Profile:
    mode: str = "mock"
    limit: int = 0
    scenario: str = "normal"

    def __post_init__(self):
        if (
            self.mode not in ("mock", "simulated")
            or type(self.limit) is not int
            or not 0 <= self.limit <= len(ClauseKey)
            or self.scenario not in ("normal", "failure")
            or self.mode == "mock"
            and (self.limit or self.scenario != "normal")
        ):
            raise ValueError("Unsupported local execution configuration")

    @classmethod
    def configured(cls):
        mode = os.getenv("CP_JUDGE_MODE", "mock")
        if mode != "simulated":
            return cls(mode)
        limit = os.getenv("CP_SIM_CALL_LIMIT", str(len(ClauseKey)))
        if limit not in {str(i) for i in range(len(ClauseKey) + 1)}:
            raise ValueError("Invalid simulated call limit")
        return cls(mode, int(limit), os.getenv("CP_SIM_SCENARIO", "normal"))

    @property
    def identity(self) -> dict:
        if self.mode == "mock":
            return MOCK.copy()
        templates = [build_prompt(Query(f"t::{c.name}", "t", c, "<text>")) for c in ClauseKey]
        _, parameters, _ = OpenAIBackend().request(CONFIG, "", "", CONFIG.max_tokens)
        return dict(
            judge_mode=self.mode,
            model=CONFIG.model,
            protocol=CONFIG.protocol,
            version=digest(["r06-v1", parameters, self.scenario, self.limit, "no-retry"]),
            prompt_version=digest(templates),
            call_limit=self.limit,
            scenario=self.scenario,
        )


def fixture(request: httpx.Request, scenario: str = "normal") -> httpx.Response:
    """Synthetic fixtures operate on the actual serialized user message."""
    prompt = json.loads(request.content)["messages"][1]["content"]
    law = prompt.startswith("请核查以下合同中的「Governing Law」")
    cap = prompt.startswith("请核查以下合同中的「Cap On Liability」")
    if scenario == "failure" and cap:
        scenario = "503"
    if scenario in {"429", "500", "503"}:
        return httpx.Response(int(scenario))
    if scenario == "timeout":
        raise httpx.ReadTimeout("simulated")
    if scenario == "connect":
        raise httpx.ConnectError("simulated")
    if scenario == "protocol":
        return httpx.Response(200, json={"choices": []})
    present, quotes = "absent", []
    if law and SAMPLE in prompt:
        present, quotes = "present", [SAMPLE]
    if scenario in {"invalid", "mixed"}:
        present = "present"
        quotes = ([SAMPLE] if scenario == "mixed" else []) + ["No corresponding excerpt."]
    elif cap or scenario == "uncertain":
        present, quotes = "uncertain", []
    confidence = 0.7 if prompt.startswith("请核查以下合同中的「Anti-Assignment」") else 0.96
    content = json.dumps(dict(present=present, quotes=quotes, confidence=confidence))
    if scenario == "business":
        content = "invalid JSON"
    payload = dict(
        model=CONFIG.model,
        choices=[dict(message=dict(role="assistant", content=content), finish_reason="stop")],
    )
    if scenario != "missing":
        payload["usage"] = dict(prompt_tokens=100, completion_tokens=20)
    return httpx.Response(200, json=payload)


class ProtocolFailure(Exception):
    pass


@dataclass(frozen=True)
class Reply:
    text: str
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: float
    model: str = CONFIG.model
    cached: bool = False


class OfflineClient:
    """No default HTTP client, retry loop, disk cache, credentials or price lookup."""

    def __init__(self, transport: httpx.MockTransport):
        if not isinstance(transport, httpx.MockTransport):
            raise ValueError("MockTransport required")
        self.transport = transport

    def complete(self, prompt: str, *, system: str, max_tokens=None) -> Reply:
        started = time.monotonic()
        backend = OpenAIBackend()
        _, body, headers = backend.request(CONFIG, prompt, system, CONFIG.max_tokens)
        request = httpx.Request(
            "POST", "https://simulated.invalid/v1/chat/completions", json=body, headers=headers
        )
        try:
            response = self.transport.handle_request(request)
        except httpx.TimeoutException:
            raise ProtocolFailure("TIMEOUT") from None
        except httpx.HTTPError:
            raise ProtocolFailure("TRANSPORT_ERROR") from None
        if not response.is_success:
            raise ProtocolFailure(f"HTTP_{response.status_code}")
        try:
            data = response.json()
            choices = data["choices"]
            if (
                data["model"] != CONFIG.model
                or not isinstance(choices, list)
                or not choices
                or choices[0]["finish_reason"] != "stop"
            ):
                raise ValueError
            message = choices[0]["message"]
            if message["role"] != "assistant" or not isinstance(message["content"], str):
                raise ValueError
            usage = data.get("usage")
            if not isinstance(usage, dict) or not all(
                type(usage.get(k)) is int and 0 <= usage[k] <= 2**31 - 1
                for k in ("prompt_tokens", "completion_tokens")
            ):
                usage = None
            # The historical parser coerces missing counters to zero. Never audit those zeros.
            parsed = backend.parse(
                dict(
                    choices=choices,
                    usage={k: usage[k] for k in ("prompt_tokens", "completion_tokens")}
                    if usage
                    else {},
                )
            )
        except (ValueError, KeyError, TypeError, IndexError, RecursionError):
            raise ProtocolFailure("INVALID_PROTOCOL") from None
        return Reply(
            parsed.text,
            parsed.input_tokens if usage else None,
            parsed.output_tokens if usage else None,
            (time.monotonic() - started) * 1000,
        )


@dataclass(frozen=True)
class Result:
    query_id: str
    prompt_hash: str
    data: dict | None
    error: str | None
    latency_ms: float
    input_tokens: int | None = None
    output_tokens: int | None = None


class Simulation:
    def __init__(self, profile: Profile, transport: httpx.MockTransport):
        if profile.mode != "simulated":
            raise ValueError("Simulated profile required")
        self.profile = profile
        self.judge = LLMJudge(OfflineClient(transport))

    @classmethod
    def local(cls, profile: Profile):
        return cls(profile, httpx.MockTransport(lambda req: fixture(req, profile.scenario)))

    def run(self, query: Query) -> Result:
        start = time.monotonic()
        try:
            decision, meta = self.judge.judge(query)
        except ProtocolFailure as exc:
            return Result(
                query.query_id,
                prompt_digest(query),
                None,
                str(exc),
                (time.monotonic() - start) * 1000,
            )
        valid = decision.parse_ok and all(
            "\0" not in q and not any(0xD800 <= ord(c) <= 0xDFFF for c in q)
            for q in decision.quotes
        )
        return Result(
            query.query_id,
            meta.prompt_hash,
            checked_result(decision, query) if valid else None,
            None if valid else "INVALID_BUSINESS",
            meta.latency_ms,
            meta.input_tokens,
            meta.output_tokens,
        )
