"""Which data variables a run loads: the declared types, then the inferred ones.

The declared types come from `[data] types`. A type is inferred when a part of the
project reads it: a geology zone of the domain, a stream or ocean boundary, a lake, a
section that reads data families (the soil reservoir reads precipitation and etp), or a
soil map section written without its type. The planner receives plain names, never the
sections of the model, so the data layer does not read the model.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from hydromodpy.errors import ConfigError

LAKE_FAMILIES = ("lake_geometry", "lake_abacus", "lake_inflow", "lake_withdrawal")
"""Lake data the model reads: geometry and abacus build the lake, inflow and withdrawal force it."""

SOIL_MAPS = ("impervious", "curve_number", "infiltration_ratio")
"""Soil maps a written [data.<map>] section loads without listing it in types."""


@dataclass(frozen=True)
class Plan:
    """The variables of a run, declared first, and why each inferred one is there."""

    declared: tuple[str, ...]
    inferred: tuple[str, ...] = ()
    reasons: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def types(self) -> tuple[str, ...]:
        return self.declared + self.inferred


def _tokens(values: Iterable[str] | None) -> set[str]:
    return {str(v).strip().lower() for v in values or () if str(v).strip()}


def plan(
    types: Iterable[str],
    written: Iterable[str] = (),
    *,
    zone_ids: Iterable[str] = (),
    providers: Iterable[str] = (),
    requested_supports: Iterable[str] | None = None,
    active_bc: Iterable[str] = (),
    families_read_by: Mapping[str, Iterable[str]] | None = None,
    strict: bool = False,
) -> Plan:
    """Declared types plus the inferred ones, with their reasons, in the order of the v2.

    `written` names the [data.<variable>] sections the project writes. In strict mode an
    inferred type (geology aside) needs its section, otherwise the run is refused.
    """
    declared = tuple(types)
    explicit = set(declared)
    inferred: list[str] = []
    reasons: dict[str, list[str]] = {}

    def add(name: str, reason: str) -> None:
        if name in explicit:
            return
        if name not in inferred:
            inferred.append(name)
        if reason not in reasons.setdefault(name, []):
            reasons[name].append(reason)

    needed = requested_supports is None or bool(_tokens(requested_supports))
    if needed and "geology" in _tokens(providers):
        add("geology", "inferred from domain.supports provider='geology'")
    elif needed and "geology" in _tokens(zone_ids):
        add("geology", "inferred from domain.zone_ids containing 'geology'")
    bc = _tokens(active_bc)
    if "stream" in bc:
        add("hydrography", "inferred from [flow.bc.stream]")
    if "ocean" in bc:
        add("oceanic", "inferred from [flow.bc.ocean]")
    if "lake" in bc:
        for family in LAKE_FAMILIES:
            add(family, "inferred from [flow.sinks_sources.lakes]")
    for section, families in (families_read_by or {}).items():
        for family in families:
            add(family, f"inferred from {section}")
    sections = set(written)
    for family in ("soil_capacity", *SOIL_MAPS):
        if family in sections:
            add(
                family,
                f"inferred from [data.{family}] beside [flow.sinks_sources.recharge.soil]",
            )
    if strict:
        missing = [t for t in inferred if t != "geology" and t not in sections]
        if missing:
            raise ConfigError(
                "data.inference_mode='strict' requires explicit data sections "
                f"for inferred types: {', '.join(missing)}.",
                code="E101",
            )
    return Plan(declared, tuple(inferred), {k: tuple(v) for k, v in reasons.items()})
