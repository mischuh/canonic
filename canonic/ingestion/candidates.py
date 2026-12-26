"""Contract candidates from definition connectors: proposed metric bindings, never canonical.

A definition connector (Ossie, dbt) can state a metric that only a binding expresses: a
``COUNT(DISTINCT …)``, a percentile, a ratio of two aggregates, or a running total. The builder
turns each such candidate into proposed ``contracts/metrics/<slug>.yaml`` files, marked with
:data:`CANDIDATE_SENTINEL`.

Reconciliation resolves them after every other proposal, so it knows which measures and
bindings the run will leave in place:

- a binding already exists at the target: no-op, an import never touches a binding;
- every measure, column or component binding it references exists: add, for review;
- otherwise: no-op with the reason, instead of failing the validation gate for the run.

Candidates enter at ``inferred`` with capped confidence, so they never auto-apply and only
become canonical through review (FR-13).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from canonic.connectors.base import AcquisitionTier, CandidateKind
from canonic.ingestion.models import (
    DraftedBy,
    Proposal,
    ProposalOp,
    ReconciliationDecision,
    ReconciliationEntry,
)
from canonic.semantic.models import Provenance

if TYPE_CHECKING:
    from collections.abc import Callable

    from canonic.ingestion.definitions import DefinitionIndex
    from canonic.ingestion.reconciliation import AcceptedStore

logger = logging.getLogger(__name__)

__all__ = [
    "CANDIDATE_SENTINEL",
    "CandidateResolver",
    "build_candidate_proposals",
    "final_sources",
    "is_candidate",
]

#: Marks a proposed binding as a contract candidate. Stripped before anything is written.
CANDIDATE_SENTINEL = "_contract_candidate"

#: The binding kinds the compiler can divide. Any other ratio part is refused at query time.
_RATIO_PART_KINDS = frozenset({"single", "distinct_count"})

_ADDING = frozenset({ReconciliationDecision.ADD, ReconciliationDecision.EDIT})


def _target(metric: str) -> str:
    """Same slug rule the accepted store keys bindings by, so an existing one is found."""
    return f"contracts/metrics/{metric.replace(' ', '_').lower()}.yaml"


def is_candidate(proposal: Proposal) -> bool:
    return CANDIDATE_SENTINEL in proposal.content


def _distinct_column(expr: str) -> str | None:
    """The column of a ``COUNT(DISTINCT col)`` measure, ``None`` for any other shape."""
    try:
        parsed = sqlglot.parse_one(expr)
    except SqlglotError:
        return None
    if not (isinstance(parsed, exp.Count) and isinstance(parsed.this, exp.Distinct)):
        return None
    (column,) = parsed.this.expressions or (None,)
    return column.name if isinstance(column, exp.Column) else None


def _percentile(expr: str) -> tuple[float, exp.Expression, bool] | None:
    """The quantile, input and discreteness of a percentile measure, ``None`` for other shapes."""
    try:
        parsed = sqlglot.parse_one(expr)
    except SqlglotError:
        return None
    if isinstance(parsed, exp.Median):
        return 0.5, parsed.this, False
    if not (
        isinstance(parsed, exp.WithinGroup)
        and isinstance(parsed.this, exp.PercentileCont | exp.PercentileDisc)
        and isinstance(parsed.this.this, exp.Literal)
        and isinstance(parsed.expression, exp.Order)
        and len(parsed.expression.expressions) == 1
    ):
        return None
    (ordered,) = parsed.expression.expressions
    if ordered.args.get("desc"):
        return None
    discrete = isinstance(parsed.this, exp.PercentileDisc)
    return float(parsed.this.this.name), ordered.this, discrete


def _recomputed_binding(name: str, relation: str, expr: str) -> dict[str, Any] | str:
    """The binding that recomputes a non-additive measure from base rows, or why there is none."""
    column = _distinct_column(expr)
    if column is not None:
        return {"kind": "distinct_count", "source": relation, "distinct_on": column}
    percentile = _percentile(expr)
    if percentile is None:
        return f"measure {name!r} is neither additive nor a COUNT(DISTINCT column) nor a percentile"
    quantile, value, discrete = percentile
    if discrete:
        return (
            f"measure {name!r} is a discrete percentile, and a percentile binding interpolates "
            f"between rows"
        )
    if not isinstance(value, exp.Column):
        return f"measure {name!r} is a percentile of an expression, and a binding needs a column"
    return {
        "kind": "percentile",
        "source": relation,
        "column": value.name,
        "quantile": quantile,
    }


def build_candidate_proposals(
    index: DefinitionIndex, *, confidence: float
) -> tuple[list[Proposal], list[tuple[str, str]]]:
    """Turn every contract candidate into binding proposals.

    A ratio also proposes a binding for each of its components, named after the component
    measure, so the ratio has metrics to point at. Returns the proposals, components first,
    and ``(source, reason)`` for every candidate that cannot be expressed.
    """
    proposals: dict[str, Proposal] = {}
    unexpressible: list[tuple[str, str]] = []

    def propose(
        metric: str, canonical: dict[str, Any], aliases: list[str], anchor: str | None
    ) -> None:
        target = _target(metric)
        if target in proposals:
            return
        content: dict[str, Any] = {
            "metric": metric,
            "canonical": canonical,
            "provenance": Provenance.INFERRED.value,
            CANDIDATE_SENTINEL: True,
        }
        aliases = [a for a in aliases if a != metric]
        if aliases:
            content["aliases"] = aliases
        proposals[target] = Proposal(
            target=target,
            op=ProposalOp.ADD,
            content=content,
            provenance=Provenance.INFERRED,
            confidence=confidence,
            anchored_to=[anchor] if anchor else [],
            drafted_by=DraftedBy.DETERMINISTIC,
            acquisition_tier=AcquisitionTier.MODELING,
        )

    def measure_binding(name: str) -> dict[str, Any] | str:
        placed = index.placed_measure(name)
        if placed is None:
            return f"measure {name!r} was not placed on any relation"
        relation, measure = placed
        if measure["additivity"] == "additive":
            return {"kind": "single", "source": relation, "measure": name}
        if measure["additivity"] == "semi_additive":
            return f"measure {name!r} is semi-additive; write its semi_additive binding by hand"
        return _recomputed_binding(name, relation, measure["expr"])

    for source, definition in index.candidates():
        candidate = definition.contract_candidate
        assert candidate is not None  # noqa: S101 — index only returns candidates
        label = f"contract candidate {definition.entity!r} ({definition.native_ref})"
        anchor = definition.source_fingerprint
        if candidate.kind is CandidateKind.CUMULATIVE:
            base = measure_binding(candidate.measures[0])
            if isinstance(base, str) or base["kind"] != "single":
                reason = base if isinstance(base, str) else "the measure is not additive"
                unexpressible.append((source, f"{label}: {reason}"))
                continue
            running_total: dict[str, Any] = {
                "kind": "cumulative",
                "source": base["source"],
                "measure": base["measure"],
                "order_by": list(candidate.order_by),
            }
            if candidate.window is not None:
                running_total["window"] = candidate.window
            elif candidate.grain_to_date is not None:
                running_total["grain_to_date"] = candidate.grain_to_date
            else:
                # MetricFlow accumulates from the start of time even under a time constraint,
                # so an imported running total keeps the rows before a filter. A window always
                # reads its full lookback and takes no history setting.
                running_total["history"] = "include"
            if candidate.period_agg is not None:
                running_total["period_agg"] = candidate.period_agg
            propose(definition.entity, running_total, list(definition.aliases), anchor)
            continue
        if candidate.kind is CandidateKind.SINGLE:
            canonical = measure_binding(candidate.measures[0])
            if isinstance(canonical, str):
                unexpressible.append((source, f"{label}: {canonical}"))
                continue
            propose(definition.entity, canonical, list(definition.aliases), anchor)
            continue
        if candidate.kind is CandidateKind.OFFSET:
            propose(
                definition.entity,
                {
                    "kind": "offset",
                    "base": candidate.base,
                    "time_dimension": candidate.time_dimension,
                    "offset": candidate.offset,
                },
                list(definition.aliases),
                anchor,
            )
            continue
        if candidate.kind is CandidateKind.DERIVED:
            propose(
                definition.entity,
                {
                    "kind": "derived",
                    "expr": candidate.expr,
                    "inputs": [
                        {"metric": i.metric, **({"alias": i.alias} if i.alias else {})}
                        for i in candidate.inputs
                    ],
                },
                list(definition.aliases),
                anchor,
            )
            continue
        if candidate.kind is CandidateKind.CONVERSION:
            sides = [measure_binding(m) for m in candidate.measures]
            problem = next((c for c in sides if isinstance(c, str)), None)
            if any(isinstance(side, dict) and side["kind"] == "percentile" for side in sides):
                problem = "a percentile does not count events"
            if problem is not None:
                unexpressible.append((source, f"{label}: {problem}"))
                continue
            for name, canonical in zip(candidate.measures, sides, strict=True):
                assert isinstance(canonical, dict)  # noqa: S101 — checked above
                propose(name, canonical, index.measure_aliases(name), anchor)
            base_metric, conversion_metric = candidate.measures
            conversion: dict[str, Any] = {
                "kind": "conversion",
                "base_metric": base_metric,
                "conversion_metric": conversion_metric,
                "entity": candidate.entity,
                "base_time": candidate.base_time,
                "conversion_time": candidate.conversion_time,
                "calculation": candidate.calculation,
            }
            if candidate.window is not None:
                conversion["window"] = candidate.window
            if candidate.constant_properties:
                conversion["constant_properties"] = list(candidate.constant_properties)
            propose(definition.entity, conversion, list(definition.aliases), anchor)
            continue
        if candidate.kind is CandidateKind.RATIO and candidate.metrics:
            numerator, denominator = candidate.metrics
            propose(
                definition.entity,
                {"kind": "ratio", "numerator": numerator, "denominator": denominator},
                list(definition.aliases),
                anchor,
            )
            continue
        if candidate.kind in (CandidateKind.DISTINCT_COUNT, CandidateKind.PERCENTILE):
            canonical = measure_binding(candidate.measures[0])
            if isinstance(canonical, str):
                unexpressible.append((source, f"{label}: {canonical}"))
                continue
            aliases = definition.aliases or index.measure_aliases(definition.entity)
            propose(definition.entity, canonical, aliases, anchor)
            continue
        components = [measure_binding(m) for m in candidate.measures]
        problem = next((c for c in components if isinstance(c, str)), None)
        if problem is not None:
            unexpressible.append((source, f"{label}: {problem}"))
            continue
        for name, canonical in zip(candidate.measures, components, strict=True):
            assert isinstance(canonical, dict)  # noqa: S101 — checked above
            propose(name, canonical, index.measure_aliases(name), anchor)
        numerator, denominator = candidate.measures
        propose(
            definition.entity,
            {"kind": "ratio", "numerator": numerator, "denominator": denominator},
            list(definition.aliases),
            anchor,
        )
    return list(proposals.values()), unexpressible


def final_sources(
    accepted: AcceptedStore, entries: list[ReconciliationEntry]
) -> dict[str, dict[str, Any]]:
    """Semantic source name → content after this run: proposed if it lands, else accepted."""
    sources: dict[str, dict[str, Any]] = {}
    for target in accepted.targets():
        fact = accepted.get(target)
        if target.startswith("semantics/") and fact is not None:
            sources[str(fact.content.get("name"))] = fact.content
    for entry in entries:
        if entry.target.startswith("semantics/") and entry.decision in _ADDING:
            sources[str(entry.proposal.content.get("name"))] = entry.proposal.content
    return sources


def _strip(proposal: Proposal) -> Proposal:
    content = {k: v for k, v in proposal.content.items() if k != CANDIDATE_SENTINEL}
    return proposal.model_copy(update={"content": content})


class CandidateResolver:
    """Resolves candidate proposals against the state the rest of the run leaves behind.

    Args:
        accepted: The accepted files.
        entries: The decisions already made for every non-candidate proposal.
        reconcile_new: Applies the normal decision table to a proposal with no accepted
            fact yet (it yields an ``ADD``, possibly marked for auto-apply).
    """

    def __init__(
        self,
        accepted: AcceptedStore,
        entries: list[ReconciliationEntry],
        reconcile_new: Callable[[Proposal], ReconciliationEntry],
    ) -> None:
        self._accepted = accepted
        self._reconcile_new = reconcile_new
        self._sources = final_sources(accepted, entries)
        #: Every metric that will have a binding, with the kind of that binding.
        self._bound: dict[str, str] = {
            str(fact.content.get("metric")): _binding_kind(fact.content)
            for target in accepted.targets()
            if target.startswith("contracts/metrics/")
            and (fact := accepted.get(target)) is not None
        }

    def resolve(self, candidates: list[Proposal]) -> list[ReconciliationEntry]:
        """Decide every candidate, each one after the metrics it references.

        A candidate whose referenced metric is itself a candidate later in the list waits for
        it, so the list is passed over until a pass decides nothing new. What is still missing
        then is reported.
        """
        pending = list(candidates)
        decided: list[ReconciliationEntry] = []
        while pending:
            waiting = [p for p in pending if self._waits_for_another(p, pending)]
            ready = [p for p in pending if p not in waiting]
            if not ready:
                ready, waiting = waiting, []
            decided.extend(self._resolve_ready(ready))
            pending = waiting
        return decided

    def _waits_for_another(self, proposal: Proposal, pending: list[Proposal]) -> bool:
        """Whether ``proposal`` references a metric that another pending candidate adds."""
        others = {str(p.content["metric"]) for p in pending if p is not proposal}
        return bool(_metric_references(proposal.content["canonical"]) & others)

    def _resolve_ready(self, candidates: list[Proposal]) -> list[ReconciliationEntry]:
        entries: list[ReconciliationEntry] = []
        for proposal in candidates:
            stripped = _strip(proposal)
            if self._accepted.get(proposal.target) is not None:
                entries.append(
                    ReconciliationEntry(
                        decision=ReconciliationDecision.NO_OP,
                        target=proposal.target,
                        proposal=stripped,
                        recommended_action="a binding already exists; candidates never change it",
                    )
                )
                continue
            missing = self._missing_reference(stripped.content)
            if missing is not None:
                logger.warning("contract candidate %s not proposed: %s", proposal.target, missing)
                entries.append(
                    ReconciliationEntry(
                        decision=ReconciliationDecision.NO_OP,
                        target=proposal.target,
                        proposal=stripped,
                        recommended_action=f"not proposed: {missing}",
                    )
                )
                continue
            entries.append(self._reconcile_new(stripped))
            self._bound[str(stripped.content["metric"])] = _binding_kind(stripped.content)
        return entries

    def _missing_reference(self, content: dict[str, Any]) -> str | None:
        canonical: dict[str, Any] = content["canonical"]
        kind = canonical["kind"]
        if kind == "ratio":
            for part in ("numerator", "denominator"):
                if canonical[part] not in self._bound:
                    return f"{part} {canonical[part]!r} has no binding"
                if (part_kind := self._bound[canonical[part]]) not in _RATIO_PART_KINDS:
                    return (
                        f"{part} {canonical[part]!r} has kind {part_kind}, which a ratio cannot "
                        f"divide; write it as a derived metric instead"
                    )
            return None
        missing = sorted(_metric_references(canonical) - self._bound.keys())
        if missing:
            return f"metric {missing[0]!r} has no binding"
        if kind == "derived":
            return None
        if kind == "conversion":
            names = {
                name
                for source in self._sources.values()
                for entry in (*source.get("columns", []), *source.get("dimensions", []))
                if (name := entry.get("name"))
            }
            for field in ("base_time", "conversion_time"):
                if canonical[field] not in names:
                    return f"dimension {canonical[field]!r} will not exist"
            return None
        if kind == "offset":
            dimensions = {
                d.get("name")
                for source in self._sources.values()
                for d in source.get("dimensions", [])
            }
            if canonical["time_dimension"] not in dimensions:
                return f"dimension {canonical['time_dimension']!r} will not exist"
            return None
        source = self._sources.get(canonical["source"])
        if source is None:
            return f"source {canonical['source']!r} will not exist"
        if kind in ("single", "cumulative"):
            measures = {m.get("name") for m in source.get("measures", [])}
            if canonical["measure"] not in measures:
                return f"measure {canonical['measure']!r} will not exist on {canonical['source']!r}"
            dimensions = {d.get("name") for d in source.get("dimensions", [])}
            for name in canonical.get("order_by", []):
                if name not in dimensions:
                    return f"dimension {name!r} will not exist on {canonical['source']!r}"
            return None
        columns = {c.get("name") for c in source.get("columns", [])} | {
            d.get("name") for d in source.get("dimensions", [])
        }
        column = canonical["column" if kind == "percentile" else "distinct_on"]
        if column not in columns:
            return f"column {column!r} will not exist on {canonical['source']!r}"
        return None


def _binding_kind(content: dict[str, Any]) -> str:
    """The kind of a binding file, ``single`` when it leaves the kind out."""
    return str((content.get("canonical") or {}).get("kind") or "single")


def _metric_references(canonical: dict[str, Any]) -> set[str]:
    """The metrics a proposed binding is computed from, empty for a source-bound one."""
    kind = canonical["kind"]
    if kind == "ratio":
        return {canonical["numerator"], canonical["denominator"]}
    if kind == "offset":
        return {canonical["base"]}
    if kind == "derived":
        return {i["metric"] for i in canonical["inputs"]}
    if kind == "conversion":
        return {canonical["base_metric"], canonical["conversion_metric"]}
    return set()
