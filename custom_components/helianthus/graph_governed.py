"""The part of an M2M entity that the served graph decides."""

from __future__ import annotations

from typing import Any

from homeassistant.helpers import device_registry as dr


def join_device(entity, entry_id: str) -> None:
    """Move an added entity to the device that it reports now."""
    from homeassistant.helpers import entity_registry as er

    entry = entity.registry_entry
    if entry is None:
        return
    device = dr.async_get(entity.hass).async_get_or_create(
        config_entry_id=entry_id, **entity.device_info)
    if entry.device_id != device.id:
        er.async_get(entity.hass).async_update_entity(entry.entity_id, device_id=device.id)


class GraphGovernedEntity:
    """An M2M entity that keeps the graph's admission and device for its element.

    ``follow_graph`` gives it the shared sensor of the same unique ID, which
    is then not added to Home Assistant. Without one, the entity decides alone.
    """

    _graph: Any = None
    _added = False
    _joined: Any = None

    def follow_graph(self, sensor) -> None:
        self._graph = sensor
        if self._added:
            self._attach_graph()
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._added = True
        if self._graph is not None:
            self._attach_graph()

    def _attach_graph(self) -> None:
        self.async_on_remove(self._graph.coordinator.async_add_listener(self._graph_updated))
        self._join_graph_device()

    def _graph_updated(self) -> None:
        if self.device_info["identifiers"] != self._joined:
            self._join_graph_device()
        self.async_write_ha_state()

    def _join_graph_device(self) -> None:
        """Move an entity that was added before the graph named its current device."""
        self._joined = self.device_info["identifiers"]
        join_device(self, self._entry_id)

    @property
    def graph_withheld(self) -> bool:
        return self._graph is not None and self._graph.withheld

    @property
    def available(self) -> bool:
        return not self.graph_withheld and bool(getattr(super(), "available", True))

    @property
    def device_info(self):
        return self._device.device_info() if self._graph is None else self._graph.device_info
