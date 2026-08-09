from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from synthdb.semantic.llm.openai_compat import OpenAICompatProvider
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


def _provider(
    handler: httpx.MockTransport,
    *,
    base_url: str = "https://llm.example.test",
) -> OpenAICompatProvider:
    return OpenAICompatProvider(
        model="served-model",
        base_url=base_url,
        transport=handler,
        timeout_seconds=2.5,
    )


@pytest.mark.parametrize(
    "base_url",
    [
        "ftp://llm.example.test",
        "https://user:password@llm.example.test",
        "llm.example.test",
        "https:///missing-host",
    ],
)
def test_openai_compat_rejects_unsafe_base_urls(base_url: str) -> None:
    with pytest.raises(ValueError, match="base_url"):
        _provider(httpx.MockTransport(lambda _request: httpx.Response(200)), base_url=base_url)


@pytest.mark.parametrize("api_key", [None, "top-secret-key"])
def test_openai_compat_uses_api_key_only_from_environment(
    monkeypatch: pytest.MonkeyPatch,
    api_key: str | None,
) -> None:
    if api_key is None:
        monkeypatch.delenv("SYNTHDB_LLM_API_KEY", raising=False)
    else:
        monkeypatch.setenv("SYNTHDB_LLM_API_KEY", api_key)
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["authorization"] = request.headers.get("authorization")
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": '{"ok":true}'},
                    }
                ],
                "usage": {"prompt_tokens": 55, "completion_tokens": 8},
            },
        )

    provider = _provider(httpx.MockTransport(handler))
    response = provider.analyze(
        "prompt",
        _SCHEMA,
        temperature=0.1,
        max_tokens=222,
        seed=9,
    )

    assert seen["authorization"] == (f"Bearer {api_key}" if api_key else None)
    assert seen["url"] == "https://llm.example.test/v1/chat/completions"
    assert seen["body"] == {
        "model": "served-model",
        "messages": [{"role": "user", "content": "prompt"}],
        "temperature": 0.1,
        "max_tokens": 222,
        "seed": 9,
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "semantic_proposal",
                "strict": True,
                "schema": _SCHEMA,
            },
        },
    }
    assert response.raw_content == '{"ok":true}'
    assert response.input_tokens == 55
    assert response.output_tokens == 8
    assert response.latency_ms is not None and response.latency_ms >= 0.0
    assert api_key is None or api_key not in provider.fingerprint


def test_openai_compat_omits_none_seed() -> None:
    seen_body: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_body.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]},
        )

    _provider(httpx.MockTransport(handler)).analyze(
        "prompt", _SCHEMA, temperature=0.0, max_tokens=10, seed=None
    )

    assert "seed" not in seen_body


def test_openai_compat_token_limit_is_a_schema_violation() -> None:
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(
            200,
            json={"choices": [{"finish_reason": "length", "message": {"content": '{"ok":'}}]},
        )
    )

    with pytest.raises(SchemaViolation, match="límite de tokens"):
        _provider(transport).analyze("prompt", _SCHEMA, temperature=0.0, max_tokens=10, seed=1)


@pytest.mark.parametrize(
    "envelope",
    [
        {},
        {"choices": []},
        {"choices": [{}]},
        {"choices": [{"finish_reason": "stop", "message": {}}]},
        {"choices": [{"finish_reason": "stop", "message": {"content": ""}}]},
    ],
    ids=["empty", "empty_choices", "empty_choice", "missing_content", "empty_content"],
)
def test_openai_compat_rejects_empty_or_malformed_envelopes(
    envelope: dict[str, Any],
) -> None:
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json=envelope))

    with pytest.raises(ProviderUnavailable, match="envoltura"):
        _provider(transport).analyze("prompt", _SCHEMA, temperature=0.0, max_tokens=10, seed=1)


def test_openai_compat_rejects_non_json_http_envelope_without_echoing_it() -> None:
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(200, content=b"SECRET_RESPONSE_BODY")
    )

    with pytest.raises(ProviderUnavailable) as exc_info:
        _provider(transport).analyze("prompt", _SCHEMA, temperature=0.0, max_tokens=10, seed=1)

    assert "SECRET_RESPONSE_BODY" not in str(exc_info.value)


@pytest.mark.parametrize("status", [401, 429, 500])
def test_openai_compat_http_errors_hide_key_headers_and_body(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    monkeypatch.setenv("SYNTHDB_LLM_API_KEY", "top-secret-key")
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(status, text="SECRET_RESPONSE_BODY")
    )

    with pytest.raises(ProviderUnavailable) as exc_info:
        _provider(transport).analyze("prompt", _SCHEMA, temperature=0.0, max_tokens=10, seed=1)

    message = str(exc_info.value)
    assert str(status) in message
    assert "top-secret-key" not in message
    assert "Authorization" not in message
    assert "SECRET_RESPONSE_BODY" not in message


def test_openai_compat_maps_timeout_and_connection_without_secret_details() -> None:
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
