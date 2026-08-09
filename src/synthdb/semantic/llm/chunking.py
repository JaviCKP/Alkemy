"""Chunking determinista y fusión segura de propuestas semánticas.

Cada chunk representa una tabla objetivo con sus padres directos. El presupuesto
se mide sobre el prompt completo mediante la aproximación documentada
``ceil(bytes_utf8 / 4)``. Si una tabla no cabe, se eliminan primero detalles
opcionales de padres y después se divide en grupos contiguos de columnas; una
columna o comentario jamás se corta.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from synthdb.ir.schema import SchemaSpec
from synthdb.semantic.compatibility import (
    TableIdentity,
    identity_text,
    index_tables,
    table_identity,
)
from synthdb.semantic.llm.contract import (
    SEMANTIC_PROPOSAL_VERSION,
    EvidenceRef,
    ProposedTable,
    SemanticProposal,
    UncertaintyReason,
    validate_proposal_against_schema,
    validate_semantic_proposal_json,
)
from synthdb.semantic.llm.prompts import ParentDetail, build_prompt
from synthdb.semantic.llm.provider import (
    LLMProvider,
    ProviderResponse,
    analyze_with_retries,
)


class PromptBudgetExceeded(ValueError):
    """Ni una columna completa cabe en el presupuesto de entrada."""


@dataclass(frozen=True, slots=True)
class SchemaChunk:
    """Prompt presupuestado para columnas contiguas de una tabla objetivo."""

    target_table: TableIdentity
    column_names: tuple[str, ...]
    parent_detail: ParentDetail
    include_relationship_hints: bool
    prompt: str
    estimated_tokens: int


@dataclass(frozen=True, slots=True)
class SchemaAnalysisResult:
    """Propuesta final y respuestas crudas exitosas de todos los chunks."""

    proposal: SemanticProposal
    responses: tuple[ProviderResponse, ...]

    @property
    def input_tokens(self) -> int | None:
        """Suma tokens de entrada si todos los proveedores los informaron."""
        return _sum_optional_int(response.input_tokens for response in self.responses)

    @property
    def output_tokens(self) -> int | None:
        """Suma tokens de salida si todos los proveedores los informaron."""
        return _sum_optional_int(response.output_tokens for response in self.responses)

    @property
    def latency_ms(self) -> float | None:
        """Suma latencias si todas las llamadas las informaron."""
        values = [response.latency_ms for response in self.responses]
        return (
            None
            if any(value is None for value in values)
            else sum(value or 0.0 for value in values)
        )


def estimate_prompt_tokens(prompt: str) -> int:
    """Estima tokens como ``ceil(bytes UTF-8 / 4)``.

    Es una aproximación conservadora y estable entre plataformas; se aplica al
    prompt final, no solo al fragmento de esquema.
    """
    byte_count = len(prompt.encode("utf-8"))
    return (byte_count + 3) // 4


def chunk_schema(
    schema: SchemaSpec,
    *,
    input_token_budget: int,
) -> tuple[SchemaChunk, ...]:
    """Trocea todo el esquema por tabla y, si hace falta, por columnas.

    Args:
        schema: IR canónica con hash calculado.
        input_token_budget: Máximo estimado para cada prompt completo.

    Returns:
        Chunks agrupados en orden de tablas y columnas de la IR.

    Raises:
        PromptBudgetExceeded: Si una sola columna completa no cabe.
        ValueError: Si el esquema o presupuesto no son utilizables.
    """
    if (
        isinstance(input_token_budget, bool)
        or not isinstance(input_token_budget, int)
        or input_token_budget <= 0
    ):
        raise ValueError(
            f"input_token_budget debe ser un entero positivo, no {input_token_budget!r}."
        )
    if schema.hash is None:
        raise ValueError("SchemaSpec no tiene hash; calcúlalo antes del chunking.")
    identities = [table_identity(table) for table in schema.tables]
    if not identities:
        raise ValueError("SchemaSpec no contiene tablas para analizar.")
    if len(identities) != len(set(identities)):
        raise ValueError("SchemaSpec contiene identidades de tabla duplicadas.")

    chunks: list[SchemaChunk] = []
    for table in schema.tables:
        identity = table_identity(table)
        columns = tuple(column.name for column in table.columns)
        if not columns:
            raise ValueError(f"la tabla {identity_text(identity)!r} no contiene columnas.")

        full = _make_chunk(
            schema,
            target_table=identity,
            column_names=columns,
            parent_detail="full",
            include_relationship_hints=True,
        )
        if full.estimated_tokens <= input_token_budget:
            chunks.append(full)
            continue

        minimal = _make_chunk(
            schema,
            target_table=identity,
            column_names=columns,
            parent_detail="minimal",
            include_relationship_hints=True,
        )
        if minimal.estimated_tokens <= input_token_budget:
            chunks.append(minimal)
            continue

        chunks.extend(
            _split_table_columns(
                schema,
                target_table=identity,
                column_names=columns,
                input_token_budget=input_token_budget,
            )
        )
    return tuple(chunks)


build_schema_chunks = chunk_schema
"""Alias explícito para consumidores que prefieren el nombre descriptivo largo."""


def merge_chunk_proposals(
    schema: SchemaSpec,
    chunks: Sequence[SchemaChunk],
    proposals: Sequence[SemanticProposal],
) -> SemanticProposal:
    """Fusiona partes, restaura el orden IR y revalida contrato e IR.

    Args:
        schema: La misma IR usada para construir los chunks.
        chunks: Descriptores completos de cobertura.
        proposals: Una propuesta validada sintácticamente por chunk.

    Returns:
        Una única ``SemanticProposal/1`` en orden exacto de la IR.

    Raises:
        ValueError: Ante cobertura incompleta, objetos inventados o duplicados.
    """
    if len(chunks) != len(proposals):
        raise ValueError(f"se recibieron {len(proposals)} propuestas para {len(chunks)} chunks.")
    _validate_chunk_plan(schema, chunks)

    parts: dict[TableIdentity, list[ProposedTable]] = {}
    for chunk, proposal in zip(chunks, proposals, strict=True):
        table_proposal = _validate_chunk_proposal(schema, chunk, proposal)
        parts.setdefault(chunk.target_table, []).append(table_proposal)

    merged_tables: list[dict[str, Any]] = []
    for structural_table in schema.tables:
        identity = table_identity(structural_table)
        table_parts = parts.get(identity)
        if not table_parts:
            raise ValueError(f"falta la propuesta de la tabla {identity_text(identity)!r}.")
        first = table_parts[0]
        columns_by_name: dict[str, dict[str, Any]] = {}
        for part in table_parts:
            for column in part.columns:
                if column.column_name in columns_by_name:
                    raise ValueError(
                        f"columna duplicada al fusionar {identity_text(identity)}."
                        f"{column.column_name}."
                    )
                columns_by_name[column.column_name] = column.model_dump(mode="json")
        expected_columns = [column.name for column in structural_table.columns]
        if set(columns_by_name) != set(expected_columns):
            missing = [name for name in expected_columns if name not in columns_by_name]
            invented = [name for name in columns_by_name if name not in expected_columns]
            raise ValueError(
                f"cobertura de columnas inválida en {identity_text(identity)!r}; "
                f"faltan {missing!r}, inventadas {invented!r}."
            )

        merged_tables.append(
            {
                "schema_name": identity[0],
                "table_name": identity[1],
                "entity": first.entity,
                "confidence": min(part.confidence for part in table_parts),
                "evidence": _stable_union(
                    evidence for part in table_parts for evidence in part.evidence
                ),
                "uncertainties": _stable_union(
                    uncertainty for part in table_parts for uncertainty in part.uncertainties
                ),
                "columns": [columns_by_name[name] for name in expected_columns],
                "relationship_hints": [
                    hint.model_dump(mode="json")
                    for part in table_parts
                    for hint in part.relationship_hints
                ],
            }
        )

    if schema.hash is None:
        raise ValueError("SchemaSpec no tiene hash; no se puede fusionar.")
    raw = json.dumps(
        {
            "version": SEMANTIC_PROPOSAL_VERSION,
            "schema_hash": schema.hash,
            "tables": merged_tables,
        },
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    merged = validate_semantic_proposal_json(raw)
    return validate_proposal_against_schema(merged, schema)


def analyze_schema(
    schema: SchemaSpec,
    provider: LLMProvider,
    *,
    input_token_budget: int,
    max_output_tokens: int,
    temperature: float = 0.0,
    seed: int | None = None,
) -> SchemaAnalysisResult:
    """Ejecuta la ruta completa de chunks a propuesta validada, sin caché.

    El proveedor recibe siempre el JSON Schema exacto exportado por Pydantic.
    Cada respuesta se valida contra contrato, cobertura del chunk e IR dentro
    del bucle de reintentos; la fusión repite las dos fronteras.
    """
    chunks = chunk_schema(schema, input_token_budget=input_token_budget)
    response_schema = SemanticProposal.model_json_schema()
    responses: list[ProviderResponse] = []
    proposals: list[SemanticProposal] = []
    for chunk in chunks:

        def validate_content(raw_content: str, *, current: SchemaChunk = chunk) -> object:
            proposal = validate_semantic_proposal_json(raw_content)
            return _validate_chunk_proposal(schema, current, proposal)

        response = analyze_with_retries(
            provider,
            chunk.prompt,
            response_schema,
            temperature=temperature,
            max_tokens=max_output_tokens,
            seed=seed,
            validator=validate_content,
        )
        proposal = validate_semantic_proposal_json(response.raw_content)
        _validate_chunk_proposal(schema, chunk, proposal)
        responses.append(response)
        proposals.append(proposal)

    merged = merge_chunk_proposals(schema, chunks, proposals)
    return SchemaAnalysisResult(proposal=merged, responses=tuple(responses))


def _make_chunk(
    schema: SchemaSpec,
    *,
    target_table: TableIdentity,
    column_names: tuple[str, ...],
    parent_detail: ParentDetail,
    include_relationship_hints: bool,
) -> SchemaChunk:
    """Construye un descriptor desde el prompt final ya medido."""
    prompt = build_prompt(
        schema,
        target_table=target_table,
        column_names=column_names,
        parent_detail=parent_detail,
        include_relationship_hints=include_relationship_hints,
    )
    return SchemaChunk(
        target_table=target_table,
        column_names=column_names,
        parent_detail=parent_detail,
        include_relationship_hints=include_relationship_hints,
        prompt=prompt,
        estimated_tokens=estimate_prompt_tokens(prompt),
    )


def _split_table_columns(
    schema: SchemaSpec,
    *,
    target_table: TableIdentity,
    column_names: tuple[str, ...],
    input_token_budget: int,
) -> list[SchemaChunk]:
    """Agrupa columnas contiguas con búsqueda exponencial y binaria.

    Evita reserializar todos los prefijos ``1..n`` cuando casi toda una tabla
    cabe en el primer chunk, sin cambiar el resultado greedy maximal.
    """
    chunks: list[SchemaChunk] = []
    start = 0
    while start < len(column_names):
        include_relationship_hints = not chunks
        best_end = start + 1
        best = _make_chunk(
            schema,
            target_table=target_table,
            column_names=column_names[start:best_end],
            parent_detail="minimal",
            include_relationship_hints=include_relationship_hints,
        )
        if best.estimated_tokens > input_token_budget:
            column_name = column_names[start]
            raise PromptBudgetExceeded(
                f"{identity_text(target_table)}.{column_name} necesita "
                f"{best.estimated_tokens} tokens estimados y el presupuesto es "
                f"{input_token_budget}; aumenta llm.input_token_budget. La columna y "
                "sus comentarios no se truncaron."
            )

        probe_width = 2
        failed_end: int | None = None
        while best_end < len(column_names):
            candidate_end = min(len(column_names), start + probe_width)
            candidate = _make_chunk(
                schema,
                target_table=target_table,
                column_names=column_names[start:candidate_end],
                parent_detail="minimal",
                include_relationship_hints=include_relationship_hints,
            )
            if candidate.estimated_tokens <= input_token_budget:
                best = candidate
                best_end = candidate_end
                probe_width *= 2
                continue
            failed_end = candidate_end
            break

        if failed_end is not None and best_end + 1 < failed_end:
            low = best_end + 1
            high = failed_end - 1
            while low <= high:
                middle = (low + high) // 2
                candidate = _make_chunk(
                    schema,
                    target_table=target_table,
                    column_names=column_names[start:middle],
                    parent_detail="minimal",
                    include_relationship_hints=include_relationship_hints,
                )
                if candidate.estimated_tokens <= input_token_budget:
                    best = candidate
                    best_end = middle
                    low = middle + 1
                else:
                    high = middle - 1

        chunks.append(best)
        start = best_end
    return chunks


def _validate_chunk_plan(schema: SchemaSpec, chunks: Sequence[SchemaChunk]) -> None:
    """Comprueba que los descriptores cubren la IR una sola vez."""
    tables = index_tables(schema)
    if not chunks:
        raise ValueError("no hay chunks para fusionar.")
    seen: dict[TableIdentity, set[str]] = {}
    hint_chunk_seen: set[TableIdentity] = set()
    for chunk in chunks:
        table = tables.get(chunk.target_table)
        if table is None:
            raise ValueError(f"chunk de tabla inventada {identity_text(chunk.target_table)!r}.")
        known_columns = {column.name for column in table.columns}
        bucket = seen.setdefault(chunk.target_table, set())
        for column_name in chunk.column_names:
            if column_name not in known_columns:
                raise ValueError(
                    f"chunk contiene columna inventada "
                    f"{identity_text(chunk.target_table)}.{column_name}."
                )
            if column_name in bucket:
                raise ValueError(
                    f"chunk duplica la columna {identity_text(chunk.target_table)}.{column_name}."
                )
            bucket.add(column_name)
        if chunk.include_relationship_hints:
            if chunk.target_table in hint_chunk_seen:
                raise ValueError(
                    f"varios chunks habilitan relationship_hints para "
                    f"{identity_text(chunk.target_table)!r}."
                )
            hint_chunk_seen.add(chunk.target_table)
        elif chunk.target_table not in hint_chunk_seen:
            raise ValueError(
                f"el primer chunk de {identity_text(chunk.target_table)!r} debe habilitar hints."
            )
        if chunk.estimated_tokens != estimate_prompt_tokens(chunk.prompt):
            raise ValueError(
                f"estimated_tokens inconsistente en {identity_text(chunk.target_table)!r}."
            )

    for table in schema.tables:
        identity = table_identity(table)
        expected = {column.name for column in table.columns}
        actual = seen.get(identity, set())
        if actual != expected:
            missing = [column.name for column in table.columns if column.name not in actual]
            raise ValueError(
                f"los chunks no cubren {identity_text(identity)!r}; faltan {missing!r}."
            )


def _validate_chunk_proposal(
    schema: SchemaSpec,
    chunk: SchemaChunk,
    proposal: SemanticProposal,
) -> ProposedTable:
    """Exige una única tabla y la cobertura exacta asignada al chunk."""
    if len(proposal.tables) != 1:
        raise ValueError(
            f"el chunk de {identity_text(chunk.target_table)!r} esperaba una tabla, "
            f"no {len(proposal.tables)}."
        )
    table = proposal.tables[0]
    actual_identity = (table.schema_name, table.table_name)
    if actual_identity != chunk.target_table:
        raise ValueError(
            f"el chunk esperaba la tabla {identity_text(chunk.target_table)!r}, "
            f"pero recibió la tabla inventada {identity_text(actual_identity)!r}."
        )
    actual_names = [column.column_name for column in table.columns]
    expected_names = list(chunk.column_names)
    if len(actual_names) != len(set(actual_names)):
        raise ValueError(
            f"el chunk de {identity_text(chunk.target_table)!r} contiene columnas duplicadas."
        )
    if set(actual_names) != set(expected_names):
        missing = [name for name in expected_names if name not in actual_names]
        invented = [name for name in actual_names if name not in expected_names]
        raise ValueError(
            f"columnas inesperadas en {identity_text(chunk.target_table)!r}; "
            f"faltan {missing!r}, inventadas {invented!r}."
        )
    if not chunk.include_relationship_hints and table.relationship_hints:
        raise ValueError(
            f"el chunk secundario de {identity_text(chunk.target_table)!r} no admite "
            "relationship_hints."
        )
    validate_proposal_against_schema(proposal, schema)
    return table


def _stable_union(
    values: Iterable[EvidenceRef | UncertaintyReason],
) -> list[dict[str, Any]]:
    """Deduplica modelos preservando la primera aparición."""
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for value in values:
        dumped = value.model_dump(mode="json")
        key = json.dumps(dumped, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        if key not in seen:
            seen.add(key)
            result.append(dumped)
    return result


def _sum_optional_int(values: Iterable[int | None]) -> int | None:
    """Suma una métrica entera solo si está completa."""
    materialized = list(values)
    if any(value is None for value in materialized):
        return None
    return sum(value or 0 for value in materialized)
