"""Per-batch structural validation for generated rows (T2.13)."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from random import Random
from typing import TYPE_CHECKING, Any, TypeAlias

from synthdb.generation.context import ParentResolver, RowContext, mapping_resolver
from synthdb.generation.numeric_bounds import effective_scale, fits, representable_limit
from synthdb.generation.seeding import rng_for_row, seed_for_table
from synthdb.graph.dependency import index_tables
from synthdb.ir.plans import TablePlan
from synthdb.ir.schema import CheckSpec, ColumnSpec, SchemaSpec, TableSpec, TypeSpec
from synthdb.rules.dsl import as_bound, as_derivation
from synthdb.rules.eval import RuleEvalError, check

if TYPE_CHECKING:
    from synthdb.generation.engine import Dataset

ValidationIssue: TypeAlias = tuple[dict[str, Any], tuple[str, ...], str]
"""Rejected row, implicated columns and a readable reason."""

_SelfRefPair: TypeAlias = tuple[set[tuple[Any, ...]], set[tuple[Any, ...]]]


def _empty_parent(fk_column: str) -> dict[str, Any] | None:
    """Resolutor sin padres cuando ninguna regla de la tabla usa ``parent()``."""
    return None


def validate_batch(
    rows: list[dict[str, Any]],
    table_plan: TablePlan,
    spec: SchemaSpec,
    dataset: Dataset,
) -> tuple[list[dict[str, Any]], list[ValidationIssue]]:
    """Validate a generated batch against the IR and all compiled YAML rules.

    Uniqueness sets live in ``dataset`` so constraints span batch boundaries.
    Derivations are checked with the RNG state captured immediately before the
    derived column was generated; equality is exact by policy.
    """
    table = next(table for table in spec.tables if table.name == table_plan.table)
    compiled = dataset._compiled.get(table.name)
    unique_sets = dataset._validation_unique.setdefault(table.name, {})
    by_name = index_tables(spec)
    self_parent_values = _self_referenced_values(table, rows, dataset, by_name)

    columns_by_name = {column.name: column for column in table.columns}
    single_col_checks = [
        (
            constraint.columns_involved[0],
            columns_by_name[constraint.columns_involved[0]],
            constraint,
        )
        for constraint in table.checks
        if len(constraint.columns_involved) == 1
    ]
    raw_unique_groups = ([table.primary_key] if table.primary_key else []) + table.uniques
    unique_groups = [
        (
            tuple(raw_group),
            list(raw_group) == table.primary_key,
            unique_sets.setdefault(tuple(raw_group), set()),
        )
        for raw_group in raw_unique_groups
    ]
    fk_checks: list[
        tuple[
            tuple[str, ...],
            bool,
            str,
            tuple[str, ...],
            set[tuple[Any, ...]] | None,
            _SelfRefPair | None,
            bool,
        ]
    ] = []
    for fk in table.foreign_keys:
        parent = by_name.get(fk.ref_table)
        ref_columns = tuple(fk.ref_columns)
        if parent is None:
            fk_checks.append(
                (tuple(fk.columns), fk.match_full, fk.ref_table, ref_columns, None, None, True)
            )
        elif parent.name == table.name:
            fk_checks.append(
                (
                    tuple(fk.columns),
                    fk.match_full,
                    parent.name,
                    ref_columns,
                    None,
                    self_parent_values.get(ref_columns, (set(), set())),
                    False,
                )
            )
        else:
            fk_checks.append(
                (
                    tuple(fk.columns),
                    fk.match_full,
                    parent.name,
                    ref_columns,
                    _accepted_ref_values(dataset, parent.name, ref_columns),
                    None,
                    False,
                )
            )

    compiled_rules = compiled.compiled_rules if compiled is not None else ()
    has_rules = bool(compiled_rules) or (compiled is not None and bool(compiled.rules))
    refs = dataset._config.refs if dataset._config else {}
    first_column = table.columns[0]
    table_seed = (
        seed_for_table(dataset._config.seed if dataset._config else 0, table.name)
        if has_rules and (not compiled_rules or any(cr.uses_rng for cr in compiled_rules))
        else 0
    )
    parents_by_row = (
        dataset._parents.get(table.name)
        if (compiled is not None and (compiled.rules_use_parents or not compiled_rules))
        else None
    )
    row_numbers_by_row = (
        dataset._row_numbers.get(table.name)
        if (compiled is not None and (compiled.rules_need_row_number or not compiled_rules))
        else None
    )
    rng_states_by_row = (
        dataset._rng_states.get(table.name)
        if (compiled is not None and (compiled.rng_state_columns or not compiled_rules))
        else None
    )
    dummy_rng = Random(0)
    state_rng = Random(0)

    ok: list[dict[str, Any]] = []
    bad: list[ValidationIssue] = []

    for row in rows:
        issues: list[tuple[tuple[str, ...], str]] = []
        for column in table.columns:
            value = row.get(column.name)
            if value is None:
                if not column.nullable and not column.generated:
                    issues.append(((column.name,), "valor NULL en columna NOT NULL"))
                continue
            reason = _type_error(value, column.type)
            if reason is not None:
                issues.append(((column.name,), reason))
                continue
            reason = _type_constraint_error(value, column)
            if reason is not None:
                issues.append(((column.name,), reason))
            if column.type.kind in {"varchar", "char"} and column.type.length is not None:
                values = value if column.type.is_array else [value]
                if any(len(item) > column.type.length for item in values):
                    issues.append(
                        (
                            (column.name,),
                            f"longitud mayor que {column.type.length} para {column.type.kind}",
                        )
                    )
            for constraint in column.checks:
                reason = _bounds_error(value, column, constraint)
                if reason is not None:
                    issues.append(((column.name,), reason))

        for column_name, column, constraint in single_col_checks:
            value = row.get(column_name)
            if value is not None:
                reason = _bounds_error(value, column, constraint)
                if reason is not None:
                    issues.append(((column_name,), reason))

        if unique_groups:
            issues.extend(_unique_errors(row, unique_groups))
        if fk_checks:
            issues.extend(_foreign_key_errors(row, fk_checks))

        if has_rules and compiled is not None:
            row_id = id(row)
            resolve_parent: ParentResolver = (
                mapping_resolver(parents_by_row.get(row_id, {}))
                if parents_by_row is not None
                else _empty_parent
            )
            row_states = rng_states_by_row.get(row_id) if rng_states_by_row is not None else None
            if compiled_rules:
                for cr in compiled_rules:
                    if cr.uses_rng:
                        if (
                            cr.target_column is not None
                            and row_states is not None
                            and (state := row_states.get(cr.target_column)) is not None
                        ):
                            state_rng.setstate(state)
                            rng = state_rng
                        else:
                            row_number = (
                                row_numbers_by_row.get(row_id, 0)
                                if row_numbers_by_row is not None
                                else 0
                            )
                            rng = rng_for_row(table_seed, row_number)
                    else:
                        rng = dummy_rng
                    ctx = RowContext(
                        rng=rng,
                        column=first_column,
                        table=table.name,
                        row=row,
                        refs=refs,
                        resolve_parent=resolve_parent,
                    )
                    try:
                        valid = check(cr.rule, ctx)
                    except RuleEvalError as exc:
                        issues.append((cr.columns, f"regla {cr.rule.text!r}: {exc}"))
                    else:
                        if not valid:
                            issues.append((cr.columns, f"regla incumplida: {cr.rule.text}"))
            else:
                row_number = (
                    row_numbers_by_row.get(row_id, 0) if row_numbers_by_row is not None else 0
                )
                for rule in compiled.rules:
                    rng = rng_for_row(table_seed, row_number)
                    derivation = as_derivation(rule)
                    bound = as_bound(rule)
                    target_column = (
                        derivation.column
                        if derivation is not None
                        else bound.column
                        if bound is not None
                        else None
                    )
                    if target_column is not None and row_states is not None:
                        state = row_states.get(target_column)
                        if state is not None:
                            rng.setstate(state)
                    ctx = RowContext(
                        rng=rng,
                        column=first_column,
                        table=table.name,
                        row=row,
                        refs=refs,
                        resolve_parent=resolve_parent,
                    )
                    try:
                        valid = check(rule, ctx)
                    except RuleEvalError as exc:
                        issues.append((_rule_columns(rule, table), f"regla {rule.text!r}: {exc}"))
                    else:
                        if not valid:
                            issues.append(
                                (_rule_columns(rule, table), f"regla incumplida: {rule.text}")
                            )

        if issues:
            columns = tuple(dict.fromkeys(column for group, _ in issues for column in group))
            reason = "; ".join(message for _, message in issues)
            bad.append((row, columns, reason))
        else:
            ok.append(row)
            if unique_groups:
                _remember_unique(row, unique_groups)
    return ok, bad


def _type_error(value: Any, type_spec: TypeSpec) -> str | None:
    values = value
    if type_spec.is_array:
        if not isinstance(value, list):
            return f"se esperaba una lista para el tipo array; se recibió {type(value).__name__}"
        values = value
    else:
        values = [value]
    for element in values:
        if not _scalar_matches(element, type_spec):
            return (
                f"tipo inválido: se esperaba {type_spec.kind}"
                f"{'[]' if type_spec.is_array else ''}; se recibió {type(element).__name__}"
            )
    return None


def _scalar_matches(value: Any, type_spec: TypeSpec) -> bool:
    kind = type_spec.kind
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "numeric":
        return isinstance(value, int | float | Decimal) and not isinstance(value, bool)
    if kind in {"text", "varchar", "char", "enum"}:
        return isinstance(value, str)
    if kind == "date":
        return isinstance(value, dt.date) and not isinstance(value, dt.datetime)
    if kind == "timestamp":
        return isinstance(value, dt.datetime)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "uuid":
        return isinstance(value, uuid.UUID)
    if kind == "json":
        return value is None or isinstance(value, str | int | float | bool | list | dict)
    if kind == "bytea":
        return isinstance(value, bytes | bytearray)
    return False


def _type_constraint_error(value: Any, column: ColumnSpec) -> str | None:
    """Validate width, enum domain and numeric precision encoded by TypeSpec."""
    values = value if column.type.is_array else [value]
    for element in values:
        if column.type.kind == "integer" and column.type.bits is not None:
            low = -(2 ** (column.type.bits - 1))
            high = 2 ** (column.type.bits - 1) - 1
            if not low <= element <= high:
                return f"entero fuera del rango de {column.type.bits} bits"
        if (
            column.type.kind == "enum"
            and column.enum_values is not None
            and element not in column.enum_values
        ):
            return f"valor {element!r} fuera del enum {column.enum_values!r}"
        if (
            column.type.kind == "numeric"
            and column.type.precision is not None
            and not fits(element, column.type.precision, column.type.scale)
        ):
            scale = effective_scale(column.type.scale)
            limit = representable_limit(column.type.precision, column.type.scale)
            return (
                f"valor {element!r} no representable en NUMERIC({column.type.precision}, "
                f"{scale}): el máximo representable es ±{limit}"
            )
        if (
            column.type.kind == "timestamp"
            and column.type.with_timezone is True
            and element.tzinfo is None
        ):
            return "timestamp with time zone sin tzinfo"
    return None


def _bounds_error(value: Any, column: ColumnSpec, constraint: CheckSpec) -> str | None:
    bounds = constraint.bounds_derived
    if not constraint.ast_supported or not bounds:
        return None
    values = value if column.type.is_array else [value]
    for element in values:
        if "equals" in bounds and element != bounds["equals"]:
            return f"CHECK ({constraint.sql_text}) exige {bounds['equals']!r}"
        if "values" in bounds and element not in bounds["values"]:
            return f"CHECK ({constraint.sql_text}) admite solo {bounds['values']!r}"
        if element in bounds.get("excluded_values", []):
            return f"CHECK ({constraint.sql_text}) excluye {element!r}"
        low = bounds.get("min")
        if low is not None and (element < low or (bounds.get("min_exclusive") and element == low)):
            return f"CHECK ({constraint.sql_text}) incumple la cota mínima {low!r}"
        high = bounds.get("max")
        if high is not None and (
            element > high or (bounds.get("max_exclusive") and element == high)
        ):
            return f"CHECK ({constraint.sql_text}) incumple la cota máxima {high!r}"
    return None


def _unique_errors(
    row: dict[str, Any],
    unique_groups: list[tuple[tuple[str, ...], bool, set[tuple[Any, ...]]]],
) -> list[tuple[tuple[str, ...], str]]:
    errors: list[tuple[tuple[str, ...], str]] = []
    for group, is_pk, seen in unique_groups:
        key = tuple(_hashable(row.get(column)) for column in group)
        if not is_pk and any(value is None for value in key):
            continue
        if key in seen:
            errors.append((group, f"valor duplicado para UNIQUE/PRIMARY KEY {group}: {key!r}"))
    return errors


def _remember_unique(
    row: dict[str, Any],
    unique_groups: list[tuple[tuple[str, ...], bool, set[tuple[Any, ...]]]],
) -> None:
    for group, is_pk, seen in unique_groups:
        key = tuple(_hashable(row.get(column)) for column in group)
        if not is_pk and any(value is None for value in key):
            continue
        seen.add(key)


def _hashable(value: Any) -> Any:
    if isinstance(value, list):
        return tuple(_hashable(item) for item in value)
    if isinstance(value, dict):
        return tuple(sorted((key, _hashable(item)) for key, item in value.items()))
    return value


def _foreign_key_errors(
    row: dict[str, Any],
    fk_checks: list[
        tuple[
            tuple[str, ...],
            bool,
            str,
            tuple[str, ...],
            set[tuple[Any, ...]] | None,
            _SelfRefPair | None,
            bool,
        ]
    ],
) -> list[tuple[tuple[str, ...], str]]:
    """Comprueba cada FK contra los valores REALES de `fk.ref_columns` del padre.

    `RelationshipSpec.ref_columns` puede apuntar a cualquier PK o UNIQUE del
    padre, no necesariamente a su `primary_key` (revisión sesión E, hallazgo
    3): comparar contra `parent.primary_key` rechazaría en falso toda FK que
    referencie una UNIQUE distinta, o una PK compuesta listada en otro orden.
    """
    errors: list[tuple[tuple[str, ...], str]] = []
    for (
        fk_columns,
        match_full,
        parent_name,
        ref_columns,
        parent_values,
        self_pair,
        missing,
    ) in fk_checks:
        values = tuple(row.get(column) for column in fk_columns)
        nulls = sum(value is None for value in values)
        if nulls:
            if match_full and nulls != len(values):
                errors.append((fk_columns, "FK MATCH FULL contiene NULL parcial"))
            continue
        if missing:
            errors.append((fk_columns, f"la tabla padre {parent_name!r} no existe"))
            continue
        if self_pair is not None:
            accepted_values, batch_values = self_pair
            found = values in accepted_values or values in batch_values
        else:
            found = parent_values is not None and values in parent_values
        if not found:
            errors.append(
                (
                    fk_columns,
                    f"FK {values!r} no existe entre los valores aceptados de "
                    f"{parent_name}{list(ref_columns)!r}",
                )
            )
    return errors


def _self_referenced_values(
    table: TableSpec,
    rows: list[dict[str, Any]],
    dataset: Dataset,
    by_name: dict[str, TableSpec],
) -> dict[tuple[str, ...], _SelfRefPair]:
    """Valores de cada `ref_columns` autorreferenciado vistos hasta ahora en `table`.

    Mantiene de forma incremental el conjunto de filas ya aceptadas en
    `dataset._self_ref_value_cache` (añadiendo solo el delta desde el último
    lote en vez de reescanear toda la tabla) y lo combina sin copiarlo con el
    conjunto del lote actual `rows` —todavía sin aceptar— para que la validación
    lote a lote de `InsertLeveledPhase` escale en O(N) total.
    """
    result: dict[tuple[str, ...], _SelfRefPair] = {}
    accepted_rows = dataset.tables.get(table.name, [])
    accepted_count = len(accepted_rows)
    for fk in table.foreign_keys:
        parent = by_name.get(fk.ref_table)
        if parent is None or parent.name != table.name:
            continue
        ref_columns = tuple(fk.ref_columns)
        if ref_columns in result:
            continue
        cache_key = (table.name, ref_columns)
        cached = dataset._self_ref_value_cache.get(cache_key)
        if cached is not None and cached[0] <= accepted_count:
            prev_count, accepted_values = cached
            if prev_count < accepted_count:
                accepted_values.update(
                    tuple(existing.get(column) for column in ref_columns)
                    for existing in accepted_rows[prev_count:]
                )
                dataset._self_ref_value_cache[cache_key] = (accepted_count, accepted_values)
        else:
            accepted_values = {
                tuple(existing.get(column) for column in ref_columns) for existing in accepted_rows
            }
            dataset._self_ref_value_cache[cache_key] = (accepted_count, accepted_values)
        batch_values = {tuple(row.get(column) for column in ref_columns) for row in rows}
        result[ref_columns] = (accepted_values, batch_values)
    return result


def _accepted_ref_values(
    dataset: Dataset, table_name: str, ref_columns: tuple[str, ...]
) -> set[tuple[Any, ...]]:
    """Valores de `ref_columns` de las filas ya aceptadas de `table_name`, cacheados.

    Cuando `table_name` no es la propia tabla que se valida, el orden de fases
    garantiza que ya terminó de generarse (padre antes que hijo; dentro de una
    `DeferredPhase`, todas las tablas de la fase están completas antes de que
    arranque la validación de cualquiera de ellas), así que el conjunto se
    construye una única vez por combinación (tabla, columnas referenciadas) y
    se reutiliza para el resto de lotes del hijo.
    """
    key = (table_name, ref_columns)
    cached = dataset._ref_value_sets.get(key)
    if cached is None:
        cached = {
            tuple(row.get(column) for column in ref_columns)
            for row in dataset.tables.get(table_name, [])
        }
        dataset._ref_value_sets[key] = cached
    return cached


def _rule_columns(rule: Any, table: TableSpec) -> tuple[str, ...]:
    derivation = as_derivation(rule)
    if derivation is not None:
        return (derivation.column,)
    involved = tuple(column for column in (c.name for c in table.columns) if column in rule.text)
    return involved or ("<regla>",)
