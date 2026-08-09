from __future__ import annotations

import json
from dataclasses import FrozenInstanceError, dataclass
from typing import Any

import pytest

from synthdb.semantic import llm
from synthdb.semantic.llm.contract import MAX_SEMANTIC_PROPOSAL_BYTES, SemanticProposal
from synthdb.semantic.llm.provider import (
    ProviderResponse,
    ProviderTimeout,
    ProviderUnavailable,
    SchemaViolation,
    analyze_with_retries,
)


def _valid_content() -> str:
    return json.dumps(
        {
            "version": "semantic-proposal/1",
            "schema_hash": "a" * 64,
            "tables": [
                {
                    "table_name": "clientes",
                    "entity": "cliente",
                    "confidence": 0.95,
                    "evidence": [{"kind": "table_name", "table_name": "clientes"}],
                    "uncertainties": [],
                    "columns": [
                        {
                            "table_name": "clientes",
                            "column_name": "email",
                            "semantic_role": "email",
                            "generator": {
                                "type": "faker",
                                "params": {"provider": "email"},
                            },
                            "confidence": 0.98,
                            "evidence": [
                                {
                                    "kind": "column_name",
                                    "table_name": "clientes",
                                    "column_name": "email",
                                }
                            ],
                            "uncertainties": [],
                            "rules": [],
                        }
                    ],
                    "relationship_hints": [],
                }
            ],
        },
        separators=(",", ":"),
    )


@dataclass
class _FakeProvider:
    outcomes: list[ProviderResponse | Exception]
    calls: int = 0

    @property
    def fingerprint(self) -> str:
        return "fake:model:test"

    def analyze(
        self,
        prompt: str,
        response_schema: dict[str, Any],
        *,
        temperature: float,
        max_tokens: int,
        seed: int | None,
    ) -> ProviderResponse:
        del prompt, response_schema, temperature, max_tokens, seed
        outcome = self.outcomes[self.calls]
        self.calls += 1
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _request(provider: _FakeProvider) -> ProviderResponse:
    return analyze_with_retries(
        provider,
        "prompt estable",
        SemanticProposal.model_json_schema(),
        temperature=0.0,
        max_tokens=512,
        seed=7,
    )


def test_provider_response_is_immutable_and_carries_optional_metrics() -> None:
    response = ProviderResponse(
        raw_content="{}",
        input_tokens=12,
        output_tokens=7,
        latency_ms=3.5,
    )

    assert response.input_tokens == 12
    with pytest.raises(FrozenInstanceError):
        response.raw_content = "changed"  # type: ignore[misc]


def test_public_package_exports_the_provider_stack() -> None:
    assert llm.ProviderResponse is ProviderResponse
    assert llm.OllamaProvider.__name__ == "OllamaProvider"
    assert llm.OpenAICompatProvider.__name__ == "OpenAICompatProvider"
    assert callable(llm.analyze_schema)


@pytest.mark.parametrize("successful_attempt", [1, 2, 3])
def test_schema_validation_can_succeed_on_attempt_one_two_or_three(
    successful_attempt: int,
) -> None:
    invalid = ProviderResponse(raw_content="")
    valid = ProviderResponse(raw_content=_valid_content(), output_tokens=99)
    provider = _FakeProvider([invalid] * (successful_attempt - 1) + [valid])

    response = _request(provider)

    assert response is valid
    assert provider.calls == successful_attempt


@pytest.mark.parametrize(
    "invalid_content",
    [
        "",
        '{"version":"semantic-proposal/1"',
        "```json\n{}\n```",
        json.dumps(
            {
                "version": "semantic-proposal/1",
                "schema_hash": "a" * 64,
                "tables": [],
                "extra": True,
            }
        ),
        " " * (MAX_SEMANTIC_PROPOSAL_BYTES + 1),
    ],
    ids=["empty", "truncated", "markdown", "extra", "over_1mb"],
)
def test_invalid_json_or_contract_stops_after_exactly_three_calls(
    invalid_content: str,
) -> None:
    provider = _FakeProvider([ProviderResponse(raw_content=invalid_content)] * 3)

    with pytest.raises(SchemaViolation, match="3 intentos") as exc_info:
        _request(provider)

    assert provider.calls == 3
    if invalid_content:
        assert invalid_content[:40] not in str(exc_info.value)


@pytest.mark.parametrize(
    "failure",
    [
        ProviderTimeout("timeout saneado"),
        ProviderUnavailable("no disponible"),
    ],
    ids=["timeout", "unavailable"],
)
def test_non_schema_provider_failures_are_not_retried(failure: Exception) -> None:
    provider = _FakeProvider([failure, ProviderResponse(raw_content=_valid_content())])

    with pytest.raises(type(failure)):
        _request(provider)

    assert provider.calls == 1


def test_provider_schema_violation_is_retryable_without_echoing_provider_content() -> None:
    provider = _FakeProvider(
        [
            SchemaViolation("respuesta truncada SECRET_RESPONSE_BODY"),
            ProviderResponse(raw_content=_valid_content()),
        ]
    )

    response = _request(provider)

    assert response.raw_content == _valid_content()
    assert provider.calls == 2
