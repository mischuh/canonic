"""Tests for manifests written in the dbt 1.12 metrics spec.

The fragments follow a manifest compiled by dbt Core 1.12: semantic models carry no measures,
and each simple metric carries its own aggregation.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from canonic.connectors.base import CandidateKind, DefinitionEntityType, DefinitionExtract
from canonic.connectors.dbt import DbtConnector
from canonic.connectors.dbt_metrics_spec import normalize_metrics_spec
from canonic.semantic.models import Additivity

if TYPE_CHECKING:
    from pathlib import Path

_FILTER = {"where_filters": [{"where_sql_template": "{{ Dimension('line__status') }} = 'done'"}]}


def _simple(
    name: str,
    agg: str,
    expr: str,
    *,
    filtered: bool = False,
    non_additive_dimension: dict[str, Any] | None = None,
    agg_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "type": "simple",
        "filter": _FILTER if filtered else None,
        "type_params": {
            "measure": None,
            "expr": expr,
            "metric_aggregation_params": {
                "semantic_model": "lines",
                "agg": agg,
                "agg_params": agg_params,
                "agg_time_dimension": "order_date",
                "non_additive_dimension": non_additive_dimension,
            },
        },
    }


def _metric(name: str, metric_type: str, **type_params: Any) -> dict[str, Any]:
    return {"name": name, "type": metric_type, "filter": None, "type_params": type_params}


def _manifest(path: Path, *metrics: dict[str, Any], columns: dict[str, Any] | None = None) -> Path:
    path.write_text(
        json.dumps(
            {
                "metadata": {
                    "dbt_schema_version": "https://schemas.getdbt.com/dbt/manifest/v12.json",
                    "dbt_version": "1.12.8",
                },
                "nodes": {
                    "model.shop.lines": {
                        "unique_id": "model.shop.lines",
                        "resource_type": "model",
                        "schema": "main",
                        "name": "lines",
                        "columns": columns or {},
                    }
                },
                "semantic_models": {
                    "semantic_model.shop.lines": {
                        "unique_id": "semantic_model.shop.lines",
                        "name": "lines",
                        "node_relation": {"schema_name": "main", "alias": "lines"},
                        "depends_on": {"nodes": ["model.shop.lines"]},
                        "defaults": {"agg_time_dimension": "order_date"},
                        "entities": [{"name": "customer", "type": "foreign", "expr": "cust_id"}],
                        "dimensions": [{"name": "order_date", "type": "time"}],
                        "measures": [],
                    }
                },
                "metrics": {
                    f"metric.shop.{m['name']}": {"unique_id": f"metric.shop.{m['name']}", **m}
                    for m in metrics
                },
            }
        )
    )
    return path


async def _extract(path: Path) -> DefinitionExtract:
    return await DbtConnector(path).extract_definitions()


def _measures(extract: DefinitionExtract) -> dict[str, tuple[str | None, Additivity | None]]:
    return {
        d.entity: (d.expr, d.additivity)
        for d in extract.definitions
        if d.entity_type == DefinitionEntityType.MEASURE
    }


def _candidates(extract: DefinitionExtract) -> dict[str, set[CandidateKind]]:
    result: dict[str, set[CandidateKind]] = {}
    for d in extract.definitions:
        if d.contract_candidate is not None:
            result.setdefault(d.entity, set()).add(d.contract_candidate.kind)
    return result


class TestSimpleMetrics:
    async def test_each_simple_metric_becomes_a_measure(self, tmp_path: Path) -> None:
        extract = await _extract(
            _manifest(
                tmp_path / "m.json",
                _simple("units", "sum", "quantity"),
                _simple("buyers", "count_distinct", "cust_id"),
                _simple(
                    "stock",
                    "sum",
                    "quantity",
                    non_additive_dimension={"name": "order_date", "window_choice": "max"},
                ),
            )
        )

        assert _measures(extract) == {
            "units": ("sum(quantity)", Additivity.ADDITIVE),
            "buyers": ("count(distinct cust_id)", Additivity.NON_ADDITIVE),
            "stock": ("sum(quantity)", Additivity.SEMI_ADDITIVE),
        }
        assert CandidateKind.DISTINCT_COUNT in _candidates(extract)["buyers"]
        assert _candidates(extract)["units"] == {CandidateKind.SINGLE}

    async def test_percentile_keeps_its_quantile(self, tmp_path: Path) -> None:
        """dbt sets the approximate flag for a plain ``percentile_type: continuous``."""
        continuous = {
            "percentile": 0.95,
            "use_discrete_percentile": False,
            "use_approximate_percentile": True,
        }
        extract = await _extract(
            _manifest(
                tmp_path / "m.json",
                _simple("p95", "percentile", "amount", agg_params=continuous),
            )
        )

        assert _measures(extract) == {
            "p95": (
                "percentile_cont(0.95) within group (order by amount)",
                Additivity.NON_ADDITIVE,
            )
        }
        assert CandidateKind.PERCENTILE in _candidates(extract)["p95"]

    async def test_filtered_metric_yields_no_measure(self, tmp_path: Path) -> None:
        extract = await _extract(
            _manifest(tmp_path / "m.json", _simple("revenue", "sum", "amount", filtered=True))
        )

        assert _measures(extract) == {}
        assert _candidates(extract) == {}


class TestComposedMetrics:
    async def test_ratio_cumulative_and_conversion(self, tmp_path: Path) -> None:
        extract = await _extract(
            _manifest(
                tmp_path / "m.json",
                _simple("units", "sum", "quantity"),
                _simple("visits", "sum", "1"),
                _metric(
                    "units_per_visit",
                    "ratio",
                    numerator={"name": "units"},
                    denominator={"name": "visits"},
                ),
                _metric(
                    "units_mtd",
                    "cumulative",
                    cumulative_type_params={"grain_to_date": "month", "metric": {"name": "units"}},
                ),
                _metric(
                    "buy_rate",
                    "conversion",
                    conversion_type_params={
                        "entity": "customer",
                        "base_metric": {"name": "visits"},
                        "conversion_metric": {"name": "units"},
                    },
                ),
            )
        )

        candidates = _candidates(extract)
        assert candidates["units_per_visit"] == {CandidateKind.RATIO}
        assert candidates["units_mtd"] == {CandidateKind.CUMULATIVE}
        assert candidates["buy_rate"] == {CandidateKind.CONVERSION}

    async def test_metrics_on_a_filtered_input_are_skipped(self, tmp_path: Path) -> None:
        extract = await _extract(
            _manifest(
                tmp_path / "m.json",
                _simple("revenue", "sum", "amount", filtered=True),
                _simple("visits", "sum", "1"),
                _metric(
                    "revenue_per_visit",
                    "ratio",
                    numerator={"name": "revenue"},
                    denominator={"name": "visits"},
                ),
                _metric(
                    "double_revenue", "derived", expr="revenue * 2", metrics=[{"name": "revenue"}]
                ),
                _metric(
                    "revenue_mtd",
                    "cumulative",
                    cumulative_type_params={"metric": {"name": "revenue"}},
                ),
                _metric(
                    "revenue_rate",
                    "conversion",
                    conversion_type_params={
                        "entity": "customer",
                        "base_metric": {"name": "visits"},
                        "conversion_metric": {"name": "revenue"},
                    },
                ),
            )
        )

        assert set(_candidates(extract)) == {"visits"}


class TestRelationSchema:
    async def test_untyped_column_annotations_are_not_a_schema(self, tmp_path: Path) -> None:
        extract = await _extract(
            _manifest(
                tmp_path / "m.json",
                _simple("units", "sum", "quantity"),
                columns={"order_date": {}, "cust_id": {}},
            )
        )

        assert extract.relations == []

    async def test_typed_columns_are_kept(self, tmp_path: Path) -> None:
        extract = await _extract(
            _manifest(
                tmp_path / "m.json",
                _simple("units", "sum", "quantity"),
                columns={"order_date": {"data_type": "date"}},
            )
        )

        assert [c.type for c in extract.relations[0].columns] == ["date"]


def test_older_spec_is_left_unchanged() -> None:
    semantic_models = [{"name": "lines", "measures": [{"name": "units", "agg": "sum"}]}]
    metrics = {"metric.shop.units": _metric("units", "simple", measure={"name": "units"})}

    assert normalize_metrics_spec(semantic_models, metrics) == (semantic_models, metrics)
