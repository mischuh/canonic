"""Joins between dbt semantic models that share an entity."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from canonic.connectors.base import DefinitionEntityType, DefinitionEvidence
from canonic.connectors.dbt import DbtConnector
from canonic.semantic.models import Relationship

if TYPE_CHECKING:
    from pathlib import Path

Entity = tuple[str, str, str]


async def _joins(
    path: Path, models: dict[str, list[Entity]], *, relations: dict[str, str] | None = None
) -> list[DefinitionEvidence]:
    """JOIN evidence for semantic models given as ``name -> [(entity, type, expr)]``."""
    relations = relations or {}
    path.write_text(
        json.dumps(
            {
                "metadata": {
                    "dbt_schema_version": "https://schemas.getdbt.com/dbt/manifest/v12.json"
                },
                "semantic_models": {
                    name: {
                        "unique_id": f"semantic_model.shop.{name}",
                        "name": name,
                        "node_relation": {
                            "schema_name": "main",
                            "alias": relations.get(name, name),
                        },
                        "entities": [
                            {"name": entity, "type": kind, "expr": expr}
                            for entity, kind, expr in entities
                        ],
                    }
                    for name, entities in models.items()
                },
            }
        )
    )
    extract = await DbtConnector(path).extract_definitions()
    return [d for d in extract.definitions if d.entity_type == DefinitionEntityType.JOIN]


_ORDERS: list[Entity] = [("customer", "foreign", "customer_id")]


@pytest.mark.parametrize("key_type", ["primary", "unique"])
async def test_foreign_entity_joins_the_key_of_the_same_name(tmp_path: Path, key_type: str) -> None:
    (join,) = await _joins(
        tmp_path / "m.json", {"orders": _ORDERS, "customers": [("customer", key_type, "id")]}
    )

    (spec,) = join.joins
    assert spec.on == "orders.customer_id = customers.id"
    assert spec.relationship == Relationship.MANY_TO_ONE
    assert join.references == ["main.orders", "main.customers"]


async def test_every_relation_with_the_key_gets_its_own_join(tmp_path: Path) -> None:
    joins = await _joins(
        tmp_path / "m.json",
        {
            "orders": _ORDERS,
            "customers": [("customer", "primary", "id")],
            "loyalty": [("customer", "primary", "customer_id")],
        },
    )

    assert {j.joins[0].on for j in joins} == {
        "orders.customer_id = customers.id",
        "orders.customer_id = loyalty.customer_id",
    }


@pytest.mark.parametrize(
    ("models", "relations"),
    [
        pytest.param({"orders": _ORDERS}, {}, id="no counterpart"),
        pytest.param(
            {"orders": _ORDERS, "tiers": [("customer", "natural", "customer_id")]},
            {},
            id="natural key repeats per validity period",
        ),
        pytest.param(
            {"orders": _ORDERS, "customers": [("customer", "primary", "lower(id)")]},
            {},
            id="key is an expression",
        ),
        pytest.param(
            {
                "orders": [("customer", "foreign", "lower(customer_id)")],
                "customers": [("customer", "primary", "id")],
            },
            {},
            id="foreign side is an expression",
        ),
        pytest.param(
            {
                "orders": _ORDERS,
                "customers": [("customer", "primary", "id")],
                "customers_by_mail": [("customer", "unique", "email")],
            },
            {"customers_by_mail": "customers"},
            id="two different keys on one relation",
        ),
        pytest.param(
            {"orders": _ORDERS, "order_facts": [("customer", "unique", "customer_id")]},
            {"order_facts": "orders"},
            id="only on the same relation",
        ),
    ],
)
async def test_an_entity_without_a_usable_key_states_no_predicate(
    tmp_path: Path, models: dict[str, list[Entity]], relations: dict[str, str]
) -> None:
    (join,) = await _joins(tmp_path / "m.json", models, relations=relations)

    assert join.joins[0].on is None
