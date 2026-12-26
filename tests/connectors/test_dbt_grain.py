"""The grain a dbt semantic model's entities declare."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from canonic.connectors.base import DefinitionEntityType
from canonic.connectors.dbt import DbtConnector

if TYPE_CHECKING:
    from pathlib import Path


def _validity(name: str, expr: str | None, *, start: bool) -> dict[str, Any]:
    params = {"is_start": start, "is_end": not start}
    return {
        "name": name,
        "type": "time",
        "expr": expr,
        "type_params": {"time_granularity": "day", "validity_params": params},
    }


def _entity(name: str, kind: str, expr: str) -> dict[str, Any]:
    return {"name": name, "type": kind, "expr": expr}


_NATURAL = _entity("sales_person", "natural", "sales_person_id")
_START = _validity("tier_start", "start_date", start=True)
_END = _validity("tier_end", "end_date", start=False)


@pytest.mark.parametrize(
    ("entities", "dimensions", "grain"),
    [
        pytest.param(
            [_NATURAL], [_END, _START], ["sales_person_id", "start_date"], id="natural plus start"
        ),
        pytest.param(
            [_NATURAL],
            [_validity("valid_from", None, start=True)],
            ["sales_person_id", "valid_from"],
            id="start without expr",
        ),
        pytest.param(
            [_NATURAL, _entity("tier_row", "primary", "row_id")],
            [_START, _END],
            ["row_id"],
            id="primary key wins over natural",
        ),
        pytest.param(
            [_NATURAL],
            [_END, {"name": "tier", "type": "categorical", "type_params": None}],
            [],
            id="natural without start stays open",
        ),
        pytest.param([_entity("order", "foreign", "order_id")], [], [], id="no key"),
    ],
)
async def test_entity_grain(
    tmp_path: Path,
    entities: list[dict[str, Any]],
    dimensions: list[dict[str, Any]],
    grain: list[str],
) -> None:
    path = tmp_path / "m.json"
    path.write_text(
        json.dumps(
            {
                "metadata": {
                    "dbt_schema_version": "https://schemas.getdbt.com/dbt/manifest/v12.json"
                },
                "semantic_models": {
                    "semantic_model.shop.tiers": {
                        "name": "tiers",
                        "node_relation": {"schema_name": "main", "alias": "tiers"},
                        "entities": entities,
                        "dimensions": dimensions,
                    }
                },
            }
        )
    )
    extract = await DbtConnector(path).extract_definitions()

    (entity,) = [d for d in extract.definitions if d.entity_type == DefinitionEntityType.ENTITY]
    assert entity.grain == grain
