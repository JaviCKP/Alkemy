"""Adaptador síncrono para servidores compatibles con OpenAI Chat Completions."""

from __future__ import annotations

import os
from time import perf_counter
from typing import Any

import httpx

from synthdb.semantic.llm.provider import (
    ProviderResponse,
    ProviderTimeout,
    ProviderUnavailable,
    ResponseSchema,
    SchemaViolation,
    _normalize_http_base_url,
    _optional_nonnegative_int,
    _raise_for_http_status,
    _safe_fingerprint,
    _validate_generation_arguments,
    _validate_timeout_seconds,
)

DEFAULT_OPENAI_COMPAT_BASE_URL = "http://localhost:8000"
_API_KEY_ENV = "SYNTHDB_LLM_API_KEY"


class OpenAICompatProvider:
    """Cliente único para vLLM, llama.cpp, LM Studio y APIs compatibles."""

    def __init__(
        self,
        *,
        model: str,
        base_url: str = DEFAULT_OPENAI_COMPAT_BASE_URL,
        timeout_seconds: float = 120.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base_url = _normalize_http_base_url(
            base_url,
            provider_name="OpenAI-compatible",
        )
        self._fingerprint = _safe_fingerprint(
            provider_name="openai_compat",
            model=model,
            base_url=self._base_url,
        )
        self._model = model
        self._timeout_seconds = _validate_timeout_seconds(
            timeout_seconds,
            provider_name="OpenAI-compatible",
        )
        self._transport = transport

    @property
    def fingerprint(self) -> str:
        """Identidad estable que excluye siempre la API key."""
        return self._fingerprint

    def analyze(
        self,
        prompt: str,
        response_schema: ResponseSchema,
        *,
        temperature: float,
        max_tokens: int,
        seed: int | None,
    ) -> ProviderResponse:
        """Invoca ``/v1/chat/completions`` con ``json_schema`` estricto."""
        _validate_generation_arguments(
            temperature=temperature,
            max_tokens=max_tokens,
            seed=seed,
        )
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "semantic_proposal",
                    "strict": True,
                    "schema": response_schema,
                },
            },
        }
        if seed is not None:
            payload["seed"] = seed
        headers = _authorization_headers()
        endpoint = _chat_completions_endpoint(self._base_url)

        started = perf_counter()
        try:
            with httpx.Client(
                timeout=self._timeout_seconds,
                transport=self._transport,
            ) as client:
                response = client.post(endpoint, json=payload, headers=headers)
        except httpx.TimeoutException:
            raise ProviderTimeout(
                f"el proveedor OpenAI-compatible superó el timeout de "
                f"{self._timeout_seconds:g} s; aumenta llm.timeout_seconds si procede."
            ) from None
        except httpx.RequestError:
            raise ProviderUnavailable(
                "no se pudo conectar con el proveedor OpenAI-compatible; "
                "comprueba base_url y que el servidor esté activo."
            ) from None
        elapsed_ms = (perf_counter() - started) * 1000.0

        _raise_for_http_status(
            status_code=response.status_code,
            provider_name="OpenAI-compatible",
        )
        try:
            envelope = response.json()
        except ValueError:
            raise ProviderUnavailable(
                "OpenAI-compatible devolvió una envoltura HTTP que no es JSON; revisa base_url."
            ) from None
        if not isinstance(envelope, dict):
            raise ProviderUnavailable("OpenAI-compatible devolvió una envoltura HTTP inválida.")

        choices = envelope.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ProviderUnavailable(
                "OpenAI-compatible devolvió una envoltura HTTP sin choices[0]."
            )
        choice = choices[0]
        finish_reason = choice.get("finish_reason")
        if finish_reason == "length":
            raise SchemaViolation(
                "OpenAI-compatible finalizó por límite de tokens; aumenta llm.max_output_tokens."
            )
        if not isinstance(finish_reason, str) or not finish_reason:
            raise ProviderUnavailable(
                "OpenAI-compatible devolvió una envoltura HTTP sin finish_reason válido."
            )
        message = choice.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise ProviderUnavailable(
                "OpenAI-compatible devolvió una envoltura HTTP sin message.content utilizable."
            )

        usage = envelope.get("usage")
        if usage is not None and not isinstance(usage, dict):
            raise ProviderUnavailable(
                "OpenAI-compatible devolvió una envoltura HTTP con usage inválido."
            )
        usage = usage or {}
        return ProviderResponse(
            raw_content=content,
            input_tokens=_optional_nonnegative_int(
                usage.get("prompt_tokens"),
                field="usage.prompt_tokens",
                provider_name="OpenAI-compatible",
            ),
            output_tokens=_optional_nonnegative_int(
                usage.get("completion_tokens"),
                field="usage.completion_tokens",
                provider_name="OpenAI-compatible",
            ),
            latency_ms=elapsed_ms,
        )


def _authorization_headers() -> dict[str, str]:
    """Lee la API key exclusivamente del entorno y nunca la persiste."""
    api_key = os.environ.get(_API_KEY_ENV)
    if not api_key:
        return {}
    if any(ord(char) < 32 for char in api_key):
        raise ProviderUnavailable(
            f"{_API_KEY_ENV} contiene caracteres de control; corrige la variable de entorno."
        )
    return {"Authorization": f"Bearer {api_key}"}


def _chat_completions_endpoint(base_url: str) -> str:
    """Admite tanto una raíz de servidor como una base terminada en ``/v1``."""
    if base_url.endswith("/v1"):
        return f"{base_url}/chat/completions"
    return f"{base_url}/v1/chat/completions"
