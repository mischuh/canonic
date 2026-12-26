"""Compiler tests for counting and summing rows a join has multiplied.

``count(*)`` reads no column, so its deduplicating subquery has nothing of its own to select.
The SQL is executed on DuckDB and SQLite so the numbers are pinned and not only the text.
"""

from __future__ import annotations

import sqlite3
from typing import Any

import duckdb
import pytest
import sqlglot

from canonic import exc
from canonic.compiler import SemanticQuery, compile
from canonic.compiler.dialect import DIALECT_ADAPTERS
from canonic.contracts.models import CanonicalRef, MetricBinding
from canonic.contracts.resolver import ContractResolver
from canonic.semantic.models import (
    Column,
    Dimension,
    Join,
    Measure,
    Relationship,
    SemanticSource,
)

_METRICS = {
    "order_count": "count(*)",
    "total_amount": "sum(amount)",
    "largest_amount": "max(amount)",
}

# Orders 1 and 2 hold the same amount, and order 1 has two items with the same sku.
_STATEMENTS = [
    "CREATE TABLE orders (order_id INTEGER, amount INTEGER)",
    "CREATE TABLE items (item_id INTEGER, order_id INTEGER, sku TEXT)",
    "INSERT INTO orders VALUES (1, 5), (2, 5), (3, 7)",
    "INSERT INTO items VALUES (1, 1, 'a'), (2, 1, 'a'), (3, 2, 'a'), (4, 3, 'b')",
]


def _sources(grain: list[str]) -> list[SemanticSource]:
    orders = SemanticSource(
        name="orders",
        connection="warehouse",
        table="orders",
        grain=grain,
        columns=[
            Column(name="order_id", type="int", nullable=False),
            Column(name="amount", type="int", nullable=False),
        ],
        measures=[Measure(name=name, expr=expr) for name, expr in _METRICS.items()],
        joins=[
            Join(
                to="items",
                on="orders.order_id = items.order_id",
                relationship=Relationship.ONE_TO_MANY,
            )
        ],
    )
    items = SemanticSource(
        name="items",
        connection="warehouse",
        table="items",
        grain=["item_id"],
        columns=[
            Column(name="item_id", type="int", nullable=False),
            Column(name="order_id", type="int", nullable=False),
            Column(name="sku", type="string", nullable=False),
        ],
        dimensions=[Dimension(name="sku", column="sku")],
    )
    return [orders, items]


def _sql(
    metrics: list[str],
    dialect: str = "duckdb",
    grain: tuple[str, ...] = ("order_id",),
    **query: Any,
) -> str:
    bindings = [
        MetricBinding(metric=name, canonical=CanonicalRef(source="orders", measure=name))
        for name in _METRICS
    ]
    return compile(
        SemanticQuery(metrics=metrics, **query),
        ContractResolver(bindings=bindings, guardrails=[]),
        _sources(list(grain)),
        connection_dialects={"warehouse": dialect},
    ).sql


def _run_duckdb(sql: str) -> list[tuple[Any, ...]]:
    conn = duckdb.connect()
    for statement in _STATEMENTS:
        conn.execute(statement)
    return conn.execute(sql).fetchall()


def _run_sqlite(sql: str) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(":memory:")
    for statement in _STATEMENTS:
        conn.execute(statement)
    return conn.execute(sql).fetchall()


_ENGINES = [("duckdb", _run_duckdb), ("sqlite", _run_sqlite)]


@pytest.mark.parametrize(("dialect", "run"), _ENGINES)
def test_count_star_counts_each_row_once_without_dimensions(dialect, run) -> None:
    assert run(_sql(["order_count"], dialect, filters=["sku = 'a'"])) == [(2,)]


@pytest.mark.parametrize(("dialect", "run"), _ENGINES)
def test_count_star_is_zero_when_no_row_matches(dialect, run) -> None:
    assert run(_sql(["order_count"], dialect, filters=["sku = 'none'"])) == [(0,)]


@pytest.mark.parametrize(("dialect", "run"), _ENGINES)
def test_count_star_groups_by_the_fanning_dimension(dialect, run) -> None:
    rows = run(_sql(["order_count"], dialect, dimensions=["sku"]))
    assert dict(rows) == {"a": 2, "b": 1}


@pytest.mark.parametrize(("dialect", "run"), _ENGINES)
def test_count_star_next_to_a_measure_that_reads_a_column(dialect, run) -> None:
    sql = _sql(["order_count", "total_amount"], dialect, filters=["sku = 'a'"])
    assert run(sql) == [(2, 10)]


@pytest.mark.parametrize("dialect", sorted(DIALECT_ADAPTERS))
def test_count_star_never_emits_an_empty_select_list(dialect) -> None:
    sql = _sql(["order_count"], dialect, filters=["sku = 'a'"])
    parsed = sqlglot.parse_one(sql, dialect=dialect)
    selects = list(parsed.find_all(sqlglot.exp.Select))
    assert len(selects) >= 2
    assert all(select.expressions for select in selects)


@pytest.mark.parametrize("metric", ["order_count", "total_amount"])
def test_fanout_over_a_source_without_a_grain_is_refused(metric) -> None:
    """A plain DISTINCT would merge orders 1 and 2, which hold the same amount."""
    with pytest.raises(exc.FanoutUnsafe, match="declares no grain"):
        _sql([metric], grain=(), filters=["sku = 'a'"])


def test_a_source_without_a_grain_still_answers_when_nothing_fans_out() -> None:
    assert _run_duckdb(_sql(["order_count", "total_amount"], grain=())) == [(3, 17)]


def test_max_needs_no_grain_under_a_fanout() -> None:
    assert _run_duckdb(_sql(["largest_amount"], grain=(), filters=["sku = 'a'"])) == [(5,)]
