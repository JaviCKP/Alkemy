"""Adaptador síncrono para la API nativa de Ollama."""

from __future__ import annotations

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
    _optional_nonnegative_float,
    _optional_nonnegative_int,
    _raise_for_http_status,
    _safe_fingerprint,
    _validate_generation_arguments,
    _validate_timeout_seconds,
)

DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434"


class OllamaProvider:
    """Cliente de ``POST /api/chat`` con JSON Schema exacto y sin streaming."""

    def __init__(
        self,
        *,
        model: str,
        base_url: str = DEFAULT_OLLAMA_BASE_URL,
        timeout_seconds: float = 120.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base_url = _normalize_http_base_url(base_url, provider_name="Ollama")
        self._fingerprint = _safe_fingerprint(
            provider_name="ollama",
            model=model,
            base_url=self._base_url,
        )
        self._model = model
        self._timeout_seconds = _validate_timeout_seconds(
            timeout_seconds,
            provider_name="Ollama",
        )
        self._transport = transport

    @property
    def fingerprint(self) -> str:
        """Identidad estable sin headers, respuestas ni credenciales."""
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
        """Invoca Ollama y extrae estrictamente ``message.content``."""
        _validate_generation_arguments(
            temperature=temperature,
            max_tokens=max_tokens,
            seed=seed,
        )
        options: dict[str, int | float] = {
            "temperature": temperature,
            "num_predict": max_tokens,
        }
        if seed is not None:
            options["seed"] = seed
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "format": response_schema,
            "options": options,
        }

        started = perf_counter()
        try:
            with httpx.Client(
                timeout=self._timeout_seconds,
                transport=self._transport,
            ) as client:
                response = client.post(f"{self._base_url}/api/chat", json=payload)
        except httpx.TimeoutException:
            raise ProviderTimeout(
                f"Ollama superó el timeout de {self._timeout_seconds:g} s; "
                "revisa el modelo o aumenta llm.timeout_seconds."
            ) from None
        except httpx.RequestError:
            raise ProviderUnavailable(
                "no se pudo conectar con Ollama; comprueba base_url y que el servidor esté activo."
            ) from None
        elapsed_ms = (perf_counter() - started) * 1000.0

        _raise_for_http_status(status_code=response.status_code, provider_name="Ollama")
        try:
            envelope = response.json()
        except ValueError:
            raise ProviderUnavailable(
                "Ollama devolvió una envoltura HTTP que no es JSON; revisa base_url."
            ) from None
        if not isinstance(envelope, dict):
            raise ProviderUnavailable("Ollama devolvió una envoltura HTTP inválida.")

        done_reason = envelope.get("done_reason")
        if done_reason == "length":
            raise SchemaViolation(
                "Ollama finalizó por límite de tokens; aumenta llm.max_output_tokens."
            )
        if envelope.get("done") is not True:
            raise ProviderUnavailable(
                "Ollama devolvió una envoltura HTTP incompleta (done != true)."
            )
        if done_reason is not None and not isinstance(done_reason, str):
            raise ProviderUnavailable("Ollama devolvió una envoltura HTTP inválida.")
        message = envelope.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise ProviderUnavailable(
                "Ollama devolvió una envoltura HTTP sin message.content utilizable."
            )

        total_duration_ns = _optional_nonnegative_float(
            envelope.get("total_duration"),
            field="total_duration",
            provider_name="Ollama",
        )
        return ProviderResponse(
            raw_content=content,
            input_tokens=_optional_nonnegative_int(
                envelope.get("prompt_eval_count"),
                field="prompt_eval_count",
                provider_name="Ollama",
            ),
            output_tokens=_optional_nonnegative_int(
                envelope.get("eval_count"),
                field="eval_count",
                provider_name="Ollama",
            ),
            latency_ms=(
                total_duration_ns / 1_000_000.0 if total_duration_ns is not None else elapsed_ms
            ),
        )
