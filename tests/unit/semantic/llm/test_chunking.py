from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

import synthdb.semantic.llm.chunking as chunking_module
from synthdb.constraints.check_interp import interpret_checks
from synthdb.ir.hashing import schema_hash
from synthdb.ir.schema import (
    ColumnSpec,
    RelationshipSpec,
    SchemaSpec,
    TableSpec,
    TypeSpec,
)
from synthdb.parsing.ddl import parse_ddl
from synthdb.semantic.llm.chunking import (
    PromptBudgetExceeded,
    SchemaAnalysisResult,
    SchemaChunk,
    analyze_schema,
    chunk_schema,
    estimate_prompt_tokens,
    merge_chunk_proposals,
)
from synthdb.semantic.llm.contract import SemanticProposal
from synthdb.semantic.llm.prompts import SCHEMA_CONTEXT_MARKER, build_prompt
from synthdb.semantic.llm.provider import ProviderResponse

_SCHEMAS_DIR = Path(__file__).resolve().parents[3] / "schemas"


def _with_hash(schema: SchemaSpec) -> SchemaSpec:
    schema.hash = schema_hash(schema)
    return schema


def _context(chunk: SchemaChunk) -> dict[str, Any]:
    return json.loads(chunk.prompt.split(SCHEMA_CONTEXT_MARKER, maxsplit=1)[1])


def _table(schema: SchemaSpec, identity: tuple[str | None, str]) -> TableSpec:
    return next(table for table in schema.tables if (table.schema_, table.name) == identity)


def _proposal_for_chunk(
    schema: SchemaSpec,
    chunk: SchemaChunk,
    *,
    table_name: str | None = None,
    column_names: tuple[str, ...] | None = None,
) -> SemanticProposal:
    schema_name, expected_table_name = chunk.target_table
    actual_table_name = table_name or expected_table_name
    names = column_names or chunk.column_names
    return SemanticProposal.model_validate(
        {
            "version": "semantic-proposal/1",
            "schema_hash": schema.hash,
            "tables": [
                {
                    "schema_name": schema_name,
                    "table_name": actual_table_name,
                    "entity": f"entidad {actual_table_name}",
                    "confidence": 0.8,
                    "evidence": [
                        {
                            "kind": "table_name",
                            "schema_name": schema_name,
                            "table_name": actual_table_name,
                        }
                    ],
                    "uncertainties": [],
                    "columns": [
                        {
                            "schema_name": schema_name,
                            "table_name": actual_table_name,
                            "column_name": name,
                            "semantic_role": f"rol_{name}",
                            "generator": None,
                            "confidence": 0.7,
                            "evidence": [
                                {
                                    "kind": "column_name",
                                    "schema_name": schema_name,
                                    "table_name": actual_table_name,
                                    "column_name": name,
                                }
                            ],
                            "uncertainties": [],
                            "rules": [],
                        }
                        for name in names
                    ],
                    "relationship_hints": [],
                }
            ],
        }
    )


def _single_column_costs(schema: SchemaSpec) -> list[int]:
    return [
        max(
            estimate_prompt_tokens(
                build_prompt(
                    schema,
                    target_table=(table.schema_, table.name),
                    column_names=(column.name,),
                    parent_detail="minimal",
                    include_relationship_hints=include_hints,
                )
            )
            for include_hints in (True, False)
        )
        for table in schema.tables
        for column in table.columns
    ]


def test_ecommerce_is_chunked_and_merged_without_loss_or_duplicates() -> None:
    sql = (_SCHEMAS_DIR / "ecommerce.sql").read_text(encoding="utf-8")
    schema = _with_hash(interpret_checks(parse_ddl(sql)))
    budget = max(_single_column_costs(schema))
    full_costs = [
        estimate_prompt_tokens(build_prompt(schema, target_table=(table.schema_, table.name)))
        for table in schema.tables
    ]
    assert max(full_costs) > budget

    chunks = chunk_schema(schema, input_token_budget=budget)
    proposals = [_proposal_for_chunk(schema, chunk) for chunk in chunks]
    merged = merge_chunk_proposals(schema, chunks, proposals)

    assert len(chunks) > len(schema.tables)
    assert all(chunk.estimated_tokens <= budget for chunk in chunks)
    assert [(table.schema_name, table.table_name) for table in merged.tables] == [
        (table.schema_, table.name) for table in schema.tables
    ]
    for structural, proposal in zip(schema.tables, merged.tables, strict=True):
        assert [column.column_name for column in proposal.columns] == [
            column.name for column in structural.columns
        ]


def test_direct_parent_summary_does_not_expand_to_grandparents() -> None:
    grandparent = TableSpec(
        name="grandparents",
        columns=[ColumnSpec(name="id", type=TypeSpec(kind="integer"), nullable=False)],
        primary_key=["id"],
    )
    parent = TableSpec(
        name="parents",
        columns=[
            ColumnSpec(name="id", type=TypeSpec(kind="integer"), nullable=False),
            ColumnSpec(name="grandparent_id", type=TypeSpec(kind="integer"), nullable=False),
        ],
        primary_key=["id"],
        foreign_keys=[
            RelationshipSpec(
                columns=["grandparent_id"],
                ref_table="grandparents",
                ref_columns=["id"],
                nullable=False,
            )
        ],
    )
    child = TableSpec(
        name="children",
        columns=[
            ColumnSpec(name="id", type=TypeSpec(kind="integer"), nullable=False),
            ColumnSpec(name="parent_id", type=TypeSpec(kind="integer"), nullable=False),
        ],
        foreign_keys=[
            RelationshipSpec(
                columns=["parent_id"],
                ref_table="parents",
                ref_columns=["id"],
                nullable=False,
            )
        ],
    )
    schema = _with_hash(SchemaSpec(dialect="postgres", tables=[grandparent, parent, child]))

    prompt = build_prompt(schema, target_table=(None, "children"))
    context = json.loads(prompt.split(SCHEMA_CONTEXT_MARKER, maxsplit=1)[1])

    assert [item["identity"]["table_name"] for item in context["direct_parents"]] == ["parents"]
    assert "foreign_keys" not in context["direct_parents"][0]
    assert "grandparents" not in json.dumps(context["direct_parents"])


def test_cycles_terminate_with_one_direct_parent_per_target() -> None:
    table_a = TableSpec(
        name="a",
        columns=[
            ColumnSpec(name="id", type=TypeSpec(kind="integer"), nullable=False),
            ColumnSpec(name="b_id", type=TypeSpec(kind="integer"), nullable=False),
        ],
        foreign_keys=[
            RelationshipSpec(columns=["b_id"], ref_table="b", ref_columns=["id"], nullable=False)
        ],
    )
    table_b = TableSpec(
        name="b",
        columns=[
            ColumnSpec(name="id", type=TypeSpec(kind="integer"), nullable=False),
            ColumnSpec(name="a_id", type=TypeSpec(kind="integer"), nullable=False),
        ],
        foreign_keys=[
            RelationshipSpec(columns=["a_id"], ref_table="a", ref_columns=["id"], nullable=False)
        ],
    )
    schema = _with_hash(SchemaSpec(dialect="postgres", tables=[table_a, table_b]))

    chunks = chunk_schema(schema, input_token_budget=1_000_000)

    assert len(chunks) == 2
    assert [_context(chunk)["direct_parents"][0]["identity"]["table_name"] for chunk in chunks] == [
        "b",
        "a",
    ]


def test_homonymous_parents_and_composite_fk_keep_qualified_identity_and_order() -> None:
    parents = [
        TableSpec(
            schema=schema_name,
            name="accounts",
            columns=[
                ColumnSpec(name="tenant_id", type=TypeSpec(kind="integer"), nullable=False),
                ColumnSpec(name="account_id", type=TypeSpec(kind="integer"), nullable=False),
            ],
            primary_key=["tenant_id", "account_id"],
        )
        for schema_name in ("a", "b")
    ]
    orders = TableSpec(
        schema="b",
        name="orders",
        columns=[
            ColumnSpec(name="tenant_id", type=TypeSpec(kind="integer"), nullable=False),
            ColumnSpec(name="account_id", type=TypeSpec(kind="integer"), nullable=False),
        ],
        foreign_keys=[
            RelationshipSpec(
                columns=["tenant_id", "account_id"],
                ref_table="b.accounts",
                ref_columns=["tenant_id", "account_id"],
                nullable=False,
            )
        ],
    )
    schema = _with_hash(SchemaSpec(dialect="postgres", tables=[*parents, orders]))

    prompt = build_prompt(schema, target_table=("b", "orders"))
    context = json.loads(prompt.split(SCHEMA_CONTEXT_MARKER, maxsplit=1)[1])
    relationship = context["target"]["table"]["foreign_keys"][0]

    assert context["direct_parents"][0]["identity"] == {
        "schema_name": "b",
        "table_name": "accounts",
    }
    assert relationship["parent_identity"] == {
        "schema_name": "b",
        "table_name": "accounts",
    }
    assert relationship["columns"] == ["tenant_id", "account_id"]
    assert relationship["ref_columns"] == ["tenant_id", "account_id"]


def test_parent_optional_details_are_removed_before_target_is_split() -> None:
    parent_comment = "PARENT_OPTIONAL_" + "p" * 8_000
    target_comment = "TARGET_REQUIRED_COMMENT"
    parent = TableSpec(
        name="parent",
        comment=parent_comment,
        columns=[ColumnSpec(name="id", type=TypeSpec(kind="integer"), nullable=False)],
        primary_key=["id"],
    )
    target = TableSpec(
        name="target",
        comment=target_comment,
        columns=[ColumnSpec(name="parent_id", type=TypeSpec(kind="integer"), nullable=False)],
        foreign_keys=[
            RelationshipSpec(
                columns=["parent_id"],
                ref_table="parent",
                ref_columns=["id"],
                nullable=False,
            )
        ],
    )
    schema = _with_hash(SchemaSpec(dialect="postgres", tables=[parent, target]))
    full = build_prompt(schema, target_table=(None, "target"), parent_detail="full")
    minimal = build_prompt(schema, target_table=(None, "target"), parent_detail="minimal")
    parent_as_target = build_prompt(schema, target_table=(None, "parent"))
    budget = max(estimate_prompt_tokens(minimal), estimate_prompt_tokens(parent_as_target))
    assert estimate_prompt_tokens(full) > budget

    target_chunk = next(
        chunk
        for chunk in chunk_schema(schema, input_token_budget=budget)
        if chunk.target_table == (None, "target")
    )

    assert target_chunk.parent_detail == "minimal"
    assert target_chunk.column_names == ("parent_id",)
    assert parent_comment not in target_chunk.prompt
    assert target_comment in target_chunk.prompt


def test_large_target_splits_by_whole_columns_without_truncating_comments() -> None:
    comments = [f"FULL_COMMENT_{index}_" + chr(97 + index) * 1_500 for index in range(5)]
    table = TableSpec(
        name="large",
        columns=[
            ColumnSpec(
                name=f"c{index}",
                type=TypeSpec(kind="text"),
                nullable=True,
                comment=comment,
            )
            for index, comment in enumerate(comments)
        ],
    )
    schema = _with_hash(SchemaSpec(dialect="postgres", tables=[table]))
    budget = max(_single_column_costs(schema))

    chunks = chunk_schema(schema, input_token_budget=budget)

    assert len(chunks) > 1
    assert [name for chunk in chunks for name in chunk.column_names] == [
        column.name for column in table.columns
    ]
    assert all(chunk.estimated_tokens <= budget for chunk in chunks)
    for comment in comments:
        assert sum(comment in chunk.prompt for chunk in chunks) == 1


def test_single_column_that_cannot_fit_is_rejected_without_truncation() -> None:
    full_comment = "UNTRUNCATED_" + "x" * 20_000
    schema = _with_hash(
        SchemaSpec(
            dialect="postgres",
            tables=[
                TableSpec(
                    name="big",
                    columns=[
                        ColumnSpec(
                            name="c0",
                            type=TypeSpec(kind="text"),
                            nullable=True,
                            comment=full_comment,
                        )
                    ],
                )
            ],
        )
    )
    required = _single_column_costs(schema)[0]

    with pytest.raises(PromptBudgetExceeded, match=r"big\.c0"):
        chunk_schema(schema, input_token_budget=required - 1)


def test_wide_table_does_not_serialize_every_growing_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = TableSpec(
        name="wide",
        columns=[
            ColumnSpec(name=f"c{index}", type=TypeSpec(kind="text"), nullable=True)
            for index in range(300)
        ],
    )
    schema = _with_hash(SchemaSpec(dialect="postgres", tables=[table]))
    budget = max(
        estimate_prompt_tokens(
            build_prompt(
                schema,
                target_table=(None, "wide"),
                column_names=tuple(column.name for column in table.columns[:-1]),
                parent_detail="minimal",
                include_relationship_hints=include_hints,
            )
        )
        for include_hints in (True, False)
    )
    real_build_prompt = chunking_module.build_prompt
    calls = 0

    def counted_build_prompt(*args: Any, **kwargs: Any) -> str:
        nonlocal calls
        calls += 1
        return real_build_prompt(*args, **kwargs)

    monkeypatch.setattr(chunking_module, "build_prompt", counted_build_prompt)

    chunks = chunk_schema(schema, input_token_budget=budget)

    assert len(chunks) == 2
    assert calls < 30


def test_chunking_rejects_empty_schema_and_nonpositive_budget() -> None:
    empty = _with_hash(SchemaSpec(dialect="postgres", tables=[]))

    with pytest.raises(ValueError, match="no contiene tablas"):
        chunk_schema(empty, input_token_budget=100)
    with pytest.raises(ValueError, match="entero positivo"):
        chunk_schema(empty, input_token_budget=0)


@pytest.mark.parametrize("invented", ["table", "column"])
def test_merge_rejects_invented_tables_and_columns(invented: str) -> None:
    schema = _with_hash(
        SchemaSpec(
            dialect="postgres",
            tables=[
                TableSpec(
                    name="known",
                    columns=[
                        ColumnSpec(name="known_col", type=TypeSpec(kind="text"), nullable=True)
                    ],
                )
            ],
        )
    )
    chunk = chunk_schema(schema, input_token_budget=1_000_000)[0]
    proposal = (
        _proposal_for_chunk(schema, chunk, table_name="invented")
        if invented == "table"
        else _proposal_for_chunk(schema, chunk, column_names=("invented_col",))
    )

    with pytest.raises(ValueError, match="inventad|esperad|columna|tabla"):
        merge_chunk_proposals(schema, [chunk], [proposal])


def test_merge_rejects_duplicate_column_across_parts() -> None:
    comments = ["a" * 2_000, "b" * 2_000]
    schema = _with_hash(
        SchemaSpec(
            dialect="postgres",
            tables=[
                TableSpec(
                    name="split",
                    columns=[
                        ColumnSpec(
                            name=f"c{index}",
                            type=TypeSpec(kind="text"),
                            nullable=True,
                            comment=comment,
                        )
                        for index, comment in enumerate(comments)
                    ],
                )
            ],
        )
    )
    chunks = chunk_schema(schema, input_token_budget=max(_single_column_costs(schema)))
    assert len(chunks) == 2
    proposals = [
        _proposal_for_chunk(schema, chunks[0]),
        _proposal_for_chunk(schema, chunks[1], column_names=chunks[0].column_names),
    ]

    with pytest.raises(ValueError, match="columna|duplicada"):
        merge_chunk_proposals(schema, chunks, proposals)


@dataclass
class _QueueProvider:
    outcomes: list[ProviderResponse]
    calls: int = 0

    def __post_init__(self) -> None:
        self.schemas: list[dict[str, Any]] = []

    @property
    def fingerprint(self) -> str:
        return "fake:schema:no-network"

    def analyze(
        self,
        prompt: str,
        response_schema: dict[str, Any],
        *,
        temperature: float,
        max_tokens: int,
        seed: int | None,
    ) -> ProviderResponse:
        del prompt, temperature, max_tokens, seed
        self.schemas.append(response_schema)
        outcome = self.outcomes[self.calls]
        self.calls += 1
        return outcome


def test_analyze_schema_uses_contract_retry_and_returns_raw_metrics_without_network() -> None:
    schema = _with_hash(
        SchemaSpec(
            dialect="postgres",
            tables=[
                TableSpec(
                    name="items",
                    columns=[ColumnSpec(name="name", type=TypeSpec(kind="text"), nullable=True)],
                )
            ],
        )
    )
    chunk = chunk_schema(schema, input_token_budget=1_000_000)[0]
    valid = _proposal_for_chunk(schema, chunk).model_dump_json()
    provider = _QueueProvider(
        [
            ProviderResponse(raw_content="```json\n{}\n```"),
            ProviderResponse(
                raw_content=valid,
                input_tokens=11,
                output_tokens=7,
                latency_ms=3.0,
            ),
        ]
    )

    result = analyze_schema(
        schema,
        provider,
        input_token_budget=1_000_000,
        max_output_tokens=512,
        temperature=0.0,
        seed=5,
    )

    assert isinstance(result, SchemaAnalysisResult)
    assert provider.calls == 2
    assert result.proposal.tables[0].columns[0].column_name == "name"
    assert result.responses[0].raw_content == valid
    assert result.input_tokens == 11
    assert result.output_tokens == 7
    assert result.latency_ms == 3.0
    assert provider.schemas == [
        SemanticProposal.model_json_schema(),
        SemanticProposal.model_json_schema(),
    ]
