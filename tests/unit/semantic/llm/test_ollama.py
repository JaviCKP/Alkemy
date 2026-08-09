from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from synthdb.semantic.llm.ollama import OllamaProvider
from synthdb.semantic.llm.provider import (
    ProviderTimeout,
    ProviderUnavailable,
    SchemaViolation,
)

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
    "additionalProperties": False,
}


def _provider(handler: httpx.MockTransport) -> OllamaProvider:
    return OllamaProvider(
        model="qwen2.5:7b-instruct",
        transport=handler,
        timeout_seconds=2.5,
    )


def test_ollama_posts_exact_schema_options_and_extracts_metrics() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "message": {"role": "assistant", "content": '{"ok":true}'},
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 123,
                "eval_count": 17,
                "total_duration": 25_000_000,
            },
        )

    provider = _provider(httpx.MockTransport(handler))

    response = provider.analyze(
        "prompt unicode ñ\r\n",
        _SCHEMA,
        temperature=0.2,
        max_tokens=321,
        seed=42,
    )

    assert seen["url"] == "http://localhost:11434/api/chat"
    assert seen["body"] == {
        "model": "qwen2.5:7b-instruct",
        "messages": [{"role": "user", "content": "prompt unicode ñ\r\n"}],
        "stream": False,
        "format": _SCHEMA,
        "options": {"temperature": 0.2, "seed": 42, "num_predict": 321},
    }
    assert response.raw_content == '{"ok":true}'
    assert response.input_tokens == 123
    assert response.output_tokens == 17
    assert response.latency_ms == 25.0
    assert "qwen2.5" in provider.fingerprint


def test_ollama_omits_seed_when_backend_seed_is_none() -> None:
    seen_options: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_options.update(json.loads(request.content)["options"])
        return httpx.Response(
            200,
            json={"message": {"content": "{}"}, "done": True, "done_reason": "stop"},
        )

    _provider(httpx.MockTransport(handler)).analyze(
        "prompt",
        _SCHEMA,
        temperature=0.0,
        max_tokens=10,
        seed=None,
    )

    assert "seed" not in seen_options


def test_ollama_token_limit_is_a_schema_violation() -> None:
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(
            200,
            json={
                "message": {"content": '{"ok":'},
                "done": True,
                "done_reason": "length",
            },
        )
    )

    with pytest.raises(SchemaViolation, match="límite de tokens"):
        _provider(transport).analyze("prompt", _SCHEMA, temperature=0.0, max_tokens=10, seed=1)


@pytest.mark.parametrize(
    "envelope",
    [
        {},
        {"message": {}},
        {"message": {"content": ""}, "done": True},
        {"message": {"content": "{}"}, "done": False},
    ],
    ids=["empty", "missing_content", "empty_content", "not_done"],
)
def test_ollama_rejects_empty_or_malformed_envelopes(envelope: dict[str, Any]) -> None:
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json=envelope))

    with pytest.raises(ProviderUnavailable, match="envoltura"):
        _provider(transport).analyze("prompt", _SCHEMA, temperature=0.0, max_tokens=10, seed=1)


def test_ollama_rejects_non_json_http_envelope_without_echoing_it() -> None:
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(200, content=b"SECRET_RESPONSE_BODY")
    )

    with pytest.raises(ProviderUnavailable) as exc_info:
        _provider(transport).analyze("prompt", _SCHEMA, temperature=0.0, max_tokens=10, seed=1)

    assert "SECRET_RESPONSE_BODY" not in str(exc_info.value)


@pytest.mark.parametrize("status", [401, 429, 500])
def test_ollama_http_errors_are_actionable_without_response_body(
    status: int,
) -> None:
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(status, text="SECRET_RESPONSE_BODY")
    )

    with pytest.raises(ProviderUnavailable) as exc_info:
        _provider(transport).analyze("prompt", _SCHEMA, temperature=0.0, max_tokens=10, seed=1)

    message = str(exc_info.value)
    assert str(status) in message
    assert "SECRET_RESPONSE_BODY" not in message


def test_ollama_maps_timeout_and_connection_without_retrying_internally() -> None:
    calls = 0

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("SECRET_TIMEOUT", request=request)

    with pytest.raises(ProviderTimeout) as timeout_info:
        _provider(httpx.MockTransport(timeout_handler)).analyze(
            "prompt", _SCHEMA, temperature=0.0, max_tokens=10, seed=1
        )
    assert calls == 1
    assert "SECRET_TIMEOUT" not in str(timeout_info.value)

    def connection_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("SECRET_CONNECTION", request=request)

    with pytest.raises(ProviderUnavailable) as connection_info:
        _provider(httpx.MockTransport(connection_handler)).analyze(
            "prompt", _SCHEMA, temperature=0.0, max_tokens=10, seed=1
        )
    assert "SECRET_CONNECTION" not in str(connection_info.value)
