"""Tests for the dbt manifest connector (SPEC-E3 §4, S1 AC1/AC2)."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path

from canonic.connectors.base import (
    AcquisitionTier,
    CandidateInput,
    CandidateKind,
    Capability,
    ContractCandidate,
    DefinitionEntityType,
    DefinitionEvidence,
    DefinitionExtract,
    RelationSchema,
    ReviewFlag,
)
from canonic.connectors.dbt import DbtConnector, _normalize_type
from canonic.exc import ConnectionError, UnsupportedSourceVersionError
from canonic.ingestion.models import EvidenceKind
from canonic.ingestion.source import evidence_from_definitions
from canonic.semantic.models import Additivity, Relationship


class TestCapabilities:
    def test_declares_extract_definitions(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        caps = connector.capabilities()
        assert Capability.EXTRACT_DEFINITIONS in caps

    def test_does_not_declare_introspect_schema(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        assert Capability.INTROSPECT_SCHEMA not in connector.capabilities()


class TestTestConnection:
    async def test_ok_with_valid_manifest(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        health = await connector.test_connection()
        assert health.status == "ok"
        assert health.message is not None
        assert "1.7.0" in health.message
        assert "v11" in health.message

    async def test_error_on_missing_file(self, tmp_path: Path) -> None:
        connector = DbtConnector(tmp_path / "missing.json")
        health = await connector.test_connection()
        assert health.status == "error"
        assert "not found" in (health.message or "")

    async def test_error_on_invalid_json(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.json"
        bad.write_text("not json")
        connector = DbtConnector(bad)
        health = await connector.test_connection()
        assert health.status == "error"


def _write_manifest(path: Path, schema_version: str, *, dbt_version: str = "1.5.0") -> Path:
    """Write a minimal manifest pinned to a given schema version (e.g. ``v9``)."""
    import json

    path.write_text(
        json.dumps(
            {
                "metadata": {
                    "dbt_schema_version": (
                        f"https://schemas.getdbt.com/dbt/manifest/{schema_version}.json"
                    ),
                    "dbt_version": dbt_version,
                },
                "nodes": {},
            }
        )
    )
    return path


class TestVersionPinning:
    """SPEC-E3 §6, S5 — out-of-range manifest fails loudly, ingests nothing (AC1)."""

    async def test_connection_error_on_below_floor_manifest(self, tmp_path: Path) -> None:
        manifest = _write_manifest(tmp_path / "old.json", "v9")
        connector = DbtConnector(manifest)
        health = await connector.test_connection()
        assert health.status == "error"
        assert "v9" in (health.message or "")
        assert "v10" in (health.message or "")

    async def test_extract_raises_on_below_floor_manifest(self, tmp_path: Path) -> None:
        manifest = _write_manifest(tmp_path / "old.json", "v9")
        connector = DbtConnector(manifest)
        with pytest.raises(UnsupportedSourceVersionError) as excinfo:
            await connector.extract_definitions()
        exc = excinfo.value
        assert exc.detected == "v9"
        assert "v10" in exc.supported
        assert exc.exit_code == 13
        assert isinstance(exc, ConnectionError)

    async def test_unknown_schema_version_is_rejected(self, tmp_path: Path) -> None:
        import json

        manifest = tmp_path / "no_version.json"
        manifest.write_text(json.dumps({"metadata": {"dbt_version": "1.5.0"}, "nodes": {}}))
        connector = DbtConnector(manifest)
        with pytest.raises(UnsupportedSourceVersionError):
            await connector.extract_definitions()

    async def test_supported_manifest_extracts(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        assert isinstance(result, DefinitionExtract)


class TestTypeMapping:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("bigint", "int"),
            ("integer", "int"),
            ("numeric", "decimal"),
            ("double precision", "float"),
            ("boolean", "bool"),
            ("text", "string"),
            ("varchar", "string"),
            ("date", "date"),
            ("timestamp", "timestamp"),
            ("timestamptz", "timestamp"),
            ("jsonb", "json"),
            ("variant", "json"),
            ("numeric(12,2)", "decimal"),
            ("varchar(255)", "string"),
        ],
    )
    def test_known_types(self, raw: str, expected: str) -> None:
        assert _normalize_type(raw, "analytics.t", "c") == expected

    def test_unmapped_type_falls_back_to_json_with_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            result = _normalize_type("geometry", "analytics.t", "geom")
        assert result == "json"
        assert "geometry" in caplog.text

    def test_missing_type_falls_back_to_json_with_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            result = _normalize_type(None, "analytics.t", "col")
        assert result == "json"
        assert "missing" in caplog.text.lower()


class TestExtractDefinitions:
    async def test_returns_definition_extract(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        assert isinstance(result, DefinitionExtract)

    async def test_ac1_models_yield_relation_schema_at_modeling_tier(
        self, dbt_manifest_path: Path
    ) -> None:
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        relations = {r.relation: r for r in result.relations}
        assert "analytics.fct_orders" in relations
        orders = relations["analytics.fct_orders"]
        assert orders.acquisition_tier == AcquisitionTier.MODELING
        assert orders.connection == "dbt"
        col_types = {c.name: c.type for c in orders.columns}
        assert col_types["order_id"] == "int"
        assert col_types["amount"] == "decimal"
        assert col_types["order_date"] == "date"

    async def test_ac1_primary_key_propagated(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        orders = next(r for r in result.relations if "fct_orders" in r.relation)
        assert orders.primary_key == ["order_id"]

    async def test_ac1_primary_key_from_column_constraint(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        customers = next(r for r in result.relations if "dim_customers" in r.relation)
        assert customers.primary_key == ["customer_id"]

    async def test_ac1_no_test_nodes_in_relations(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        for rel in result.relations:
            assert "not_null" not in rel.relation

    async def test_ac1_measure_has_additivity_and_references(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        measures = [d for d in result.definitions if d.entity_type == DefinitionEntityType.MEASURE]
        revenue = next((m for m in measures if m.entity == "total_revenue"), None)
        assert revenue is not None
        assert revenue.additivity == Additivity.ADDITIVE
        assert revenue.expr == "sum(amount)"
        assert len(revenue.references) > 0

    async def test_ac1_count_distinct_is_non_additive(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        measures = {
            d.entity: d for d in result.definitions if d.entity_type == DefinitionEntityType.MEASURE
        }
        assert measures["unique_customers"].additivity == Additivity.NON_ADDITIVE
        assert measures["unique_customers"].review_flags == []
        assert measures["unique_customers"].expr == "count(distinct customer_id)"

    async def test_ac1_count_distinct_proposes_distinct_count(
        self, dbt_manifest_path: Path
    ) -> None:
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        candidates = [
            d
            for d in result.definitions
            if d.contract_candidate is not None
            and d.contract_candidate.kind is CandidateKind.DISTINCT_COUNT
        ]
        assert [d.entity for d in candidates] == ["unique_customers"]
        (candidate,) = candidates
        assert candidate.entity_type == DefinitionEntityType.METRIC
        assert candidate.contract_candidate == ContractCandidate(
            kind=CandidateKind.DISTINCT_COUNT, measures=["unique_customers"]
        )
        assert candidate.references

    async def test_ac1_average_is_non_additive(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        measures = {
            d.entity: d for d in result.definitions if d.entity_type == DefinitionEntityType.MEASURE
        }
        assert measures["avg_order_value"].additivity == Additivity.NON_ADDITIVE

    async def test_ac1_average_is_flagged_as_ratio_suggestion(
        self, dbt_manifest_path: Path
    ) -> None:
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        measures = {
            d.entity: d for d in result.definitions if d.entity_type == DefinitionEntityType.MEASURE
        }
        assert measures["avg_order_value"].review_flags == [ReviewFlag.AVG_SUGGESTS_RATIO]
        assert measures["avg_order_value"].expr == "avg(amount)"
        assert measures["total_revenue"].review_flags == []

    async def test_ac1_non_additive_dimension_yields_semi_additive(
        self, dbt_manifest_path: Path
    ) -> None:
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        measures = {
            d.entity: d for d in result.definitions if d.entity_type == DefinitionEntityType.MEASURE
        }
        assert measures["balance"].additivity == Additivity.SEMI_ADDITIVE

    async def test_ac1_join_has_relationship(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        joins = [d for d in result.definitions if d.entity_type == DefinitionEntityType.JOIN]
        assert len(joins) >= 1
        for join in joins:
            assert len(join.joins) >= 1
            assert join.joins[0].relationship in Relationship

    async def test_ac1_native_ref_is_dbt_unique_id(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        model_defs = [d for d in result.definitions if d.entity_type == DefinitionEntityType.MODEL]
        orders_def = next(d for d in model_defs if "fct_orders" in d.entity)
        assert orders_def.native_ref == "model.analytics.fct_orders"

    async def test_ac1_model_description_from_manifest(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        model_defs = [d for d in result.definitions if d.entity_type == DefinitionEntityType.MODEL]
        orders_def = next(d for d in model_defs if "fct_orders" in d.entity)
        assert orders_def.description == "One row per order."

    async def test_ac1_no_dbt_specific_keys_in_definition(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        dbt_keys = {"unique_id", "resource_type", "alias", "config", "fqn"}
        for defn in result.definitions:
            dumped = set(defn.model_dump(mode="json").keys())
            assert not dumped & dbt_keys, (
                f"dbt-specific keys leaked into {defn.entity}: {dumped & dbt_keys}"
            )

    async def test_ac1_simple_metric_not_duplicated(self, dbt_manifest_path: Path) -> None:
        # A MetricFlow "simple" metric is a reference to a semantic-model measure, not a
        # new measure definition. The semantic model already emits MEASURE evidence for
        # "total_revenue"; the "revenue" metric should NOT produce a second MEASURE entry.
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        measures = [d for d in result.definitions if d.entity_type == DefinitionEntityType.MEASURE]
        measure_names = {m.entity for m in measures}
        assert "total_revenue" in measure_names  # semantic model measure is present
        assert "revenue" not in measure_names  # metric reference does not add a duplicate

    async def test_ac1_entity_evidence_has_references_to_backing_relation(
        self, dbt_manifest_path: Path
    ) -> None:
        # ENTITY evidence must carry references=[node_relation] so the builder can
        # correlate the grain to the right DuckDB RelationSchema during bootstrap.
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        entities = [d for d in result.definitions if d.entity_type == DefinitionEntityType.ENTITY]
        orders_entity = next((e for e in entities if e.entity == "orders"), None)
        assert orders_entity is not None
        assert "analytics.fct_orders" in orders_entity.references

    async def test_ac2_unmappable_type_recorded_with_warning(
        self, dbt_manifest_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        connector = DbtConnector(dbt_manifest_path)
        with caplog.at_level(logging.WARNING):
            result = await connector.extract_definitions()
        assert "geometry" in caplog.text
        orders = next(r for r in result.relations if "fct_orders" in r.relation)
        geom_col = next(c for c in orders.columns if c.name == "geom")
        assert geom_col.type == "json"

    async def test_ac2_unknown_agg_skips_with_warning(
        self, dbt_manifest_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        connector = DbtConnector(dbt_manifest_path)
        with caplog.at_level(logging.WARNING):
            result = await connector.extract_definitions()
        assert "hyperloglog" in caplog.text
        active = next((d for d in result.definitions if d.entity == "active_customers"), None)
        assert active is not None
        assert active.additivity is None

    async def test_ac2_composite_metric_type_skipped_without_warning(
        self, dbt_manifest_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # MetricFlow composite types (ratio, derived, …) are recognised but not yet
        # implemented; they are skipped at DEBUG level — no WARNING noise for the user.
        connector = DbtConnector(dbt_manifest_path)
        with caplog.at_level(logging.WARNING):
            result = await connector.extract_definitions()
        assert "ratio" not in caplog.text
        metric_names = {
            d.entity for d in result.definitions if d.entity_type == DefinitionEntityType.MEASURE
        }
        assert "revenue_ratio" not in metric_names

    async def test_ac2_extraction_does_not_raise_on_unmappable(
        self, dbt_manifest_path: Path
    ) -> None:
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        assert len(result.relations) > 0

    async def test_definition_evidence_round_trips(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        for defn in result.definitions:
            round_tripped = DefinitionEvidence.model_validate(defn.model_dump(mode="json"))
            assert round_tripped == defn

    async def test_relation_schema_round_trips(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        result = await connector.extract_definitions()
        for rel in result.relations:
            round_tripped = RelationSchema.model_validate(rel.model_dump(mode="json"))
            assert round_tripped == rel


class TestEvidenceFromDefinitionsSeam:
    async def test_emits_relation_schema_and_definition_items(
        self, dbt_manifest_path: Path
    ) -> None:
        connector = DbtConnector(dbt_manifest_path)
        items = await evidence_from_definitions(connector, "dbt_prod")
        kinds = {item.kind for item in items}
        assert EvidenceKind.RELATION_SCHEMA in kinds
        assert EvidenceKind.DEFINITION in kinds

    async def test_all_items_at_modeling_tier(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        items = await evidence_from_definitions(connector, "dbt_prod")
        for item in items:
            assert item.acquisition_tier == AcquisitionTier.MODELING

    async def test_source_stamped_correctly(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        items = await evidence_from_definitions(connector, "dbt_prod")
        for item in items:
            assert item.source == "dbt_prod"

    async def test_no_vendor_keys_in_payloads(self, dbt_manifest_path: Path) -> None:
        connector = DbtConnector(dbt_manifest_path)
        items = await evidence_from_definitions(connector, "dbt_prod")
        dbt_keys = {"unique_id", "resource_type", "alias", "config", "fqn"}
        for item in items:
            assert not set(item.payload.keys()) & dbt_keys, (
                f"dbt-specific keys in {item.kind} payload: {set(item.payload.keys()) & dbt_keys}"
            )


def _cumulative_manifest(path: Path, *metrics: dict[str, object]) -> Path:
    """A v11 manifest with one semantic model and the given metrics."""
    import json

    path.write_text(
        json.dumps(
            {
                "metadata": {
                    "dbt_schema_version": "https://schemas.getdbt.com/dbt/manifest/v11.json",
                    "dbt_version": "1.7.0",
                },
                "nodes": {},
                "semantic_models": {
                    "semantic_model.shop.orders": {
                        "unique_id": "semantic_model.shop.orders",
                        "name": "orders",
                        "model": {"ref_name": "fct_orders"},
                        "defaults": {"agg_time_dimension": "order_date"},
                        "entities": [{"name": "order_id", "type": "primary"}],
                        "measures": [
                            {"name": "revenue", "agg": "sum", "expr": "amount"},
                            {
                                "name": "shipped",
                                "agg": "sum",
                                "expr": "quantity",
                                "agg_time_dimension": "ship_date",
                            },
                        ],
                        "dimensions": [
                            {"name": "order_date", "type": "time"},
                            {"name": "ship_date", "type": "time"},
                        ],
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


class TestCumulativeMetrics:
    """MetricFlow running totals map to a ``cumulative`` candidate when they can."""

    async def _candidates(self, path: Path) -> dict[str, ContractCandidate | None]:
        extract = await DbtConnector(path).extract_definitions()
        return {
            d.entity: d.contract_candidate
            for d in extract.definitions
            if d.entity_type == DefinitionEntityType.METRIC
        }

    async def test_unbounded_cumulative_becomes_a_candidate(self, tmp_path: Path) -> None:
        manifest = _cumulative_manifest(
            tmp_path / "m.json",
            {
                "name": "revenue_to_date",
                "type": "cumulative",
                "type_params": {"measure": "revenue"},
            },
        )
        assert await self._candidates(manifest) == {
            "revenue_to_date": ContractCandidate(
                kind=CandidateKind.CUMULATIVE,
                measures=["revenue"],
                order_by=["order_date"],
                period_agg="first",
            )
        }

    async def test_measure_agg_time_dimension_wins(self, tmp_path: Path) -> None:
        manifest = _cumulative_manifest(
            tmp_path / "m.json",
            {
                "name": "shipped_to_date",
                "type": "cumulative",
                "type_params": {"measure": {"name": "shipped"}},
            },
        )
        candidate = (await self._candidates(manifest))["shipped_to_date"]
        assert candidate is not None
        assert candidate.order_by == ["ship_date"]

    @pytest.mark.parametrize(
        ("type_params", "frame"),
        [
            (
                {"measure": "revenue", "window": {"count": 7, "granularity": "day"}},
                {"window": "7 days", "period_agg": "first"},
            ),
            ({"measure": "revenue", "grain_to_date": "month"}, {"grain_to_date": "month"}),
            (
                {"measure": "revenue", "cumulative_type_params": {"window": "1 month"}},
                {"window": "1 month"},
            ),
            (
                {
                    "measure": "revenue",
                    "cumulative_type_params": {"grain_to_date": "YEAR", "period_agg": "last"},
                },
                {"grain_to_date": "year", "period_agg": "last"},
            ),
        ],
    )
    async def test_window_and_grain_to_date_carry_over(
        self, tmp_path: Path, type_params: dict[str, object], frame: dict[str, str]
    ) -> None:
        manifest = _cumulative_manifest(
            tmp_path / "m.json",
            {"name": "revenue_window", "type": "cumulative", "type_params": type_params},
        )
        assert await self._candidates(manifest) == {
            "revenue_window": ContractCandidate(
                kind=CandidateKind.CUMULATIVE,
                measures=["revenue"],
                order_by=["order_date"],
                **{"period_agg": "first", **frame},
            )
        }

    @pytest.mark.parametrize(
        "type_params",
        [
            {"measure": "revenue", "window": "6 hours"},
            {"measure": "revenue", "window": "a week"},
            {"measure": "revenue", "grain_to_date": "hour"},
            {"measure": "revenue", "cumulative_type_params": {"period_agg": "median"}},
            {"measure": {"name": "revenue", "filter": "{{ Dimension('x') }} = 1"}},
            {"measure": "unknown_measure"},
        ],
    )
    async def test_variants_without_an_equivalent_are_skipped(
        self, tmp_path: Path, type_params: dict[str, object]
    ) -> None:
        manifest = _cumulative_manifest(
            tmp_path / "m.json",
            {"name": "revenue_to_date", "type": "cumulative", "type_params": type_params},
        )
        assert await self._candidates(manifest) == {}

    async def test_metric_filter_is_skipped(self, tmp_path: Path) -> None:
        manifest = _cumulative_manifest(
            tmp_path / "m.json",
            {
                "name": "revenue_to_date",
                "type": "cumulative",
                "type_params": {"measure": "revenue"},
                "filter": "{{ Dimension('order__status') }} = 'completed'",
            },
        )
        assert await self._candidates(manifest) == {}


class TestComposedMetrics:
    """MetricFlow simple, ratio and derived metrics map to single, ratio, offset and derived."""

    async def _candidates(self, path: Path) -> dict[str, ContractCandidate | None]:
        extract = await DbtConnector(path).extract_definitions()
        return {
            d.entity: d.contract_candidate
            for d in extract.definitions
            if d.entity_type == DefinitionEntityType.METRIC
        }

    async def test_simple_and_ratio(self, tmp_path: Path) -> None:
        manifest = _cumulative_manifest(
            tmp_path / "m.json",
            {"name": "total_revenue", "type": "simple", "type_params": {"measure": "revenue"}},
            {"name": "total_shipped", "type": "simple", "type_params": {"measure": "shipped"}},
            {
                "name": "revenue_per_unit",
                "type": "ratio",
                "type_params": {
                    "numerator": "total_revenue",
                    "denominator": {"name": "total_shipped"},
                },
            },
        )
        assert await self._candidates(manifest) == {
            "total_revenue": ContractCandidate(kind=CandidateKind.SINGLE, measures=["revenue"]),
            "total_shipped": ContractCandidate(kind=CandidateKind.SINGLE, measures=["shipped"]),
            "revenue_per_unit": ContractCandidate(
                kind=CandidateKind.RATIO, measures=[], metrics=["total_revenue", "total_shipped"]
            ),
        }

    async def test_derived_with_an_offset_window_proposes_an_offset(self, tmp_path: Path) -> None:
        manifest = _cumulative_manifest(
            tmp_path / "m.json",
            {"name": "total_revenue", "type": "simple", "type_params": {"measure": "revenue"}},
            {
                "name": "revenue_yoy",
                "type": "derived",
                "type_params": {
                    "expr": "(total_revenue - revenue_py) / revenue_py",
                    "metrics": [
                        {"name": "total_revenue"},
                        {
                            "name": "total_revenue",
                            "alias": "revenue_py",
                            "offset_window": {"count": 1, "granularity": "year"},
                        },
                    ],
                },
            },
        )
        candidates = await self._candidates(manifest)
        assert candidates["total_revenue_offset_1_year"] == ContractCandidate(
            kind=CandidateKind.OFFSET,
            measures=[],
            base="total_revenue",
            time_dimension="order_date",
            offset="1 year",
        )
        assert candidates["revenue_yoy"] == ContractCandidate(
            kind=CandidateKind.DERIVED,
            measures=[],
            expr="(total_revenue - revenue_py) / revenue_py",
            inputs=[
                CandidateInput(metric="total_revenue"),
                CandidateInput(metric="total_revenue_offset_1_year", alias="revenue_py"),
            ],
        )

    @pytest.mark.parametrize(
        "metric",
        [
            {
                "name": "x",
                "type": "derived",
                "type_params": {
                    "expr": "a",
                    "metrics": [
                        {"name": "total_revenue", "alias": "a", "offset_to_grain": "month"}
                    ],
                },
            },
            {
                "name": "x",
                "type": "derived",
                "type_params": {
                    "expr": "CASE WHEN a > 0 THEN 1 END",
                    "metrics": [{"name": "total_revenue", "alias": "a"}],
                },
            },
            {
                "name": "x",
                "type": "derived",
                "type_params": {
                    "expr": "a",
                    "metrics": [{"name": "total_revenue", "alias": "a", "filter": "{{ x }}"}],
                },
            },
            {"name": "x", "type": "ratio", "type_params": {"numerator": "total_revenue"}},
            {
                "name": "x",
                "type": "simple",
                "type_params": {"measure": "revenue"},
                "filter": "{{ Dimension('order__status') }} = 'completed'",
            },
        ],
    )
    async def test_variants_without_an_equivalent_are_skipped(
        self, tmp_path: Path, metric: dict[str, object]
    ) -> None:
        manifest = _cumulative_manifest(
            tmp_path / "m.json",
            {"name": "total_revenue", "type": "simple", "type_params": {"measure": "revenue"}},
            metric,
        )
        assert "x" not in await self._candidates(manifest)


class TestConversionMetrics:
    """MetricFlow conversion metrics map to a ``conversion`` candidate when they can."""

    async def _candidates(self, path: Path) -> dict[str, ContractCandidate | None]:
        extract = await DbtConnector(path).extract_definitions()
        return {
            d.entity: d.contract_candidate
            for d in extract.definitions
            if d.entity_type == DefinitionEntityType.METRIC
        }

    @staticmethod
    def _metric(**params: object) -> dict[str, object]:
        return {
            "name": "ship_rate",
            "type": "conversion",
            "type_params": {
                "conversion_type_params": {
                    "base_measure": {"name": "revenue"},
                    "conversion_measure": "shipped",
                    "entity": "order_id",
                    **params,
                }
            },
        }

    async def test_a_conversion_metric_becomes_a_candidate(self, tmp_path: Path) -> None:
        manifest = _cumulative_manifest(
            tmp_path / "m.json",
            self._metric(
                window={"count": 7, "granularity": "day"},
                constant_properties=[{"base_property": "region", "conversion_property": "area"}],
            ),
        )
        assert (await self._candidates(manifest))["ship_rate"] == ContractCandidate(
            kind=CandidateKind.CONVERSION,
            measures=["revenue", "shipped"],
            entity={"base": "order_id", "conversion": "order_id"},
            base_time="order_date",
            conversion_time="ship_date",
            window="7 days",
            calculation="conversion_rate",
            constant_properties=[{"base": "region", "conversion": "area"}],
        )

    async def test_without_a_window_and_counting_conversions(self, tmp_path: Path) -> None:
        manifest = _cumulative_manifest(
            tmp_path / "m.json", self._metric(calculation="conversions")
        )
        candidate = (await self._candidates(manifest))["ship_rate"]
        assert candidate is not None
        assert candidate.window is None
        assert candidate.calculation == "conversions"

    async def test_an_expression_entity_is_skipped(self, tmp_path: Path) -> None:
        manifest = _cumulative_manifest(tmp_path / "m.json", self._metric())
        content = json.loads(manifest.read_text())
        for model in content["semantic_models"].values():
            for entity in model["entities"]:
                entity["expr"] = "cast(order_id as varchar)"
        manifest.write_text(json.dumps(content))

        assert "ship_rate" not in await self._candidates(manifest)

    @pytest.mark.parametrize(
        "params",
        [
            {"entity": "customer"},
            {"calculation": "median"},
            {"window": "a fortnight"},
            {"base_measure": {"name": "revenue", "filter": "{{ Dimension('x') }} = 1"}},
            {"conversion_measure": None},
        ],
    )
    async def test_variants_without_an_equivalent_are_skipped(
        self, tmp_path: Path, params: dict[str, object]
    ) -> None:
        manifest = _cumulative_manifest(tmp_path / "m.json", self._metric(**params))
        assert "ship_rate" not in await self._candidates(manifest)


def _compiled_manifest(path: Path, *, columns: dict[str, object] | None = None) -> Path:
    """A manifest in the shape dbt 1.8+ compiles: ``model`` is the unrendered ``ref()``.

    The relation the semantic model reads is only named in ``node_relation``, as dbt writes it.
    """
    import json

    path.write_text(
        json.dumps(
            {
                "metadata": {
                    "dbt_schema_version": "https://schemas.getdbt.com/dbt/manifest/v12.json",
                    "dbt_version": "1.12.5",
                },
                "nodes": {
                    "model.shop.fct_orders": {
                        "unique_id": "model.shop.fct_orders",
                        "resource_type": "model",
                        "database": "shop_dbt",
                        "schema": "main",
                        "name": "fct_orders",
                        "alias": "fct_orders",
                        "description": "One row per order.",
                        "columns": columns or {},
                    }
                },
                "semantic_models": {
                    "semantic_model.shop.orders": {
                        "unique_id": "semantic_model.shop.orders",
                        "name": "orders",
                        "model": "ref('fct_orders')",
                        "node_relation": {
                            "alias": "fct_orders",
                            "schema_name": "main",
                            "database": "shop_dbt",
                            "relation_name": '"shop_dbt"."main"."fct_orders"',
                        },
                        "defaults": {"agg_time_dimension": "order_date"},
                        "entities": [{"name": "order", "type": "primary", "expr": "order_id"}],
                        "measures": [{"name": "order_total", "agg": "sum", "expr": "amount"}],
                        "dimensions": [{"name": "order_date", "type": "time"}],
                    }
                },
                "metrics": {},
            }
        )
    )
    return path


class TestCompiledManifest:
    """A manifest compiled by dbt 1.8+ names a semantic model's relation in ``node_relation``."""

    async def test_measure_references_the_node_relation(self, tmp_path: Path) -> None:
        result = await DbtConnector(_compiled_manifest(tmp_path / "m.json")).extract_definitions()
        measure = next(
            d for d in result.definitions if d.entity_type is DefinitionEntityType.MEASURE
        )
        assert measure.references == ["main.fct_orders"]

    async def test_dimension_and_entity_reference_the_node_relation(self, tmp_path: Path) -> None:
        result = await DbtConnector(_compiled_manifest(tmp_path / "m.json")).extract_definitions()
        kinds = {DefinitionEntityType.DIMENSION, DefinitionEntityType.ENTITY}
        refs = {tuple(d.references) for d in result.definitions if d.entity_type in kinds}
        assert refs == {("main.fct_orders",)}

    async def test_ref_string_without_node_relation_names_the_model(self, tmp_path: Path) -> None:
        import json

        path = _compiled_manifest(tmp_path / "m.json")
        manifest = json.loads(path.read_text())
        sm = manifest["semantic_models"]["semantic_model.shop.orders"]
        del sm["node_relation"]
        sm["model"] = 'ref("shop", "fct_orders")'
        path.write_text(json.dumps(manifest))
        result = await DbtConnector(path).extract_definitions()
        measure = next(
            d for d in result.definitions if d.entity_type is DefinitionEntityType.MEASURE
        )
        assert measure.references == ["fct_orders"]

    async def test_model_without_columns_emits_no_relation_schema(self, tmp_path: Path) -> None:
        result = await DbtConnector(_compiled_manifest(tmp_path / "m.json")).extract_definitions()
        assert result.relations == []
        model = next(d for d in result.definitions if d.entity_type is DefinitionEntityType.MODEL)
        assert model.description == "One row per order."

    async def test_model_with_columns_emits_relation_schema(self, tmp_path: Path) -> None:
        columns = {"order_id": {"name": "order_id", "data_type": "integer"}}
        path = _compiled_manifest(tmp_path / "m.json", columns=columns)
        result = await DbtConnector(path).extract_definitions()
        assert [r.relation for r in result.relations] == ["shop_dbt.main.fct_orders"]


def _percentile_manifest(path: Path, *measures: dict[str, object]) -> Path:
    manifest = {
        "metadata": {
            "dbt_schema_version": "https://schemas.getdbt.com/dbt/manifest/v12.json",
            "dbt_version": "1.12.8",
        },
        "nodes": {},
        "semantic_models": {
            "semantic_model.shop.lines": {
                "unique_id": "semantic_model.shop.lines",
                "name": "lines",
                "node_relation": {"schema_name": "main", "alias": "lines"},
                "measures": [{"expr": "amount", **m} for m in measures],
            }
        },
        "metrics": {},
    }
    path.write_text(json.dumps(manifest))
    return path


class TestPercentileMeasures:
    async def _extract(self, path: Path) -> dict[DefinitionEntityType, dict[str, str | None]]:
        result: dict[DefinitionEntityType, dict[str, str | None]] = {}
        for d in (await DbtConnector(path).extract_definitions()).definitions:
            value = d.contract_candidate.kind.value if d.contract_candidate else d.expr
            result.setdefault(d.entity_type, {})[d.entity] = value
        return result

    async def test_the_quantile_and_the_discrete_flag_reach_the_expression(
        self, tmp_path: Path
    ) -> None:
        found = await self._extract(
            _percentile_manifest(
                tmp_path / "m.json",
                {"name": "p90", "agg": "percentile", "agg_params": {"percentile": 0.9}},
                {
                    "name": "p90_row",
                    "agg": "percentile",
                    "agg_params": {"percentile": 0.9, "use_discrete_percentile": True},
                },
                {"name": "middle", "agg": "median"},
            )
        )

        assert found[DefinitionEntityType.MEASURE] == {
            "p90": "percentile_cont(0.9) within group (order by amount)",
            "p90_row": "percentile_disc(0.9) within group (order by amount)",
            "middle": "median(amount)",
        }
        assert found[DefinitionEntityType.METRIC] == dict.fromkeys(
            ["p90", "p90_row", "middle"], "percentile"
        )

    @pytest.mark.parametrize("params", [None, {}, {"percentile": None}, {"percentile": 95}])
    async def test_a_percentile_without_a_usable_quantile_is_left_out(
        self, tmp_path: Path, params: object, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level("WARNING"):
            found = await self._extract(
                _percentile_manifest(
                    tmp_path / "m.json", {"name": "p", "agg": "percentile", "agg_params": params}
                )
            )

        assert DefinitionEntityType.MEASURE not in found
        assert DefinitionEntityType.METRIC not in found
        assert "skipping dbt measure 'p'" in caplog.text
