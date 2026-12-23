"""Diagnostic presentation of the maintenance and overrun facts, and the relay relations."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .graph_read import LensResult

COMMUNICATION_LENS = "lens.communication"
_MAINTENANCE = "thermal.status.maintenance"
_DHW_OVERRUN = "thermal.dhw.one_time_overrun"
_OVERRUN_PREFIX = "thermal.overrun."


def diagnostic_icon(element_id: str) -> str | None:
    """Return the icon of a maintenance or overrun fact; None for every other element."""
    if element_id == _MAINTENANCE:
        return "mdi:wrench-clock"
    if element_id == _DHW_OVERRUN or element_id.startswith(_OVERRUN_PREFIX):
        return "mdi:timer-play-outline"
    return None


def present_diagnostic(entity: object, element_id: str) -> None:
    """Make the shared sensor of a maintenance or overrun fact a diagnostic entity."""
    icon = diagnostic_icon(element_id)
    if icon is not None:
        from homeassistant.const import EntityCategory

        entity._attr_entity_category = EntityCategory.DIAGNOSTIC
        entity._attr_icon = icon


def relay_relations(lenses: Mapping[str, LensResult]) -> list[dict[str, str]]:
    """Return the relay relations that the reply of the communication lens contains."""
    lens = lenses.get(COMMUNICATION_LENS)
    return [] if lens is None else [
        {"from": edge.from_resource, "to": edge.to_resource, "state": edge.state}
        for edge in lens.relations if edge.core_type == "relays"]
