"""Shared stage helpers for the deterministic compiler pipeline (SPEC §4).

Cross-strategy plumbing: sqlglot/AST primitives, dimension and measure resolution,
guardrail enforcement, finality-union assembly, and freshness metadata. Imported by
both the router in :mod:`canonic.compiler.pipeline` and every per-kind strategy."""

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

import sqlglot
from sqlglot import exp

from canonic.compiler.dialect import DIALECT_ADAPTERS, TYPE_TO_DIALECT, DialectAdapter
from canonic.compiler.joins import JoinEdge, build_alias_tree, plan_joins
from canonic.compiler.result import (
    FiredGuardrail,
    SourceFreshness,
)
from canonic.contracts.models import (
    Guardrail,
    GuardrailKind,
    MaskStrategy,
    Severity,
    UndeclaredSource,
)
from canonic.contracts.principal import tenant_sort_key
from canonic.contracts.resolver import ScopeRule, Shared, Undeclared
from canonic.exc import (
    Ambiguous,
    FanoutUnsafe,
    GuardrailBlock,
    TenantScopeMissing,
    TenantUnresolved,
    Unresolved,
)
from canonic.exc import Unreachable as UnreachableError
from canonic.semantic.models import Additivity, Measure, NormalizedType, Relationship

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence
    from datetime import datetime

    from canonic.compiler.query import SemanticQuery
    from canonic.contracts.models import FinalityRule, Guardrail, MaskingRule
    from canonic.contracts.principal import EffectivePolicy, TenantValue
    from canonic.contracts.resolver import ContractResolver
    from canonic.semantic.duration import Duration
    from canonic.semantic.models import Dimension, SemanticSource

    #: Alias/column -> masking strategy, resolved against one leaf's join tree
    #: (see :func:`_resolve_dim_mask`).
    DimMask = dict[tuple[str, str], MaskStrategy]


#: Scope-column types whose tenant values are compared as integers.
_NUMERIC_TENANT_TYPES = frozenset(
    {NormalizedType.INT, NormalizedType.DECIMAL, NormalizedType.FLOAT}
)
_FANOUT = frozenset({Relationship.ONE_TO_MANY, Relationship.MANY_TO_MANY})


_SQLITE_DATE_MOD_RE = re.compile(r"^([+-]?)\s*(\d+)\s+(\w+)$")


_SQLITE_DATE_TRUNC_RE = re.compile(r"^start of (day|week|month|year)$", re.IGNORECASE)


def _apply_sqlite_date_modifier(base: exp.Expression, modifier: str) -> exp.Expression | None:
    """Apply a single SQLite date() modifier to `base`; return None if unsupported."""
    trunc = _SQLITE_DATE_TRUNC_RE.match(modifier.strip())
    if trunc:
        return _func("DATE_TRUNC", exp.Literal.string(trunc.group(1).lower()), base)
    m = _SQLITE_DATE_MOD_RE.match(modifier.strip())
    if m:
        sign, num, unit = m.groups()
        interval = exp.Interval(this=exp.Literal.string(num), unit=exp.Var(this=unit.upper()))
        return (
            exp.Sub(this=base, expression=interval)
            if sign == "-"
            else exp.Add(this=base, expression=interval)
        )
    return None


def _rewrite_sqlite_date_modifiers(node: exp.Expression) -> exp.Expression:
    """Rewrite SQLite DATE('now', modifier, ...) → CURRENT_DATE with equivalent arithmetic.

    SQLite applies modifiers left-to-right, e.g. DATE('now', 'start of month', '-1 month')
    truncates to the current month, then subtracts one month.
    """
    if not isinstance(node, exp.Date):
        return node
    if not isinstance(node.this, exp.Literal) or node.this.name != "now":
        return node
    zone = node.args.get("zone")
    if zone is None:
        return node
    modifiers = [zone.name, *(e.name for e in node.args.get("expressions") or [])]
    result: exp.Expression = exp.CurrentDate()
    for modifier in modifiers:
        applied = _apply_sqlite_date_modifier(result, modifier)
        if applied is None:
            return node
        result = applied
    return result


# sqlglot builds many node classes dynamically, so mypy cannot see their inheritance
# from ``exp.Expression``. These thin wrappers cast at the boundary so the rest of the
# module stays strictly typed.
_PARSE_DIALECT: ContextVar[str | None] = ContextVar("canonic_parse_dialect", default=None)


@contextmanager
def parse_dialect(dialect: str) -> Iterator[None]:
    """Read authored ``expr``/filter SQL in *dialect* for the duration of the block.

    Authors write expressions in their connection's native syntax, so reading them with
    the same dialect they are rendered in round-trips them faithfully. sqlglot's default
    dialect rewrites JSON access, e.g. it drops the ``$`` from ``props->>'$current_url'``.
    A name no adapter knows is left to :func:`adapter_for` to reject, so the error order
    of an unsupported dialect does not change.
    """
    normalised = TYPE_TO_DIALECT.get(dialect, dialect)
    token = _PARSE_DIALECT.set(normalised if normalised in DIALECT_ADAPTERS else None)
    try:
        yield
    finally:
        _PARSE_DIALECT.reset(token)


@dataclass(frozen=True, slots=True)
class TimeShift:
    """One offset a metric is planned under: ``time_dimension`` moved forward by ``offset``.

    ``prefilters`` are predicates over the stored column, applied unshifted: a ``time_range``
    on the shifted column moved back by the offset, which keeps the scan as narrow as the
    unshifted query's.
    """

    time_dimension: str
    offset: Duration
    prefilters: tuple[str, ...] = ()


#: The offsets the metric being planned sits under, outermost first. Set by the offset
#: strategy around planning its base.
_TIME_SHIFTS: ContextVar[tuple[TimeShift, ...]] = ContextVar("canonic_time_shifts", default=())
#: The same offsets resolved for the leaf being built: ``(alias, column)`` to the offsets that
#: move it. Read where a dimension's value and a query filter are built, and nowhere else.
_SHIFTED: ContextVar[Mapping[tuple[str, str], _ShiftedColumn] | None] = ContextVar(
    "canonic_shifted_columns", default=None
)


@dataclass(frozen=True, slots=True)
class _ShiftedColumn:
    """The offsets one column of a leaf moves by, and whether it holds dates or timestamps."""

    offsets: tuple[Duration, ...]
    is_date: bool


@contextmanager
def time_shift(shift: TimeShift) -> Iterator[None]:
    """Plan everything inside the block shifted by ``shift``, on top of any enclosing one."""
    token = _TIME_SHIFTS.set((*_TIME_SHIFTS.get(), shift))
    try:
        yield
    finally:
        _TIME_SHIFTS.reset(token)


def current_time_shifts() -> tuple[TimeShift, ...]:
    """The offsets the metric being planned sits under, for a leaf to capture when planned."""
    return _TIME_SHIFTS.get()


#: The ``population_filter`` of every offset and derived metric the metric being planned sits
#: under, outermost first. Every leaf planned inside honors them next to its own.
_ENCLOSING_POPULATIONS: ContextVar[tuple[str, ...]] = ContextVar(
    "canonic_enclosing_populations", default=()
)


@contextmanager
def enclosing_population(population_filter: str | None) -> Iterator[None]:
    """Plan everything inside the block within ``population_filter``, when there is one.

    An offset or derived metric plans its base or inputs through the router, by their own kind,
    so its population cannot be handed down as an argument the way a ratio hands it to its
    components. Every leaf reads it from here instead, unshifted, like its own filter.
    """
    if population_filter is None:
        yield
        return
    token = _ENCLOSING_POPULATIONS.set((*_ENCLOSING_POPULATIONS.get(), population_filter))
    try:
        yield
    finally:
        _ENCLOSING_POPULATIONS.reset(token)


def current_enclosing_populations() -> tuple[str, ...]:
    """The population filters of the offset and derived metrics being planned, outermost first."""
    return _ENCLOSING_POPULATIONS.get()


@contextmanager
def shifted_columns(
    shifts: Sequence[TimeShift],
    owner: str,
    sources_by_name: dict[str, SemanticSource],
    alias_to_source: dict[str, str],
) -> Iterator[None]:
    """Resolve ``shifts`` against one leaf's join tree and apply them inside the block.

    Each offset's ``time_dimension`` is resolved from ``owner`` the way a requested dimension
    is, so each leaf of a ratio shifts its own column of that name. A dimension that does not
    resolve is reported like an unknown requested dimension.
    """
    token = _SHIFTED.set(_resolve_shifts(shifts, owner, sources_by_name, alias_to_source))
    try:
        yield
    finally:
        _SHIFTED.reset(token)


def _resolve_shifts(
    shifts: Sequence[TimeShift],
    owner: str,
    sources_by_name: dict[str, SemanticSource],
    alias_to_source: dict[str, str],
) -> dict[tuple[str, str], _ShiftedColumn]:
    resolved: dict[tuple[str, str], _ShiftedColumn] = {}
    for shift in shifts:
        found = _find_dimension(shift.time_dimension, sources_by_name, owner, alias_to_source)
        if found is None:
            raise UnreachableError(
                f"offset time_dimension {shift.time_dimension!r} is not declared on any "
                f"reachable source"
            )
        alias, dim = found
        source = sources_by_name[alias_to_source.get(alias, alias)]
        for column in dim.backing_columns():
            column_type = next((c.type for c in source.columns if c.name == column), None)
            earlier = resolved.get((alias, column))
            resolved[(alias, column)] = _ShiftedColumn(
                offsets=(*(earlier.offsets if earlier else ()), shift.offset),
                is_date=column_type is not NormalizedType.TIMESTAMP,
            )
    return resolved


@contextmanager
def unshifted() -> Iterator[None]:
    """Build the block on the stored columns, for predicates that describe rows, not periods."""
    token = _SHIFTED.set(None)
    try:
        yield
    finally:
        _SHIFTED.reset(token)


def _shift(expr: exp.Expression) -> exp.Expression:
    """``expr`` with every shifted column moved forward by its offsets."""
    shifted = _SHIFTED.get()
    if not shifted:
        return expr

    def transform(node: exp.Expression) -> exp.Expression:
        if not isinstance(node, exp.Column):
            return node
        column = shifted.get((node.table, node.name))
        if column is None:
            return node
        moved: exp.Expression = node.copy()
        for offset in column.offsets:
            moved = _active_adapter().date_add(
                moved, offset.count, offset.unit, as_date=column.is_date
            )
        return moved

    return expr.transform(transform)


def _active_adapter() -> DialectAdapter:
    """The adapter for the dialect being compiled (Postgres outside a :func:`parse_dialect` block)."""
    return DIALECT_ADAPTERS[_PARSE_DIALECT.get() or "postgres"]


def _parse(sql: str) -> exp.Expression:
    parsed = cast("exp.Expression", sqlglot.parse_one(sql, read=_PARSE_DIALECT.get()))
    return parsed.transform(_rewrite_sqlite_date_modifiers)


def _render_for_parse(expr: exp.Expression) -> str:
    """``expr`` as text that :func:`_parse` reads back, written in the dialect it is read in."""
    return expr.sql(dialect=_PARSE_DIALECT.get())


def _alias(expr: exp.Expression, name: str) -> exp.Expression:
    return cast("exp.Expression", exp.alias_(expr, name))


def _func(name: str, *args: exp.Expression) -> exp.Expression:
    return cast("exp.Expression", exp.func(name, *args))


class _ResolvedMetric:
    """A metric request bound to its canonical source and measure (stage 1)."""

    __slots__ = ("measure", "name", "source")

    def __init__(self, name: str, source: str, measure: Measure) -> None:
        self.name = name
        self.source = source
        self.measure = measure


def _dimension_output_names(dimensions: list[tuple[str, Dimension]]) -> list[str]:
    """Output column name for each requested dimension.

    Different join roles can resolve to dimensions sharing the same bare name (e.g.
    ``pickup.city`` and ``dropoff.city`` both name a ``city`` dimension on the same
    joined source). Aliasing both to bare ``city`` in the emitted SQL collapses them
    into a single column and corrupts the GROUP BY. Qualify with the role alias only
    when the bare name isn't unique within this dimension list.
    """
    counts: dict[str, int] = {}
    for _role, dim in dimensions:
        counts[dim.name] = counts.get(dim.name, 0) + 1
    return [dim.name if counts[dim.name] == 1 else f"{role}.{dim.name}" for role, dim in dimensions]


def _resolve_dimensions(
    query: SemanticQuery,
    sources_by_name: dict[str, SemanticSource],
    owner: str,
    alias_to_source: dict[str, str],
) -> list[tuple[str, Dimension]]:
    resolved: list[tuple[str, Dimension]] = []
    for name in query.dimensions:
        found = _find_dimension(name, sources_by_name, owner, alias_to_source)
        if found is None:
            reachable_sources = {
                src_name: sources_by_name[src_name]
                for src_name in set(alias_to_source.values())
                if src_name in sources_by_name
            }
            suggestions = _dimension_suggestions(name, reachable_sources)
            hint = f"; did you mean: {', '.join(suggestions)}" if suggestions else ""
            raise UnreachableError(
                f"dimension {name!r} is not declared on any reachable source{hint}",
                candidates=suggestions,
            )
        resolved.append(found)
    return resolved


def _denied_filter_columns(
    sources_by_name: dict[str, SemanticSource],
    effective_policy: EffectivePolicy,
) -> frozenset[tuple[str, str]]:
    """``(source, physical column)`` pairs backing a dimension the policy denies."""
    return frozenset(
        (src.name, column)
        for src in sources_by_name.values()
        for dim in src.dimensions
        if not effective_policy.dimension_allowed(dim.name)
        for column in dim.backing_columns()
    )


def _bind_filters(
    filters: list[str],
    sources_by_name: dict[str, SemanticSource],
    owner: str,
    alias_to_source: dict[str, str] | None = None,
    effective_policy: EffectivePolicy | None = None,
) -> tuple[list[exp.Expression], set[str]]:
    """Parse filter strings, qualify referenced names to their owning source alias.

    With ``effective_policy``, a filter that reads a column backing a denied dimension is
    rejected with the same ``UNREACHABLE`` shape as an unknown name. Comparing on the
    physical column, not the dimension name, closes the bypass of filtering on the raw
    column name or through a table qualifier. Otherwise ``WHERE customer_email = 'x'``
    would let a caller probe the value of a column it may not select.
    """
    denied = (
        _denied_filter_columns(sources_by_name, effective_policy)
        if effective_policy is not None
        else frozenset()
    )
    conditions: list[exp.Expression] = []
    used: set[str] = set()
    for raw in filters:
        parsed = _parse(raw)
        bound, sources = _qualify_columns(parsed, sources_by_name, owner, alias_to_source)
        for col in bound.find_all(exp.Column):
            alias = col.table
            if (((alias_to_source or {}).get(alias, alias)), col.name) in denied:
                raise UnreachableError(f"filter references unknown name {col.name!r}")
        conditions.append(_shift(bound))
        used |= sources
    return conditions, used


def _population_filter_conditions(
    population_filter: str | None,
    sources_by_name: dict[str, SemanticSource],
    owner: str,
    alias_to_source: dict[str, str] | None = None,
) -> list[exp.Expression]:
    """Parse population_filter and qualify its columns to ``owner`` (§4.5). Empty if None."""
    if not population_filter:
        return []
    parsed = _parse(population_filter)
    bound, _ = _qualify_columns(parsed, sources_by_name, owner, alias_to_source)
    return [bound]


def _combine_population_filters(*filters: str | None) -> str | None:
    """AND together a composite-level and a component-level population_filter (§4.5).

    Both the ratio metric itself and each of its numerator/denominator building blocks
    may declare a population_filter; a leaf must honor whichever of its own owner's
    filter and the composite's filter are present, not just one of the two.
    """
    present = [f for f in filters if f]
    if not present:
        return None
    return " AND ".join(f"({f})" for f in present)


@dataclass(frozen=True, slots=True)
class TenantScoping:
    """Per-leaf tenant predicates plus which sources they touched (SPEC-E12 §3 stage 2b)."""

    conditions: list[exp.Expression]
    scoped_sources: frozenset[str]
    shared_sources: frozenset[str]
    warnings: list[str] = field(default_factory=list)


def _tenant_literals(
    tenants: Sequence[TenantValue], column_type: NormalizedType | None, where: str
) -> list[TenantValue]:
    """The principal's tenants matched to the scope column's type, de-duplicated and ordered.

    An IdP delivers ``"4711"`` or ``4711`` regardless of how the warehouse column is typed, and
    strict engines reject a string against an integer column (and the reverse). So a numeric
    column gets integers and a string column gets strings; any other column type keeps the claim's
    own type. Matching happens before de-duplication, so ``4711`` and ``"4711"`` collapse into one.
    A value that cannot be an integer on a numeric column fails closed with
    :class:`TenantUnresolved` instead of reaching the warehouse as a cast error.
    """
    matched: set[TenantValue] = set()
    for value in tenants:
        if column_type in _NUMERIC_TENANT_TYPES:
            try:
                matched.add(int(value))
            except ValueError:
                raise TenantUnresolved(
                    f"tenant value {value!r} cannot be matched to the numeric column {where}"
                ) from None
        elif column_type is NormalizedType.STRING:
            matched.add(str(value))
        else:
            matched.add(value)
    return sorted(matched, key=tenant_sort_key)


def _tenant_predicate(alias: str, column: str, values: Sequence[TenantValue]) -> exp.Expression:
    """``alias.column = v`` for one value, ``alias.column IN (v1, v2, ...)`` for several.

    Built from AST literal nodes, never by parsing a string with a value interpolated into it, so
    a crafted tenant value is rendered (and escaped) as one literal and cannot extend the
    predicate.
    """
    literals = [
        exp.Literal.string(v) if isinstance(v, str) else exp.Literal.number(v) for v in values
    ]
    this = exp.column(column, table=alias)
    if len(literals) == 1:
        return cast("exp.Expression", exp.EQ(this=this, expression=literals[0]))
    return cast("exp.Expression", exp.In(this=this, expressions=literals))


def _scope_column_type(source: SemanticSource | None, column: str) -> NormalizedType | None:
    """The declared type of ``column`` on ``source``, or ``None`` if either is unknown."""
    if source is None:
        return None
    return next((c.type for c in source.columns if c.name == column), None)


def _tenant_conditions(
    resolver: ContractResolver,
    owner: str,
    join_edges: list[JoinEdge],
    alias_to_source: dict[str, str],
    tenants: tuple[TenantValue, ...],
    effective_policy: EffectivePolicy,
    sources_by_name: Mapping[str, SemanticSource],
) -> TenantScoping:
    """Stage 2b — inject a tenant predicate for every scoped source already in the leaf's
    join plan (AMENDMENT-tenant-scoping-rbac.md §3).

    Only the aliases the leaf actually joins are considered — ``[owner, *(e.alias for e in
    join_edges)]``, never the full ``alias_to_source`` map, which also holds every
    join-reachable-but-unjoined alias. Predicating an unjoined alias would emit SQL
    referencing a table with no FROM/JOIN clause. This is the mirror image of
    :func:`_guardrail_join_sources`: a guardrail predicate may *pull in* a join target,
    tenancy never does — it only ever narrows a join the query already needed.

    The predicate is an ``exp.EQ`` (one tenant) or ``exp.In`` (several) AST node holding the
    tenant values directly, never built by parsing an interpolated string, which is what closes
    S14 AC3 (a crafted filter or tenant value cannot escape its own predicate) by construction.
    Each scoped source gets the values matched to its own column type, see
    :func:`_tenant_literals`.

    A ``tenancy_exempt`` principal (§5, the platform-operator escape hatch) bypasses every
    check here — no predicate, no ``Undeclared`` enforcement — since that role is defined as
    the one sanctioned way to read across tenants.
    """
    if effective_policy.tenancy_exempt:
        return TenantScoping(conditions=[], scoped_sources=frozenset(), shared_sources=frozenset())

    conditions: list[exp.Expression] = []
    scoped: set[str] = set()
    shared: set[str] = set()
    warnings: list[str] = []
    for alias in (owner, *(edge.alias for edge in join_edges)):
        source_name = alias_to_source.get(alias, alias)
        resolution = resolver.tenancy_for(source_name)
        if isinstance(resolution, ScopeRule):
            # No principal tenant only happens under on_missing_principal: allow_unscoped
            # (a hard-missing tenant already raised TenantUnresolved in stage 0) — the
            # caller has already been warned once about serving unscoped in that case.
            if not tenants:
                continue
            values = _tenant_literals(
                tenants,
                _scope_column_type(sources_by_name.get(source_name), resolution.column),
                f"{source_name}.{resolution.column}",
            )
            conditions.append(_tenant_predicate(alias, resolution.column, values))
            scoped.add(source_name)
        elif isinstance(resolution, Shared):
            shared.add(source_name)
        else:
            assert isinstance(resolution, Undeclared)  # noqa: S101 — exhaustive over ScopeResolution
            policy = resolver.tenancy_policy
            assert policy is not None  # noqa: S101 — Undeclared only returned when a policy loaded
            if policy.undeclared_source is UndeclaredSource.WARN:
                warnings.append(
                    f"source {source_name!r} is declared in neither scoped_sources nor "
                    f"shared_sources of the tenancy policy; serving unfiltered under "
                    f"undeclared_source: warn"
                )
            else:
                raise TenantScopeMissing(
                    f"source {source_name!r} is declared in neither scoped_sources nor "
                    f"shared_sources of the tenancy policy"
                )
    return TenantScoping(
        conditions=conditions,
        scoped_sources=frozenset(scoped),
        shared_sources=frozenset(shared),
        warnings=warnings,
    )


def _block_or_warn(guardrail: Guardrail, *, candidates: Sequence[str] | None = None) -> str:
    """Raise GuardrailBlock for an error-severity guardrail; return a warning line for warn.

    Shared by the guardrail kinds whose enforcement is a genuine block-or-warn decision
    (min_trust, restrict_source, required_dimension): each calls this once its own condition
    for firing is met, and ``severity`` decides whether that is a hard stop or an entry
    appended to ``CompileResult.warnings``. ``mandatory_filter`` does not use this — its
    predicate is always injected regardless of severity; see :func:`_enforce_guardrails`.
    """
    if guardrail.severity is Severity.ERROR:
        raise GuardrailBlock(guardrail.rationale, candidates=candidates)
    return f"{guardrail.id}: {guardrail.rationale}"


def _query_references_dimension(
    entry_name: str,
    used_dims: set[str],
    filter_tokens: set[str],
) -> bool:
    """True when *entry_name* (bare, or ``alias.dim`` qualified) is grouped by or filtered on.

    The one definition of "referenced by the query" shared between the unused-dimension scan
    (``canonic.compiler.pipeline._related``) and required_dimension guardrail enforcement
    (``canonic.compiler.pipeline._enforce_required_dimension``), so the two checks cannot
    silently drift apart.
    """
    bare = entry_name.split(".")[-1]
    return entry_name in used_dims or bare in used_dims or bare in filter_tokens


@dataclass(frozen=True, slots=True)
class _GuardrailEnforcement:
    """Conditions, fired entries, and warnings from applying guardrails to one metric group."""

    conditions: list[exp.Expression] = field(default_factory=list)
    fired: list[FiredGuardrail] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _enforce_guardrails(
    metrics: list[_ResolvedMetric],
    resolver: ContractResolver,
    context: str | None,
    sources_by_name: dict[str, SemanticSource],
) -> _GuardrailEnforcement:
    """Stage 6: apply every guardrail matched by (source, measure) across ``metrics``.

    Only ``mandatory_filter`` guardrails act here, via ``guardrail.filter``: the predicate is
    always AND-ed into the WHERE regardless of severity, since mandatory_filter has no "block"
    action of its own, only "apply the filter" or "apply the filter and say so louder" —
    ``severity: warn`` adds a ``warnings[]`` entry, ``severity: error`` (the default) stays
    silent about it. Guardrails of other kinds matched here by source/measure (restrict_source,
    min_trust, required_dimension) are still recorded in ``fired`` for visibility, but are
    actually enforced by their own dedicated, context-gated checks elsewhere in the pipeline.
    """
    conditions: list[exp.Expression] = []
    fired: list[FiredGuardrail] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for m in metrics:
        for guardrail in resolver.guardrails_for(m.source, m.measure.name, context):
            if guardrail.id in seen:
                continue
            seen.add(guardrail.id)
            if guardrail.filter:
                parsed = _parse(guardrail.filter)
                bound, _ = _qualify_columns(parsed, sources_by_name, m.source)
                conditions.append(bound)
                if guardrail.severity is Severity.WARN:
                    warnings.append(f"{guardrail.id}: {guardrail.rationale}")
            fired.append(
                FiredGuardrail(
                    id=guardrail.id,
                    kind=str(guardrail.kind),
                    severity=guardrail.severity.value,
                    predicate=_guardrail_predicate(guardrail),
                    entities=_guardrail_entities(guardrail, m, sources_by_name),
                    declared_knowledge_refs=tuple(guardrail.knowledge_refs),
                )
            )
    return _GuardrailEnforcement(conditions=conditions, fired=fired, warnings=warnings)


def _guardrail_predicate(guardrail: Guardrail) -> str | None:
    """The filter or constraint a guardrail applies, as a caller should read it."""
    if guardrail.kind is GuardrailKind.MANDATORY_FILTER:
        return guardrail.filter
    if guardrail.kind is GuardrailKind.REQUIRED_DIMENSION:
        return f"group by or filter on {guardrail.dimension}"
    if guardrail.kind is GuardrailKind.RESTRICT_SOURCE and guardrail.restrict_to is not None:
        return f"source role = {guardrail.restrict_to.role}"
    if guardrail.kind is GuardrailKind.MIN_TRUST:
        return f"trust tier >= {guardrail.level}"
    return None


def _guardrail_entities(
    guardrail: Guardrail,
    metric: _ResolvedMetric,
    sources_by_name: dict[str, SemanticSource],
) -> tuple[str, ...]:
    """Fully qualified semantic entities a guardrail reads, in a stable order.

    The guarded measure, the columns of a ``mandatory_filter`` predicate (and the dimensions
    declared on those columns, since a page may refer to either), and the dimension of a
    ``required_dimension``. The names have the form ``connection.source.member``, the form
    knowledge pages use in ``sl_refs``. The bare source is left out on purpose: a page about a
    whole source would otherwise match every guardrail on it.
    """
    entities: dict[str, None] = {}

    def add(source: str, member: str) -> None:
        owner = sources_by_name.get(source)
        if owner is not None:
            entities[f"{owner.connection}.{source}.{member}"] = None

    add(metric.source, metric.measure.name)
    if guardrail.filter:
        entities.update(
            dict.fromkeys(filter_entities(guardrail.filter, metric.source, sources_by_name))
        )
    if guardrail.dimension:
        add(metric.source, guardrail.dimension.rsplit(".", 1)[-1])
    return tuple(entities)


def filter_entities(
    filter_sql: str, owner: str, sources_by_name: dict[str, SemanticSource]
) -> tuple[str, ...]:
    """Fully qualified semantic entities a filter reads, in a stable order.

    The columns of the predicate and the dimensions declared on those columns, since a page may
    refer to either, as ``connection.source.member``. ``owner`` is the source bare names resolve
    against. A filter that does not parse, or names something the sources do not have, reads no
    entities: this is for describing a contract, never for compiling it.
    """
    entities: dict[str, None] = {}
    try:
        bound, _ = _qualify_columns(_parse(filter_sql), sources_by_name, owner)
    except (sqlglot.errors.SqlglotError, UnreachableError):
        return ()
    for column in bound.find_all(exp.Column):
        source = sources_by_name.get(column.table)
        if source is None:
            continue
        entities[f"{source.connection}.{source.name}.{column.name}"] = None
        for dimension in source.dimensions:
            if dimension.column == column.name:
                entities[f"{source.connection}.{source.name}.{dimension.name}"] = None
    return tuple(entities)


def _guardrail_join_sources(
    sources_and_measures: Sequence[tuple[str, str]],
    resolver: ContractResolver,
    context: str | None,
    sources_by_name: dict[str, SemanticSource],
    alias_to_source: dict[str, str],
) -> set[str]:
    """Aliases a matched ``mandatory_filter`` guardrail's predicate reaches via join.

    Guardrails are enforced in Stage 6, after the join graph is planned in Stage 3. A
    guardrail whose filter reaches a dimension declared on a joined source rather than
    the metric's own source needs that source folded into the join plan up front, or the
    condition ``_enforce_guardrails`` later emits references an alias with no
    corresponding FROM/JOIN clause. Callers fold the result into the ``referenced`` set
    before calling :func:`canonic.compiler.joins.plan_joins`.
    """
    referenced: set[str] = set()
    seen: set[str] = set()
    for source, measure_name in sources_and_measures:
        for guardrail in resolver.guardrails_for(source, measure_name, context):
            if not guardrail.filter or guardrail.id in seen:
                continue
            seen.add(guardrail.id)
            parsed = _parse(guardrail.filter)
            _, used = _qualify_columns(parsed, sources_by_name, source, alias_to_source)
            referenced |= used
    return referenced


def _dimension_base_expr(source: str, dim: Dimension) -> exp.Expression:
    """The dimension's value before time bucketing: its column, its parsed ``expr``, or a JSON key.

    An ``expr`` is parsed and qualified to *source* the same way a measure expression is,
    so it renders per dialect and never splices caller text into the SQL. A ``json_path``
    is built from sqlglot nodes by the dialect adapter, from key segments rather than text.
    """
    if dim.expr is not None:
        return _shift(_qualify_to(_parse(dim.expr), source))
    assert dim.column is not None  # noqa: S101 — Dimension guarantees column xor expr
    column = exp.column(dim.column, table=source)
    if dim.json_path is not None:
        assert dim.type is not None  # noqa: S101
        return _active_adapter().json_value(column, dim.json_path, dim.type)
    return _shift(column)


def _dimension_expr(
    source: str,
    dim: Dimension,
    mask_strategy: MaskStrategy | None = None,
) -> exp.Expression:
    """Build the SELECT/GROUP-BY expression for a dimension (with time bucketing).

    ``mask_strategy``, when given, wraps the result per a role's ``masking`` rule
    (SPEC-E12 §1.2). It applies after granularity bucketing, so the same expression a
    caller sees in the SELECT list is what GROUP BY collapses on too — a masked
    dimension merging distinct underlying values into one output row is the intended
    effect of column masking, not a side effect to guard against.
    """
    col = _dimension_base_expr(source, dim)
    expr = _func("DATE_TRUNC", exp.Literal.string(dim.granularity), col) if dim.granularity else col
    if mask_strategy is not None:
        expr = _apply_mask(expr, mask_strategy)
    return expr


def _dim_mask_strategy(mask: DimMask, source: str, dim: Dimension) -> MaskStrategy | None:
    """The masking strategy that applies to *dim* on *source*, or ``None``.

    A derived dimension reads columns a masking rule may name, so it fails closed: if any
    column it reads is masked, the whole derived value is masked, not just a bare column.
    Columns are checked in sorted order so the choice is deterministic.
    """
    for column in sorted(dim.backing_columns()):
        strategy = mask.get((source, column))
        if strategy is not None:
            return strategy
    return None


def _apply_mask(expr: exp.Expression, strategy: MaskStrategy) -> exp.Expression:
    """Rewrite a column expression per a role's masking strategy (SPEC-E12 §1.2, Phase 7).

    Built from sqlglot expression nodes rather than a parsed string, the same discipline
    :func:`_tenant_conditions` follows for S14 AC3 — there is nothing caller-controlled in
    a masking rule, but the AST-node construction is also what lets sqlglot render each
    strategy correctly per dialect (``MD5``/``SUBSTRING`` syntax differs across engines).
    """
    if strategy is MaskStrategy.NULL:
        return cast("exp.Expression", exp.Null())
    if strategy is MaskStrategy.HASH:
        return _func("MD5", exp.cast(expr, "text"))
    assert strategy is MaskStrategy.PARTIAL  # noqa: S101 — exhaustive over MaskStrategy
    head = cast(
        "exp.Expression",
        exp.Substring(this=expr, start=exp.Literal.number(1), length=exp.Literal.number(2)),
    )
    return cast("exp.Expression", exp.Concat(expressions=[head, exp.Literal.string("***")]))


def _resolve_dim_mask(
    alias_to_source: dict[str, str],
    masking: tuple[MaskingRule, ...],
) -> DimMask:
    """Resolve a role's masking rules against one leaf's join aliases (SPEC-E12 §1.2).

    A masking rule names a canonical ``source.column``, never a join alias — the same
    convention ``tenancy.yaml``'s ``scoped_sources``/``shared_sources`` use — so a rule
    applies to every alias in this leaf's tree that resolves to that source, self-joins
    included. Returns an alias/column-keyed lookup so callers holding a
    ``(src, column)`` pair from :func:`_dim_mask_strategy`'s call sites need only a plain
    dict lookup.
    """
    if not masking:
        return {}
    by_column = {rule.column: rule.strategy for rule in masking}
    resolved: DimMask = {}
    for alias, source in alias_to_source.items():
        for column_key, strategy in by_column.items():
            source_name, sep, column = column_key.partition(".")
            if sep and source_name == source:
                resolved[(alias, column)] = strategy
    return resolved


def _measure_expr(source: str, measure: Measure) -> exp.Expression:
    """Parse a measure expression and qualify its bare columns to the source alias."""
    parsed = _parse(measure.expr)
    return _qualify_to(parsed, source)


def _from_and_joins(
    select: exp.Select,
    owner: str,
    join_edges: list[JoinEdge],
    sources_by_name: dict[str, SemanticSource],
) -> exp.Select:
    owner_table = sources_by_name[owner].table
    select = select.from_(_alias(exp.to_table(owner_table), owner))
    for edge in join_edges:
        target = sources_by_name[edge.join.to]
        on_ast = _parse(edge.on_sql)
        select = select.join(
            _alias(exp.to_table(target.table), edge.alias),
            on=on_ast,
            join_type="LEFT",
        )
    return select


def _build_simple(
    owner: str,
    metrics: list[_ResolvedMetric],
    dimensions: list[tuple[str, Dimension]],
    where_conditions: list[exp.Expression],
    join_edges: list[JoinEdge],
    sources_by_name: dict[str, SemanticSource],
    measure_aliases: list[str] | None = None,
    dim_mask: DimMask | None = None,
) -> exp.Select:
    """Single-SELECT emission for the no-fanout case (SPEC §4 step 7).

    Every metric projected here shares this SELECT's WHERE. That is safe because the
    compose step only ever puts metrics on the same leaf when their planned filters are
    identical (see :class:`canonic.compiler.compose.LeafKey`); metrics whose filters
    differ get their own leaf instead.

    ``measure_aliases``, when given, overrides each metric's output column name by index
    instead of the default ``m.measure.name`` (mirrors :func:`_build_deduped`).
    """
    select = exp.Select()
    projections: list[exp.Expression] = []
    group_exprs: list[exp.Expression] = []
    aliases = measure_aliases or [m.measure.name for m in metrics]
    mask = dim_mask or {}
    for (src, dim), name in zip(dimensions, _dimension_output_names(dimensions), strict=True):
        expr = _dimension_expr(src, dim, _dim_mask_strategy(mask, src, dim))
        projections.append(_alias(expr, name))
        group_exprs.append(expr)
    for i, m in enumerate(metrics):
        projections.append(_alias(_measure_expr(m.source, m.measure), aliases[i]))
    select = select.select(*projections)
    select = _from_and_joins(select, owner, join_edges, sources_by_name)
    if where_conditions:
        select = select.where(exp.and_(*where_conditions))
    if group_exprs:
        select = select.group_by(*group_exprs)
    return select


_DEDUP_ALIAS = "_base"
_ROW_ALIAS = "_row"


def _survives_repeated_rows(measure: Measure) -> bool:
    """Whether every aggregate in ``measure`` ignores row repetition, as min and max do."""
    aggregates = list(_parse(measure.expr).find_all(exp.AggFunc))
    return bool(aggregates) and all(isinstance(agg, exp.Min | exp.Max) for agg in aggregates)


def _require_grain(source: SemanticSource, metrics: Sequence[_ResolvedMetric]) -> None:
    """Refuse to deduplicate a source that does not say what makes its rows unique.

    Without grain columns the dedup falls back to a plain ``DISTINCT``, which also merges
    separate rows that happen to hold the same values and so returns a number that is too low.
    """
    if source.grain:
        return
    for m in metrics:
        if not _survives_repeated_rows(m.measure):
            raise FanoutUnsafe(
                f"measure {m.source}.{m.measure.name!r} needs its rows deduplicated because a "
                f"one_to_many/many_to_many join in this query multiplies them, but source "
                f"{source.name!r} declares no grain; add the columns that identify one row to "
                f"its grain, or request the measure without the fanning dimension or filter"
            )


def _build_dedup_inner(
    owner: str,
    dimensions: list[tuple[str, Dimension]],
    metrics: list[_ResolvedMetric],
    where_conditions: list[exp.Expression],
    join_edges: list[JoinEdge],
    sources_by_name: dict[str, SemanticSource],
    dim_mask: DimMask | None = None,
) -> exp.Select:
    """Inner half of the fanout-safe dedup: ``DISTINCT ON (owner grain)`` projecting
    dimensions + each measure's raw input columns, before any aggregation.

    Shared by :func:`_build_deduped` (single flat aggregate) and
    :func:`_build_finality_union` (one dedup per UNION branch) — SPEC §4 step 4, S3 AC1.
    """
    owner_source = sources_by_name[owner]
    _require_grain(owner_source, metrics)
    grain_cols = [exp.column(g, table=owner) for g in owner_source.grain]

    dim_names = _dimension_output_names(dimensions)
    inner = exp.Select()
    inner_projections: list[exp.Expression] = []
    measure_inputs: dict[str, exp.Expression] = {}
    mask = dim_mask or {}
    for (src, dim), name in zip(dimensions, dim_names, strict=True):
        inner_projections.append(
            _alias(_dimension_expr(src, dim, _dim_mask_strategy(mask, src, dim)), name)
        )
    for m in metrics:
        for input_col in _input_columns(m.measure):
            measure_inputs.setdefault(input_col, exp.column(input_col, table=m.source))
    for col_name in sorted(measure_inputs):
        inner_projections.append(_alias(measure_inputs[col_name], col_name))
    if not inner_projections:
        # ``count(*)`` reads no column, and a select list must not be empty.
        inner_projections.append(_alias(exp.Literal.number(1), _ROW_ALIAS))
    inner = inner.select(*inner_projections).distinct(*grain_cols)
    inner = _from_and_joins(inner, owner, join_edges, sources_by_name)
    if where_conditions:
        inner = inner.where(exp.and_(*where_conditions))
    return inner


def _build_deduped(
    owner: str,
    metrics: list[_ResolvedMetric],
    dimensions: list[tuple[str, Dimension]],
    where_conditions: list[exp.Expression],
    join_edges: list[JoinEdge],
    sources_by_name: dict[str, SemanticSource],
    measure_aliases: list[str] | None = None,
    dim_mask: DimMask | None = None,
) -> exp.Select:
    """Fanout-safe emission: dedup the measure grain in an inner ``DISTINCT ON`` subquery.

    A one→many / many→many join multiplies the measure source's rows; aggregating
    directly would inflate an additive sum. The inner query keeps one row per grain
    (Postgres ``DISTINCT ON``); the outer query aggregates over it (SPEC §4 step 4, S3 AC1).

    ``measure_aliases``, when given, overrides the outer projection's alias for each
    metric (by index) instead of the default ``m.measure.name``.
    """
    dim_names = _dimension_output_names(dimensions)
    inner = _build_dedup_inner(
        owner,
        dimensions,
        metrics,
        where_conditions,
        join_edges,
        sources_by_name,
        dim_mask=dim_mask,
    )

    # Outer: aggregate the deduped rows.
    outer = exp.Select()
    projections: list[exp.Expression] = []
    group_exprs: list[exp.Expression] = []
    aliases = measure_aliases or [m.measure.name for m in metrics]
    for name in dim_names:
        dim_col = exp.column(name, table=_DEDUP_ALIAS)
        projections.append(_alias(dim_col, name))
        group_exprs.append(dim_col)
    for i, m in enumerate(metrics):
        expr = _qualify_to(_parse(m.measure.expr), _DEDUP_ALIAS)
        projections.append(_alias(expr, aliases[i]))
    outer = outer.select(*projections).from_(_alias(inner.subquery(), _DEDUP_ALIAS))
    if group_exprs:
        outer = outer.group_by(*group_exprs)
    return outer


def _find_measure(source: SemanticSource, name: str) -> Measure | None:
    return next((m for m in source.measures if m.name == name), None)


def _reachable_from(
    owner: str,
    sources_by_name: dict[str, SemanticSource],
) -> set[str]:
    """BFS over declared joins from owner; returns all transitively reachable source names.

    Does not include ``owner`` itself so callers can distinguish
    "on the owner" from "reachable via join" cleanly.
    """
    reachable: set[str] = set()
    frontier = [owner]
    visited: set[str] = {owner}
    while frontier:
        node = frontier.pop()
        source = sources_by_name.get(node)
        if source is None:
            continue
        for join in source.joins:
            if join.to not in visited:
                visited.add(join.to)
                reachable.add(join.to)
                frontier.append(join.to)
    return reachable


def _dim_matches(dim: Dimension, name: str) -> bool:
    """True when *name* matches a dimension by canonical name or any declared alias."""
    return dim.name == name or name in dim.aliases


def _dimension_suggestions(name: str, sources_by_name: dict[str, SemanticSource]) -> list[str]:
    """Fuzzy-match *name* against all dimension names, labels, and aliases across sources."""
    import difflib

    token_to_canonical: dict[str, str] = {}
    for src in sources_by_name.values():
        for dim in src.dimensions:
            token_to_canonical[dim.name.lower()] = dim.name
            for alias in dim.aliases:
                token_to_canonical[alias.lower()] = dim.name
            if dim.label:
                token_to_canonical[dim.label.lower()] = dim.name
    matches = difflib.get_close_matches(name.lower(), token_to_canonical, n=5, cutoff=0.5)
    seen: set[str] = set()
    result: list[str] = []
    for m in matches:
        canonical = token_to_canonical[m]
        if canonical not in seen:
            seen.add(canonical)
            result.append(canonical)
    return result


def _find_dimension(
    name: str,
    sources_by_name: dict[str, SemanticSource],
    owner: str | None = None,
    alias_to_source: dict[str, str] | None = None,
) -> tuple[str, Dimension] | None:
    # Handle qualified references like "pickup.city".
    if "." in name:
        role, dim_name = name.split(".", 1)
        if alias_to_source is None or role not in alias_to_source:
            return None
        src_name = alias_to_source[role]
        source = sources_by_name.get(src_name)
        if source is None:
            return None
        dim = next((d for d in source.dimensions if _dim_matches(d, dim_name)), None)
        if dim is None:
            return None
        return (role, dim)

    if owner is not None:
        # Priority 1: the metric's owning source wins unconditionally.
        owner_source = sources_by_name.get(owner)
        if owner_source is not None:
            for dim in owner_source.dimensions:
                if _dim_matches(dim, name):
                    return owner, dim

        # Priority 2: search join-reachable aliases for the dimension.
        if alias_to_source is not None:
            reachable: dict[str, str] = {
                alias: src for alias, src in alias_to_source.items() if alias != owner
            }
        else:
            reachable = {src: src for src in _reachable_from(owner, sources_by_name)}

        candidates: list[tuple[str, Dimension]] = []
        for alias in sorted(reachable):
            reachable_src_name = reachable[alias]
            reachable_src = sources_by_name.get(reachable_src_name)
            if reachable_src is None:
                continue
            for dim in reachable_src.dimensions:
                if _dim_matches(dim, name):
                    candidates.append((alias, dim))
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            qualified = [f"{alias}.{dim.name}" for alias, dim in candidates]
            raise Ambiguous(
                f"dimension {name!r} is present on multiple join-reachable sources; "
                f"qualify explicitly",
                candidates=qualified,
            )
        return None

    # No owner: fall back to alphabetical scan (preserves behaviour for callers without context).
    for src in sorted(sources_by_name):
        for dim in sources_by_name[src].dimensions:
            if _dim_matches(dim, name):
                return src, dim
    return None


def _bind_name(
    name: str,
    sources_by_name: dict[str, SemanticSource],
    owner: str | None = None,
    alias_to_source: dict[str, str] | None = None,
) -> tuple[str, str] | None:
    """Resolve a bare name to ``(alias, physical_column)`` — dimension first, then column.

    Prioritizes the owner source when resolving columns to avoid ambiguity;
    a distinct_on column should resolve to the metric's owning source if present.
    """
    dim = _find_dimension(name, sources_by_name, owner, alias_to_source)
    if dim is not None and dim[1].column is not None and dim[1].json_path is None:
        return dim[0], dim[1].column

    # Priority 1: check the owner source first (if provided).
    if owner is not None:
        owner_source = sources_by_name.get(owner)
        if owner_source is not None and any(c.name == name for c in owner_source.columns):
            return owner, name

    # Priority 2: check other sources (sorted for determinism).
    for src in sorted(sources_by_name):
        if src == owner:
            continue  # already checked above
        if any(c.name == name for c in sources_by_name[src].columns):
            return src, name
    return None


def _qualify_columns(
    expr: exp.Expression,
    sources_by_name: dict[str, SemanticSource],
    owner: str | None = None,
    alias_to_source: dict[str, str] | None = None,
) -> tuple[exp.Expression, set[str]]:
    """Qualify each bare column in a filter to its owning source alias + physical column.

    A role-qualified name (``EventDate.month_start``) resolves like a bare one: a dimension
    binds to its backing column or inlines its expression, and a physical column of the
    role's source passes through. With ``alias_to_source`` a qualified name that is neither
    is refused, so it never reaches the warehouse as a column that does not exist.
    """
    used: set[str] = set()

    def derived_expr(alias: str, dim: Dimension) -> exp.Expression:
        # A derived dimension has no column to bind to, so a filter on its name
        # inlines the expression itself (without time bucketing, like a column dim).
        used.add(alias)
        return exp.paren(_dimension_base_expr(alias, dim), copy=False)

    def qualified(node: exp.Column) -> exp.Expression:
        role = node.table
        used.add(role)
        if alias_to_source is None or node.db:
            return node
        found = _find_dimension(f"{role}.{node.name}", sources_by_name, owner, alias_to_source)
        if found is not None:
            alias, dim = found
            if dim.is_derived:
                return derived_expr(alias, dim)
            if dim.column is not None:
                return exp.column(dim.column, table=alias)
            return node
        source = sources_by_name.get(alias_to_source.get(role, role))
        if source is None:
            raise UnreachableError(f"filter references unknown role {role!r}")
        if not any(c.name == node.name for c in source.columns):
            suggestions = _dimension_suggestions(node.name, {source.name: source})
            hint = f"; did you mean: {', '.join(suggestions)}" if suggestions else ""
            raise UnreachableError(
                f"filter references unknown name {node.name!r} on {role!r}{hint}",
                candidates=suggestions,
            )
        return node

    def transform(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Column):
            if node.table:
                return qualified(node)
            derived = _find_dimension(node.name, sources_by_name, owner, alias_to_source)
            if derived is not None and derived[1].is_derived:
                return derived_expr(*derived)
            binding = _bind_name(node.name, sources_by_name, owner, alias_to_source)
            if binding is None:
                raise UnreachableError(f"filter references unknown name {node.name!r}")
            src_or_alias, col = binding
            used.add(src_or_alias)
            return exp.column(col, table=src_or_alias)
        return node

    return expr.transform(transform), used


def _qualify_to(expr: exp.Expression, alias: str) -> exp.Expression:
    """Qualify every bare column in an expression to a single source alias."""

    def transform(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Column) and not node.table:
            return exp.column(node.name, table=alias)
        return node

    return expr.transform(transform)


def _input_columns(measure: Measure) -> list[str]:
    """The column names a measure expression reads (e.g. ``amount`` for ``sum(amount)``)."""
    parsed = _parse(measure.expr)
    return sorted({c.name for c in parsed.find_all(exp.Column)})


def _freshness(source: SemanticSource) -> SourceFreshness:
    last = source.meta.last_validated_at
    return SourceFreshness(
        source=source.name,
        last_validated_at=last.isoformat() if last is not None else None,
        stale=False,
    )


_TIME_TYPES = frozenset({NormalizedType.DATE, NormalizedType.TIMESTAMP})


def _find_time_dim_name(
    dimensions: list[tuple[str, Dimension]],
    sources_by_name: dict[str, SemanticSource],
    alias_to_source: dict[str, str] | None = None,
) -> str | None:
    """Return the name of the first DATE/TIMESTAMP dimension in the query, or None."""
    for alias_or_src, dim in dimensions:
        src_name = (alias_to_source or {}).get(alias_or_src, alias_or_src)
        source = sources_by_name.get(src_name)
        if source is None:
            continue
        if dim.value_type(source.columns) in _TIME_TYPES:
            return dim.name
    return None


def _requalify_source(
    expr: exp.Expression,
    old_source: str,
    new_source: str,
) -> exp.Expression:
    """Replace every column table reference that equals old_source with new_source."""

    def _transform(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Column) and node.table == old_source:
            return exp.column(node.name, table=new_source)
        return node

    return expr.transform(_transform)


def _build_finality_union(
    rule: FinalityRule,
    query_metrics: list[_ResolvedMetric],
    dimensions: list[tuple[str, Dimension]],
    where_conditions: list[exp.Expression],
    sources_by_name: dict[str, SemanticSource],
    watermark_dt: datetime,
    time_dim_name: str,
    original_owner: str,
    measure_aliases: list[str] | None = None,
    masking: tuple[MaskingRule, ...] = (),
    shifts: Sequence[TimeShift] = (),
) -> exp.Expression:
    """Build a UNION ALL over finality realizations (SPEC-E5-E15 stage 5).

    Each branch selects from one realization source, gated by the watermark on the time
    dimension column, and projects an ``is_final`` boolean marker.  All WHERE conditions
    from the original owner (user filters, guardrails, population filters) are re-qualified
    to each branch source — this is valid because both sources share the same column/
    dimension schema.

    ``measure_aliases`` overrides each metric's measure projection alias by index; used
    when a leaf's output column name differs from the measure name.
    """
    from canonic.contracts.finality import watermark_to_iso

    # Any table alias referenced by the incoming WHERE conditions (filters, guardrails,
    # population filters) must also be joined in each branch — they get re-qualified onto
    # the branch below but not re-planned, so their source tables need to already be there.
    where_source_aliases = {
        col.table for cond in where_conditions for col in cond.find_all(exp.Column) if col.table
    }

    watermark_iso = watermark_to_iso(watermark_dt)
    watermark_lit = cast(
        "exp.Expression",
        exp.Cast(
            this=exp.Literal.string(watermark_iso),
            to=exp.DataType.build("TIMESTAMPTZ"),
        ),
    )

    dim_names = _dimension_output_names(dimensions)

    branches: list[exp.Select] = []
    for realization in rule.realizations:
        src_name = realization.source
        source = sources_by_name.get(src_name)
        if source is None:
            raise Unresolved(
                f"finality realization source {src_name!r} is not in the loaded sources"
            )

        # Resolve the metric's measure on this realization source.
        branch_metrics: list[_ResolvedMetric] = []
        for m in query_metrics:
            measure = _find_measure(source, m.measure.name)
            if measure is None:
                raise Unresolved(
                    f"finality realization source {src_name!r} does not declare measure "
                    f"{m.measure.name!r} required by metric {m.name!r}"
                )
            branch_metrics.append(_ResolvedMetric(name=m.name, source=src_name, measure=measure))

        # Resolve dimensions with join-awareness (dimensions may live on joined sources).
        branch_alias_to_source = build_alias_tree(src_name, sources_by_name)
        branch_dim_mask = _resolve_dim_mask(branch_alias_to_source, masking)
        # An offset moves this branch's own column of the time dimension, not the owner's.
        shift_token = (
            _SHIFTED.set(_resolve_shifts(shifts, src_name, sources_by_name, branch_alias_to_source))
            if shifts
            else None
        )
        branch_dims: list[tuple[str, Dimension]] = []
        for _orig, dim in dimensions:
            resolved = _find_dimension(
                dim.name, sources_by_name, owner=src_name, alias_to_source=branch_alias_to_source
            )
            if resolved is None:
                raise UnreachableError(
                    f"finality realization source {src_name!r} does not declare "
                    f"dimension {dim.name!r}"
                )
            branch_dims.append(resolved)

        # Plan joins needed for non-owner dimensions, plus non-owner filter/guardrail
        # sources (WHERE conditions are re-qualified onto this branch below, so any
        # table they reference must be joined here too).
        needed_targets = {
            branch_alias_to_source[alias]
            for alias, _ in branch_dims
            if alias != src_name and alias in branch_alias_to_source
        }
        needed_targets |= {
            branch_alias_to_source[alias]
            for alias in where_source_aliases
            if alias != src_name and alias in branch_alias_to_source
        }
        branch_join_edges: list[JoinEdge] = (
            plan_joins(src_name, needed_targets, sources_by_name) if needed_targets else []
        )

        # Find the gate column (time dimension backing column on this source).
        gate_col: exp.Expression | None = None
        for _src, dim in branch_dims:
            if dim.name == time_dim_name:
                # The watermark describes stored rows, so it is compared before any offset.
                with unshifted():
                    gate_col = _dimension_base_expr(src_name, dim)
                break
        if gate_col is None:
            raise UnreachableError(
                f"could not resolve time dimension {time_dim_name!r} on source {src_name!r}"
            )

        # Build gate and is_final marker.
        if realization.role == "final":
            gate: exp.Expression = cast(
                "exp.Expression", exp.LTE(this=gate_col, expression=watermark_lit)
            )
            is_final_val: exp.Expression = cast("exp.Expression", exp.true())
        else:
            gate = cast("exp.Expression", exp.GT(this=gate_col, expression=watermark_lit))
            is_final_val = cast("exp.Expression", exp.false())

        # Re-qualify all shared WHERE conditions from original_owner to this branch source.
        branch_where = [
            _requalify_source(cond, original_owner, src_name) for cond in where_conditions
        ]
        branch_where.append(gate)

        # Fanout analysis is per branch: each realization plans its own joins above
        # (branch_join_edges), and a realization's join topology to the requested
        # dimensions can differ from the other realizations' — and from the caller's
        # already-checked owner topology — so a branch can fan out even when the outer
        # query didn't (SPEC §4 step 4, S3 AC1).
        branch_fanout = any(edge.join.relationship in _FANOUT for edge in branch_join_edges)
        if branch_fanout:
            non_additive = [
                m for m in branch_metrics if m.measure.additivity is not Additivity.ADDITIVE
            ]
            if non_additive:
                bad = non_additive[0]
                raise FanoutUnsafe(
                    f"measure {bad.source}.{bad.measure.name!r} is "
                    f"{bad.measure.additivity.value} and a one_to_many/many_to_many join "
                    f"needed to reach the requested dimensions on realization {src_name!r} "
                    f"would multiply its rows and corrupt the aggregate"
                )

        select = exp.Select()
        projections: list[exp.Expression] = []
        group_exprs: list[exp.Expression] = []
        if branch_fanout:
            # Dedup this branch's own grain before aggregating (mirrors _build_deduped).
            inner = _build_dedup_inner(
                src_name,
                branch_dims,
                branch_metrics,
                branch_where,
                branch_join_edges,
                sources_by_name,
                dim_mask=branch_dim_mask,
            )
            for name in dim_names:
                dim_col = exp.column(name, table=_DEDUP_ALIAS)
                projections.append(_alias(dim_col, name))
                group_exprs.append(dim_col)
            for i, m in enumerate(branch_metrics):
                col_alias = measure_aliases[i] if measure_aliases else m.measure.name
                expr = _qualify_to(_parse(m.measure.expr), _DEDUP_ALIAS)
                projections.append(_alias(expr, col_alias))
            projections.append(_alias(is_final_val, "is_final"))
            select = select.select(*projections).from_(_alias(inner.subquery(), _DEDUP_ALIAS))
        else:
            for (b_src, dim), name in zip(branch_dims, dim_names, strict=True):
                expr = _dimension_expr(b_src, dim, _dim_mask_strategy(branch_dim_mask, b_src, dim))
                projections.append(_alias(expr, name))
                group_exprs.append(expr)
            for i, m in enumerate(branch_metrics):
                col_alias = measure_aliases[i] if measure_aliases else m.measure.name
                projections.append(_alias(_measure_expr(m.source, m.measure), col_alias))
            projections.append(_alias(is_final_val, "is_final"))
            select = select.select(*projections)
            select = _from_and_joins(select, src_name, branch_join_edges, sources_by_name)
            if branch_where:
                select = select.where(exp.and_(*branch_where))
        if group_exprs:
            select = select.group_by(*group_exprs)
        branches.append(select)
        if shift_token is not None:
            _SHIFTED.reset(shift_token)

    if not branches:
        raise UnreachableError("finality rule has no realizations to build from")

    combined: exp.Select | exp.Union = branches[0]
    for branch in branches[1:]:
        combined = combined.union(branch, distinct=False)
    return combined
