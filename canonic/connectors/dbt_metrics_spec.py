"""Translate the dbt 1.12 metrics spec into the measure-based manifest shape.

In that spec a semantic model has no measures. A ``simple`` metric carries its aggregation in
``type_params.metric_aggregation_params``, and ``cumulative`` and ``conversion`` metrics name
input metrics instead of measures. :func:`normalize_metrics_spec` rewrites such a manifest so
that every simple metric has a measure of its own name, which is what the dbt connector reads.

A simple metric with a ``filter`` gets no measure: the measure would carry the metric's name
and return a different number. Its filter is copied onto every reference to it, so the metrics
built on it are skipped like any other filtered input.
"""

from __future__ import annotations

import copy
from typing import Any

__all__ = ["normalize_metrics_spec", "self_aggregating_models"]


def self_aggregating_models(metrics: dict[str, Any]) -> set[str]:
    """Names of the semantic models that are written in the dbt 1.12 metrics spec."""
    return {
        str(metric["type_params"]["metric_aggregation_params"].get("semantic_model", ""))
        for metric in metrics.values()
        if _is_self_aggregating(metric)
    }


def normalize_metrics_spec(
    semantic_models: list[dict[str, Any]], metrics: dict[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return copies of ``semantic_models`` and ``metrics`` in the measure-based shape.

    A manifest built from the older spec comes back unchanged.
    """
    semantic_models = copy.deepcopy(semantic_models)
    metrics = copy.deepcopy(metrics)
    aggregated = {
        str(metric.get("name", "")): metric
        for metric in metrics.values()
        if _is_self_aggregating(metric)
    }
    if not aggregated:
        return semantic_models, metrics

    models = {str(model.get("name", "")): model for model in semantic_models}
    for name, metric in aggregated.items():
        type_params = metric["type_params"]
        params = type_params["metric_aggregation_params"]
        model = models.get(str(params.get("semantic_model", "")))
        if model is None or metric.get("filter"):
            continue
        model.setdefault("measures", []).append(
            {
                "name": name,
                "agg": params.get("agg"),
                "agg_params": params.get("agg_params"),
                "expr": type_params.get("expr") or name,
                "agg_time_dimension": params.get("agg_time_dimension"),
                "non_additive_dimension": params.get("non_additive_dimension"),
            }
        )
        type_params["measure"] = {"name": name}

    filters = {name: m["filter"] for name, m in aggregated.items() if m.get("filter")}
    for metric in metrics.values():
        _rewrite_references(metric, aggregated, filters)
    return semantic_models, metrics


def _is_self_aggregating(metric: dict[str, Any]) -> bool:
    type_params = metric.get("type_params") or {}
    return (
        metric.get("type") == "simple"
        and not type_params.get("measure")
        and bool(type_params.get("metric_aggregation_params"))
    )


def _rewrite_references(
    metric: dict[str, Any], aggregated: dict[str, Any], filters: dict[str, Any]
) -> None:
    """Point ``metric`` at measures and copy the filter of each filtered input onto it."""
    type_params: dict[str, Any] = metric.get("type_params") or {}

    def as_measure(ref: object) -> object:
        if not isinstance(ref, dict) or ref.get("name") not in aggregated:
            return None
        return {"name": ref["name"], "filter": ref.get("filter") or filters.get(ref["name"])}

    def with_filter(ref: object) -> object:
        if isinstance(ref, dict) and ref.get("name") in filters:
            return {**ref, "filter": filters[ref["name"]]}
        return ref

    metric_type = metric.get("type")
    if metric_type == "cumulative" and not type_params.get("measure"):
        cumulative = type_params.get("cumulative_type_params") or {}
        type_params["measure"] = as_measure(cumulative.get("metric"))
    elif metric_type == "conversion":
        conversion = type_params.get("conversion_type_params") or {}
        for side in ("base", "conversion"):
            if not conversion.get(f"{side}_measure"):
                conversion[f"{side}_measure"] = as_measure(conversion.get(f"{side}_metric"))
    elif metric_type == "ratio":
        for part in ("numerator", "denominator"):
            type_params[part] = with_filter(type_params.get(part))
    elif metric_type == "derived":
        type_params["metrics"] = [with_filter(m) for m in type_params.get("metrics") or []]
