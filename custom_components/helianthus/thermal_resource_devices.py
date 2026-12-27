"""Heating devices: one per graph resource, joined to the devices of the eBUS records.

A native eBUS record names its resource in its own ``resource_id`` member. That
member is the only join. The device of such a record keeps its identifiers and
gains the identifier of the resource; a device that an earlier release
registered for the same resource alone is merged into it. The parent of a
heating device is the thermal system that groups its resource.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from homeassistant.helpers import device_registry as dr

from .asset_device import AssetDevice, equipment_device
from .const import DOMAIN
from .device_ids import circuit_identifier, cylinder_identifier, dhw_identifier, zone_identifier
from .resource_identity import is_resource_device_of, resource_device_identifier
from .thermal_lens_entities import BOILER_RECORD, HEATING_KINDS, SYSTEM_RECORD, THERMAL_SYSTEM, NativeRecord, lists_heating

if TYPE_CHECKING:
    from homeassistant.helpers.device_registry import DeviceInfo

    from .device_ids import DeviceIdentifier
    from .entry_runtime import HelianthusRuntime
    from .graph_read import LensResult, Resource
    from .semantic_snapshot_coordinator import SemanticRead

HIERARCHY_LENS = "lens.installation_hierarchy"


class JoinedDevice(AssetDevice):
    """The device of a native record, addressed by the resource it was joined to.

    Its name, model and manufacturer stay those that the native setup registers.
    """

    def device_info(self) -> DeviceInfo:
        return dr.DeviceInfo(identifiers={self.identifier})


def native_device(data: HelianthusRuntime, entry_id: str, record: NativeRecord) -> DeviceIdentifier | None:
    """Return the identifier of the device that shows one native record."""
    root, key = record
    identities = data.identities
    if root == "zones":
        parent = (data.listeners.zone_parent_device_ids or {}).get(key)
        if parent is not None or key in (data.listeners.unresolved_zone_ids or ()):
            return parent
        return identities.regulator_device_id or identities.adapter_device_id
    if root == "circuits":
        return circuit_identifier(entry_id, key)
    if root == "cylinders":
        return cylinder_identifier(entry_id, key)
    if root == "dhw":
        return dhw_identifier(entry_id)
    return identities.regulator_device_id if root == "system" else identities.boiler_device_id


def _current(lenses: Iterable[LensResult]) -> dict[str, Resource]:
    return {item.resource.resource_id: item.resource for lens in lenses for item in lens.resources
            if item.resource.state == "current"}


def _groups(hierarchy: LensResult | None, resources: Mapping[str, Resource]) -> dict[str, str]:
    """Return the one thermal system that groups each heating resource."""
    systems: dict[str, set[str]] = defaultdict(set)
    for edge in () if hierarchy is None else hierarchy.relations:
        if (edge.in_plane is not True or edge.state != "qualified"
                or edge.coherence != "coherent" or edge.core_type != "groups"):
            continue
        if edge.orientation == "as_core":
            system, member = edge.from_resource, edge.to_resource
        elif edge.orientation == "inverse":
            system, member = edge.to_resource, edge.from_resource
        else:
            continue
        if system != member and system in resources and member in resources and resources[system].kind == THERMAL_SYSTEM:
            systems[member].add(system)
    return {member: next(iter(found)) for member, found in systems.items() if len(found) == 1}


def _controller(system: Resource, resources: Mapping[str, Resource]) -> Resource | None:
    """Return the equipment that the anchor of a thermal system names as its controller."""
    parent = resources.get(system.anchor_parent or "")
    if parent is None or parent.anchor_class != "equipment" or parent.kind != "resource.equipment":
        return None
    return parent


class HeatingDevices:
    """Join native devices to their resources and place every heating device in the hierarchy."""

    def __init__(self, data: HelianthusRuntime, entry_id: str, hass: Any) -> None:
        self._data = data
        self._entry_id = entry_id
        self._hass = hass
        self._resources: dict[str, Resource] = {}
        # Identifier of a heating resource -> identifier of its parent, if it has one.
        self._placed: dict[tuple[str, str], tuple[str, str] | None] = {}

    def _identifier(self, resource_id: str) -> tuple[str, str]:
        return resource_device_identifier(self._entry_id, resource_id)

    def join(self, read: SemanticRead) -> None:
        """Give each native device its resource identifier, then its parent in the hierarchy."""
        self._resources, self._placed = {}, {}
        if not lists_heating(read.listing):
            return
        resources = _current((read.composition, *read.lenses.values()))
        parents = _groups(read.lenses.get(HIERARCHY_LENS), resources)
        for resource in list(resources.values()):
            controller = _controller(resource, resources) if resource.kind == THERMAL_SYSTEM else None
            if controller is not None:
                self._placed[self._identifier(controller.resource_id)] = None
                parents.setdefault(resource.resource_id, controller.resource_id)
        self._resources = {key: item for key, item in resources.items() if item.kind in HEATING_KINDS}
        for entry in read.listing.resources:
            if entry.kind in HEATING_KINDS:
                parent = parents.get(entry.resource_id)
                self._placed[self._identifier(entry.resource_id)] = None if parent is None else self._identifier(parent)
        joined = self._native_joins(read, resources)
        self._split_shared_zone_devices(read, joined)
        for identifier, native in joined.items():
            self._merge(identifier, native)
        self.link_devices()

    def link_devices(self) -> None:
        """Apply the hierarchy after discovering any new graph-only parents."""
        for identifier in self._placed:
            self._link(identifier)

    def _native_joins(
        self, read: SemanticRead, resources: Mapping[str, Resource],
    ) -> dict[tuple[str, str], DeviceIdentifier]:
        joined = {}
        kinds = {entry.resource_id: entry.kind for entry in read.listing.resources}
        for record, resource_id in (read.native or {}).items():
            if record == BOILER_RECORD and kinds.get(resource_id) != "resource.heat_generator":
                continue
            if record[0] == "zones" and kinds.get(resource_id) != "resource.zone":
                continue
            native = native_device(self._data, self._entry_id, record)
            if native is None:
                continue
            joined[self._identifier(resource_id)] = native
            system = resources.get(resource_id)
            controller = _controller(system, resources) if system is not None and record == SYSTEM_RECORD else None
            if controller is not None:
                joined[self._identifier(controller.resource_id)] = native
        return joined

    def _split_shared_zone_devices(
        self, read: SemanticRead, joined: dict[DeviceIdentifier, DeviceIdentifier],
    ) -> None:
        """Give a zone its own device when linking its native device would affect another resource."""
        registry = dr.async_get(self._hass)
        identities = self._data.identities
        shared = {identities.regulator_device_id, identities.adapter_device_id, identities.boiler_device_id, None}
        radio_hosts = Counter((self._data.listeners.zone_parent_device_ids or {}).values())
        shared.update(host for host, count in radio_hosts.items() if count > 1)
        for (root, key), resource_id in (read.native or {}).items():
            if root != "zones":
                continue
            identifier = self._identifier(resource_id)
            own = zone_identifier(self._entry_id, key)
            device = registry.async_get_device(identifiers={own})
            already_split = self._data.listeners.graph_zone_devices.get(key) == own
            parent = self._placed.get(identifier)
            resource = self._resources.get(resource_id)
            if resource is None or resource.kind != "resource.zone":
                continue
            if not already_split and (parent is None or joined.get(identifier) not in shared):
                continue
            if device is None:
                info = equipment_device(self._entry_id, resource_id, "resource.zone").device_info()
                info["identifiers"] = {own}
                device = registry.async_get_or_create(config_entry_id=self._entry_id, **info)
            joined[identifier] = own
            self._move_zone_entities(key, own, device.id)

    def _move_zone_entities(self, key: str, identifier: DeviceIdentifier, device_id: str) -> None:
        """Update the device association of a zone's existing entities without changing their identities."""
        from homeassistant.helpers import entity_registry as er

        registry = er.async_get(self._hass)
        self._data.listeners.graph_zone_devices[key] = identifier
        for domain, entity in self._data.listeners.zone_entities.get(key, ()):
            entity._target_device_id = identifier
            entity_id = registry.async_get_entity_id(domain, DOMAIN, entity.unique_id)
            if entity_id is not None:
                row = registry.async_get(entity_id)
                if row is not None and row.device_id != device_id:
                    registry.async_update_entity(entity_id, device_id=device_id)

    def _merge(self, identifier: tuple[str, str], native: DeviceIdentifier) -> None:
        """Move a resource identifier, with the entities of a device that has nothing else, to a native device."""
        registry = dr.async_get(self._hass)
        target = registry.async_get_device(identifiers={native})
        if target is None or identifier in target.identifiers:
            return
        other = registry.async_get_device(identifiers={identifier})
        if other is not None:
            if other.identifiers == {identifier}:
                self._absorb(registry, other, target)
            else:
                registry.async_update_device(other.id, new_identifiers=set(other.identifiers) - {identifier})
        registry.async_update_device(target.id, merge_identifiers={identifier})

    def _absorb(self, registry: Any, other: Any, target: Any) -> None:
        """Move the entities and the child devices of ``other`` to ``target``, then remove ``other``."""
        from homeassistant.helpers import entity_registry as er

        entities = er.async_get(self._hass)
        for entity in er.async_entries_for_device(entities, other.id, include_disabled_entities=True):
            entities.async_update_entity(entity.entity_id, device_id=target.id)
        for device in dr.async_entries_for_config_entry(registry, self._entry_id):
            if device.via_device_id == other.id and device.id != target.id:
                registry.async_update_device(device.id, via_device_id=target.id)
        registry.async_remove_device(other.id)

    def _link(self, identifier: tuple[str, str]) -> None:
        """Make the hierarchy's parent the parent of a joined device; no parent decides nothing."""
        parent_identifier = self._placed.get(identifier)
        if parent_identifier is None:
            return
        registry = dr.async_get(self._hass)
        device = registry.async_get_device(identifiers={identifier})
        parent = registry.async_get_device(identifiers={parent_identifier})
        if device is None or parent is None or parent.id in (device.id, device.via_device_id):
            return
        registry.async_update_device(device.id, via_device_id=parent.id)

    def devices(self) -> list[AssetDevice]:
        """Return the device of every thermal system and then of every resource that one groups."""
        systems = {item.resource_id for item in self._resources.values() if item.kind == THERMAL_SYSTEM}
        members = {
            key for key in self._resources
            if (parent := self._placed.get(self._identifier(key))) is not None
            and parent in {self._identifier(system) for system in systems}}
        return [equipment_device(self._entry_id, key, self._resources[key].kind)
                for group in (systems, members - systems) for key in sorted(group)]

    def placed(self, device: AssetDevice) -> AssetDevice:
        """Return the joined native device of a heating resource, or its own device below its parent."""
        if device.identifier not in self._placed:
            return device
        registry = dr.async_get(self._hass)
        entry = registry.async_get_device(identifiers={device.identifier})
        if entry is not None and any(
                not is_resource_device_of(token, self._entry_id) for _, token in entry.identifiers):
            return JoinedDevice(device.identifier, device.model, device.name)
        own = AssetDevice(device.identifier, device.model, device.name, device.manufacturer, device.via_device)
        parent = self._placed[device.identifier]
        if own.via_device is not None or parent is None or registry.async_get_device(identifiers={parent}) is None:
            return own
        return replace(own, via_device=parent)
