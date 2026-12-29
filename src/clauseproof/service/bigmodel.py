"""Single-shot GLM adapter. No legacy retries, dotenv, cache or billing client."""

import asyncio
import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import httpx

from clauseproof.config import LLMConfig
from clauseproof.judge import build_prompt, parse_response, prompt_digest
from clauseproof.llm import OpenAIBackend
from clauseproof.models import ClauseKey, Query
from clauseproof.service.review import checked_result
from clauseproof.service.simulation import Result, digest

ROOT = Path(__file__).resolve().parents[3]
CONTRACT = ROOT / "fixtures/r07/lantern.txt"
ENDPOINT = "https://open.bigmodel.cn/api/paas/v4/chat/completions"
CONFIG = LLMConfig("", "", "glm-5.3", 2048, "low", 0, 90, Path("."))
DEADLINE = 90
BUDGET = 1_000_000
BLOCK = "NO_VERIFIED_BILLING_BOUND"


def billing_gate():
    # No runtime switch. Revisit only after independent approval of a hard bound.
    raise PermissionError(BLOCK)


def estimate(inputs: int, outputs: int, cached: int | None = None) -> int:
    """Micro-CNY. Missing cache detail is priced as a full miss."""
    return 8 * inputs + 28 * outputs - 6 * (cached or 0)


def request(query: Query, key: str) -> httpx.Request:
    system, prompt = build_prompt(query)
    url, body, headers = OpenAIBackend().request(
        replace(CONFIG, api_key=key), prompt, system, CONFIG.max_tokens
    )
    if url != ENDPOINT:
        raise ValueError("endpoint drift")
    del body["temperature"]
    body["stream"] = False
    return httpx.Request("POST", url, json=body, headers=headers)


def preflight() -> dict:
    raw = CONTRACT.read_bytes()
    text = raw.decode()
    requests = {}
    for clause in ClauseKey:
        query = Query("preview::" + clause.name, "preview", clause, text)
        payload = request(query, "").content
        parameters = json.loads(payload)
        del parameters["messages"]
        inputs = len(payload) + 512
        requests[clause.name] = dict(
            prompt_hash=prompt_digest(query),
            parameters_hash=digest(parameters),
            body_hash=hashlib.sha256(payload).hexdigest(),
            estimated_input=inputs,
            reserve_micro=estimate(inputs, CONFIG.max_tokens),
        )
    binding = dict(
        contract_sha256=hashlib.sha256(raw).hexdigest(),
        provider="BigModel",
        model=CONFIG.model,
        endpoint=ENDPOINT,
        protocol="openai",
        parameters=parameters,
        call_limit=6,
        parallel=1,
        retries=0,
        deadline_s=DEADLINE,
        requests=requests,
        prices_micro=dict(input=8, output=28, cached=2),
        policy="r07-1",
        max_reviews=0,
    )
    return dict(
        binding=binding,
        config_digest=digest(binding),
        characters=len(text),
        utf8_bytes=len(raw),
        input_method="serialized request UTF-8 bytes + 512 per request (estimate only)",
        no_cache_estimate_micro=sum(r["reserve_micro"] for r in requests.values()),
        proposed_budget_micro=BUDGET,
        authorized=False,
        blockers=[BLOCK, "NO_EXTERNAL_APPROVAL"],
        limitation="Unverified tokenizer, framing and reasoning billing bounds. No dispatch.",
    )


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result


def usage(value) -> tuple:
    if not isinstance(value, dict):
        raise ValueError
    i, o = value.get("prompt_tokens"), value.get("completion_tokens")
    if not all(type(n) is int and 0 <= n <= 2**31 - 1 for n in (i, o)):
        raise ValueError
    if "total_tokens" in value and (
        type(value["total_tokens"]) is not int or value["total_tokens"] != i + o
    ):
        raise ValueError
    cached = None
    for field, key, limit in (
        ("prompt_tokens_details", "cached_tokens", i),
        ("completion_tokens_details", "reasoning_tokens", o),
    ):
        details = value.get(field, {})
        if not isinstance(details, dict):
            raise ValueError
        if key in details:
            n = details[key]
            if type(n) is not int or not 0 <= n <= limit:
                raise ValueError
            if key == "cached_tokens":
                cached = n
    return i, o, cached


@dataclass(frozen=True)
class Outcome(Result):
    cached_tokens: int | None = None
    model_verified: bool = False

    @property
    def cost(self):
        if not self.model_verified or self.input_tokens is None:
            return None
        return estimate(self.input_tokens, self.output_tokens, self.cached_tokens)


def decode(response: httpx.Response, query: Query, result: Outcome) -> Outcome:
    http_error = None if response.status_code == 200 else f"HTTP_{response.status_code}"
    try:
        data = response.json(object_pairs_hook=unique)
        if not isinstance(data, dict):
            raise ValueError
    except (ValueError, RecursionError):
        return replace(result, error=http_error or "INVALID_PROTOCOL")
    result = replace(result, model_verified=data.get("model") == CONFIG.model)
    try:
        i, o, c = usage(data.get("usage"))
        result = replace(result, input_tokens=i, output_tokens=o, cached_tokens=c)
    except ValueError:
        pass
    if http_error:
        return replace(result, error=http_error)
    if not result.model_verified:
        return replace(result, error="MODEL_MISMATCH")
    try:
        choices = data["choices"]
        if not isinstance(choices, list) or len(choices) != 1 or "error" in data:
            raise ValueError
        choice = choices[0]
        if choice["finish_reason"] != "stop":
            return replace(result, error="INCOMPLETE")
        msg = choice["message"]
        if (
            msg["role"] != "assistant"
            or msg.get("tool_calls")
            or msg.get("function_call")
            or not isinstance(msg["content"], str)
            or not msg["content"].strip()
        ):
            raise ValueError
        text = OpenAIBackend().parse({"choices": choices}).text
    except (TypeError, KeyError, ValueError):
        return replace(result, error="INVALID_PROTOCOL")
    if result.cost is None:
        return replace(result, error="UNKNOWN_USAGE")
    if result.output_tokens > CONFIG.max_tokens:
        return replace(result, error="OUTPUT_LIMIT")
    try:
        obj = json.loads(text, object_pairs_hook=unique)
        if not isinstance(obj, dict) or set(obj) != {"present", "confidence", "quotes"}:
            raise ValueError
        decision = parse_response(text)
        text_for_storage = "".join(decision.quotes).encode("utf8")
        if not decision.parse_ok or b"\0" in text_for_storage:
            raise ValueError
        return replace(result, data=checked_result(decision, query))
    except (ValueError, RecursionError):
        return replace(result, error="INVALID_BUSINESS")


async def exchange(
    query: Query,
    req: httpx.Request,
    transport: httpx.AsyncBaseTransport,
    *,
    before_send: Callable[[], None],
) -> Outcome:
    """The caller owns the already committed reservation. No fallback transport."""
    if type(transport) is not httpx.MockTransport:
        billing_gate()
    if (
        req.method != "POST"
        or str(req.url) != ENDPOINT
        or req.content != request(query, "").content
    ):
        raise PermissionError("unapproved wire request")
    result = Outcome(query.query_id, prompt_digest(query), None, None, 0)
    async with httpx.AsyncClient(
        transport=transport,
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(30, connect=5),
    ) as client:
        # Synchronous DB check outside network timeout and transport error handling.
        # A failed guard must propagate to the worker without entering send().
        before_send()
        start = time.monotonic()
        try:
            async with asyncio.timeout(DEADLINE):
                response = await client.send(req)
                result = decode(response, query, result)
        except (TimeoutError, httpx.TimeoutException):
            result = replace(result, error="TIMEOUT")
        except (httpx.HTTPError, OSError, httpx.StreamError):
            result = replace(result, error="TRANSPORT_ERROR")
    elapsed = time.monotonic() - start
    if elapsed >= DEADLINE:
        result = replace(result, error="TIMEOUT", data=None)
    return replace(result, latency_ms=elapsed * 1000)
