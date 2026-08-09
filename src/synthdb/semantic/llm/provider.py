"""Contrato común y reintentos acotados para proveedores semánticos.

Los adaptadores HTTP devuelven contenido crudo y métricas. Esta capa no confía
en ese contenido: antes de aceptarlo lo entrega al validador cerrado de
``SemanticProposal/1``. Solo una ``SchemaViolation`` —incluida una respuesta
JSON inválida— permite repetir la llamada, con un máximo total de tres intentos.
Fallos de transporte, autenticación o envoltura HTTP se propagan de inmediato.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from urllib.parse import quote, urlsplit

MAX_SCHEMA_RETRIES = 2
"""Máximo de repeticiones tras el intento inicial."""

ResponseSchema = dict[str, Any]
ContentValidator = Callable[[str], object]


@dataclass(frozen=True, slots=True)
class ProviderResponse:
    """Respuesta cruda de un proveedor junto con métricas opcionales."""

    raw_content: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: float | None = None


class ProviderError(RuntimeError):
    """Error saneado en la frontera de un proveedor LLM."""


class SchemaViolation(ProviderError):
    """El modelo no terminó o no produjo contenido conforme al contrato."""


class ProviderTimeout(ProviderError):
    """El proveedor superó el timeout configurado."""


class ProviderUnavailable(ProviderError):
    """El endpoint no está disponible o devolvió una envoltura inutilizable."""


@runtime_checkable
class LLMProvider(Protocol):
    """Interfaz síncrona común de los proveedores semánticos."""

    @property
    def fingerprint(self) -> str:
        """Devuelve una identidad estable que nunca contiene credenciales."""

    def analyze(
        self,
        prompt: str,
        response_schema: ResponseSchema,
        *,
        temperature: float,
        max_tokens: int,
        seed: int | None,
    ) -> ProviderResponse:
        """Solicita contenido JSON restringido por ``response_schema``."""


def analyze_with_retries(
    provider: LLMProvider,
    prompt: str,
    response_schema: ResponseSchema,
    *,
    temperature: float,
    max_tokens: int,
    seed: int | None,
    validator: ContentValidator | None = None,
    max_retries: int = MAX_SCHEMA_RETRIES,
) -> ProviderResponse:
    """Invoca y valida una respuesta con reintentos solo de esquema.

    Args:
        provider: Adaptador que realiza la llamada síncrona.
        prompt: Prompt completo y ya presupuestado.
        response_schema: JSON Schema exacto enviado al backend.
        temperature: Temperatura de muestreo del proveedor.
        max_tokens: Tope de tokens de salida.
        seed: Semilla del backend cuando la soporte.
        validator: Validador del contenido crudo. Por defecto usa la frontera
            ``validate_semantic_proposal_json`` de H3-R1.
        max_retries: Repeticiones tras el intento inicial; debe estar entre 0 y
            ``MAX_SCHEMA_RETRIES``.

    Returns:
        La primera respuesta cuyo contenido supera el validador.

    Raises:
        SchemaViolation: Si todos los intentos permitidos incumplen el esquema.
        ProviderError: Inmediatamente para cualquier fallo no reintentable.
        ValueError: Si los límites de la llamada no son válidos.
    """
    _validate_generation_arguments(
        temperature=temperature,
        max_tokens=max_tokens,
        seed=seed,
    )
    if isinstance(max_retries, bool) or not 0 <= max_retries <= MAX_SCHEMA_RETRIES:
        raise ValueError(
            f"max_retries debe estar entre 0 y {MAX_SCHEMA_RETRIES}, no {max_retries!r}."
        )
    if validator is None:
        from synthdb.semantic.llm.contract import validate_semantic_proposal_json

        validator = validate_semantic_proposal_json

    attempts = max_retries + 1
    for attempt in range(1, attempts + 1):
        try:
            response = provider.analyze(
                prompt,
                response_schema,
                temperature=temperature,
                max_tokens=max_tokens,
                seed=seed,
            )
        except SchemaViolation:
            if attempt == attempts:
                break
        else:
            try:
                validator(response.raw_content)
            except (SchemaViolation, ValueError):
                if attempt == attempts:
                    break
            else:
                return response

    raise SchemaViolation(
        f"el proveedor no produjo JSON conforme al contrato tras {attempts} intentos; "
        "revisa el modelo, el presupuesto de salida o el prompt."
    ) from None


def _validate_generation_arguments(
    *,
    temperature: float,
    max_tokens: int,
    seed: int | None,
) -> None:
    """Valida números antes de cruzar la frontera HTTP."""
    if isinstance(temperature, bool) or not isinstance(temperature, int | float):
        raise ValueError(f"temperature debe ser un número finito >= 0, no {temperature!r}.")
    if not math.isfinite(float(temperature)) or temperature < 0:
        raise ValueError(f"temperature debe ser un número finito >= 0, no {temperature!r}.")
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens <= 0:
        raise ValueError(f"max_tokens debe ser un entero positivo, no {max_tokens!r}.")
    if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int)):
        raise ValueError(f"seed debe ser un entero o None, no {seed!r}.")


def _validate_timeout_seconds(timeout_seconds: float, *, provider_name: str) -> float:
    """Valida un timeout público, finito y estrictamente positivo."""
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int | float):
        raise ValueError(
            f"timeout_seconds de {provider_name} debe ser positivo, no {timeout_seconds!r}."
        )
    value = float(timeout_seconds)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(
            f"timeout_seconds de {provider_name} debe ser positivo, no {timeout_seconds!r}."
        )
    return value


def _normalize_http_base_url(base_url: str, *, provider_name: str) -> str:
    """Normaliza una URL HTTP sin credenciales, query ni fragmento."""
    if not isinstance(base_url, str) or not base_url or any(ord(char) < 32 for char in base_url):
        raise ValueError(f"base_url de {provider_name} debe ser una URL HTTP/HTTPS válida.")
    try:
        parsed = urlsplit(base_url)
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"base_url de {provider_name} debe tener host y puerto válidos.") from exc
    if parsed.scheme not in {"http", "https"} or parsed.hostname is None:
        raise ValueError(f"base_url de {provider_name} debe usar http/https e incluir un host.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(
            f"base_url de {provider_name} no admite credenciales; usa la variable de entorno."
        )
    if parsed.query or parsed.fragment:
        raise ValueError(f"base_url de {provider_name} no admite query ni fragmento.")

    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    authority = host if port is None else f"{host}:{port}"
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{authority}{path}"


def _safe_fingerprint(*, provider_name: str, model: str, base_url: str) -> str:
    """Compone una huella estable solo con componentes públicos saneados."""
    if not isinstance(model, str) or not model.strip() or any(ord(char) < 32 for char in model):
        raise ValueError(f"model de {provider_name} debe ser una cadena no vacía sin controles.")
    safe_model = quote(model, safe="._/-")
    safe_endpoint = quote(base_url, safe=":/[]@._-")
    return f"{provider_name}:{safe_model}:{safe_endpoint}"


def _optional_nonnegative_int(value: object, *, field: str, provider_name: str) -> int | None:
    """Extrae una métrica entera opcional sin aceptar bool ni negativos."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ProviderUnavailable(
            f"{provider_name} devolvió una envoltura HTTP inválida: métrica {field!r}."
        )
    return value


def _optional_nonnegative_float(
    value: object,
    *,
    field: str,
    provider_name: str,
) -> float | None:
    """Extrae una métrica real opcional, finita y no negativa."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ProviderUnavailable(
            f"{provider_name} devolvió una envoltura HTTP inválida: métrica {field!r}."
        )
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ProviderUnavailable(
            f"{provider_name} devolvió una envoltura HTTP inválida: métrica {field!r}."
        )
    return result


def _raise_for_http_status(*, status_code: int, provider_name: str) -> None:
    """Convierte estados HTTP en errores accionables sin inspeccionar el cuerpo."""
    if 200 <= status_code < 300:
        return
    if status_code in {401, 403}:
        action = "revisa la autenticación configurada para el endpoint"
    elif status_code == 429:
        action = "el endpoint está limitando solicitudes; espera o revisa su cuota"
    elif status_code >= 500:
        action = "el servidor no está disponible; revisa el endpoint y vuelve a intentarlo"
    else:
        action = "revisa base_url, model y el soporte de salida JSON estructurada"
    raise ProviderUnavailable(f"{provider_name} respondió HTTP {status_code}; {action}.")
