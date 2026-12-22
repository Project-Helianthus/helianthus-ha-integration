"""Device metadata shared by the M2M consumers and the shared semantic entities.

A device is one equipment resource. Every entity of that resource reports the
same identifier and metadata, whichever consumer created the entity, so nothing
depends on the order in which consumers were set up.
"""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.helpers.device_registry import DeviceInfo

from .evse_m2m import EVSEM2MDescriptor, build_evse_device_identifier
from .pv_m2m import PVM2MDescriptor
from .resource_identity import resource_device_identifier
from .storage_m2m import StorageM2MDescriptor


@dataclass(frozen=True)
class AssetDevice:
    """The identifier and metadata that an entity reports for its owning device."""

    identifier: tuple[str, str]
    model: str
    name: str
    manufacturer: str = "Helianthus"
    via_device: tuple[str, str] | None = None

    def device_info(self) -> DeviceInfo:
        info = DeviceInfo(
            identifiers={self.identifier},
            manufacturer=self.manufacturer,
            model=self.model,
            name=self.name,
        )
        if self.via_device is not None:
            info["via_device"] = self.via_device
        return info


def equipment_device(
    entry_id: str, resource_id: str, kind: str, via_device: tuple[str, str] | None = None,
) -> AssetDevice:
    """Return the device of one resource, named by its kind and opaque ID."""
    model = kind.removeprefix("resource.").replace("_", " ").capitalize()
    return AssetDevice(resource_device_identifier(entry_id, resource_id), model,
                       f"{model} {resource_id}", via_device=via_device)


def pv_device(entry_id: str, _asset_ref: str, descriptor: PVM2MDescriptor) -> AssetDevice:
    return equipment_device(entry_id, descriptor.equipment_id, "resource.inverter")


def storage_device(entry_id: str, _asset_ref: str, descriptor: StorageM2MDescriptor) -> AssetDevice:
    return equipment_device(entry_id, descriptor.dimension[1], "resource.battery_pack")


def evse_device(entry_id: str, asset_ref: str, _descriptor: EVSEM2MDescriptor) -> AssetDevice:
    """The EVSE reply carries no graph resource, so its asset stays the device."""
    return AssetDevice(build_evse_device_identifier(entry_id, asset_ref),
                       "Canonical EVSE Current Limits", "EVSE")
