"""Home Assistant device projection from one equipment-composition lens result."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import replace

from .asset_device import AssetDevice, equipment_device
from .graph_read import FactIdentity, GraphReadError, LensResult, Relation, Resource, ResourceEntry
from .resource_identity import resource_device_identifier


def _containment(relations: Sequence[Relation]) -> dict[str, set[str]]:
    """Return the distinct parents of each child; agreeing observations name one."""
    parents: dict[str, set[str]] = defaultdict(set)
    for edge in relations:
        if (edge.in_plane is not True or edge.state != "qualified"
                or edge.coherence != "coherent" or edge.core_type != "contains"):
            continue
        if edge.orientation == "as_core":
            parents[edge.to_resource].add(edge.from_resource)
        elif edge.orientation == "inverse":
            parents[edge.from_resource].add(edge.to_resource)
    return parents


def _present_parent(
    child: Resource, resources: dict[str, Resource], parents: dict[str, set[str]],
) -> Resource | None:
    options = parents.get(child.resource_id, ())
    if len(options) != 1:
        return None
    parent_id, = options
    if parent_id == child.resource_id or child.anchor_parent not in (None, parent_id):
        return None
    return resources.get(parent_id)


def _owning_equipment(
    subject: Resource, resources: dict[str, Resource], parents: dict[str, set[str]],
) -> Resource:
    current = subject
    visited: set[str] = set()
    while current.anchor_class == "component":
        parent = _present_parent(current, resources, parents)
        if current.resource_id in visited or parent is None or current.anchor_parent is None:
            raise GraphReadError("equipment composition: component equipment unresolved")
        visited.add(current.resource_id)
        current = parent
    return current


def _device(
    entry_id: str, owner: Resource, resources: dict[str, Resource], parents: dict[str, set[str]],
) -> AssetDevice:
    parent = _present_parent(owner, resources, parents)
    via_device = None
    if parent is not None and parent.anchor_class == "equipment":
        via_device = resource_device_identifier(entry_id, parent.resource_id)
    return equipment_device(entry_id, owner.resource_id, owner.kind, via_device)


def _current_resources(composition: LensResult) -> dict[str, Resource]:
    return {item.resource.resource_id: item.resource for item in composition.resources
            if item.resource.state == "current"}


def equipment_devices(entry_id: str, composition: LensResult) -> list[AssetDevice]:
    """Return one device per current equipment, each parent before its children."""
    resources = _current_resources(composition)
    parents = _containment(composition.relations)
    devices = [_device(entry_id, item, resources, parents)
               for item in resources.values() if item.anchor_class == "equipment"]
    ordered: list[AssetDevice] = []
    placed: set[tuple[str, str]] = set()
    while devices:
        ready = [device for device in devices if device.via_device is None or device.via_device in placed]
        if not ready:
            # Equipment that contains itself has no first parent to register.
            ready = [replace(device, via_device=None) for device in devices]
        ordered.extend(ready)
        placed.update(device.identifier for device in ready)
        devices = [device for device in devices if device.identifier not in placed]
    return ordered


def bind_equipment_device(
    entry_id: str, fact: FactIdentity, listed: ResourceEntry, composition: LensResult,
    resource_kinds: Mapping[str, str],
) -> tuple[AssetDevice, str | None]:
    """Return the device of a fact and the component label within that device.

    A component belongs to its equipment. Equipment and function resources that
    the composition lens does not reach are their own device.
    """
    resources = _current_resources(composition)
    subject = resources.get(fact.subject)
    if subject is None:
        if resource_kinds.get(listed.kind) == "component":
            raise GraphReadError("equipment composition: component equipment unresolved")
        return equipment_device(entry_id, listed.resource_id, listed.kind), None
    parents = _containment(composition.relations)
    owner = _owning_equipment(subject, resources, parents)
    component = None if owner is subject else subject.slot or subject.resource_id
    return _device(entry_id, owner, resources, parents), component
