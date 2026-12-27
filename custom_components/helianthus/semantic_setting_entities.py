"""Controls for the settings that a resource accepts as semantic operations.

A capability of the snapshot allows one catalog operation. The argument element
of that operation gives the kind of control, the unit and the declared limits;
the method of the driver can state the limits of the device. A control shows the
value that the device reports and never the requested one.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .graph_governed import join_device
from .graph_read import CatalogOperation, CatalogSymbol, ElementRef, FactIdentity, GraphReadError, ResourceEntry
from .graphql import GraphQLClientError
from .ha_class_map import HaPresentation, element_presentation
from .resource_identity import element_key, resource_entity_unique_id
from .semantic_operations import OperationSetting, async_send_operation, quantity_value
from .thermal_lens_entities import (
    CIRCUIT_FLOW_TEMPERATURE, DHW_TEMPERATURE, HEATING_FLOW_MAXIMUM, ROOM_TEMPERATURE,
    shown_by_existing_entity, when_snapshot_attached,
)
from .unit_conversion import NonterminatingWireValueError, UnitConversion, to_display, to_wire

if TYPE_CHECKING:
    from .entry_runtime import HelianthusRuntime
    from .semantic_snapshot_coordinator import SemanticRead

_LOGGER = logging.getLogger(__name__)
_CONTROL_OF_KIND = {"quantity": "number", "symbol": "select", "boolean": "switch"}
_QUALIFIED = frozenset(("qualified", "candidate"))
_USABLE = frozenset(("available", "degraded"))
# Argument of a setting that an existing heating entity offers -> an element that
# the same native view shows, which decides whether that entity exists.
_HEATING_SETTINGS = {
    "thermal.setpoint.temperature_setpoint": ROOM_TEMPERATURE,
    "thermal.mode.zone": ROOM_TEMPERATURE,
    "thermal.setpoint.dhw_temperature_setpoint": DHW_TEMPERATURE,
    "thermal.mode.dhw": DHW_TEMPERATURE,
    "thermal.limit.circuit_flow_temperature_maximum": CIRCUIT_FLOW_TEMPERATURE,
    "thermal.limit.circuit_flow_temperature_minimum": CIRCUIT_FLOW_TEMPERATURE,
    "thermal.limit.heat_generator_heating_flow_temperature_maximum": HEATING_FLOW_MAXIMUM,
    "thermal.limit.heat_generator_dhw_charging_flow_temperature_maximum": HEATING_FLOW_MAXIMUM,
}
# Argument -> the element of the resource, or of what contains it, that states
# the maximum which the installer set.
_INSTALLED_MAXIMUM = {"evse.limit.allocated_current": "evse.limit.configured_current"}
# Home Assistant needs a number where no source states a limit. This one stays
# finite through the temperature conversion of Home Assistant.
_UNBOUNDED = 1e300

QUERY_SETTING_METHODS = """
query SemanticSettingMethods($node: String, $page_token: String) {
  tree_list(node: $node, page_token: $page_token) {
    next
    entries {
      node {
        descriptor {
          ref
          instance
        }
      }
      method {
        descriptor {
          withdrawn
          key {
            local
          }
          bounds {
            min { number { coefficient exponent10 } unit }
            max { number { coefficient exponent10 } unit }
            step { number { coefficient exponent10 } unit }
          }
        }
      }
    }
  }
}
"""


@dataclass(frozen=True)
class MethodLimits:
    """The limits that a driver method states, each as a number and its unit."""

    minimum: tuple[Decimal, str] | None = None
    maximum: tuple[Decimal, str] | None = None
    step: tuple[Decimal, str] | None = None


@dataclass(frozen=True)
class DeviceSetting:
    """One operation that a capability of a resource allows, as the last read has it."""

    unique_id: str
    asset_id: str
    subject: ResourceEntry
    operation: OperationSetting
    argument: ElementRef
    kind: str
    unit: str
    minimum: Decimal | None
    maximum: Decimal | None
    symbols: tuple[CatalogSymbol, ...]
    release: Mapping[str, Any] | None
    usable: bool

    @property
    def platforms(self) -> tuple[str, ...]:
        """A releasable quantity has a switch for the release beside its number."""
        control = _CONTROL_OF_KIND[self.kind]
        return (control, "switch") if control == "number" and self.release is not None else (control,)


async def _listing(client: Any, node: str | None) -> list[Any]:
    """Return the entries of every page of one namespace node."""
    entries: list[Any] = []
    token = None
    seen: set[str | None] = set()
    while token not in seen:
        seen.add(token)
        payload = await client.execute(QUERY_SETTING_METHODS, {"node": node, "page_token": token})
        page = payload.get("tree_list") if isinstance(payload, dict) else None
        if not isinstance(page, dict):
            break
        entries.extend(page.get("entries") or ())
        token = page.get("next") or None
        if token is None:
            break
    return entries


def _descriptor(entry: object, kind: str) -> Mapping[str, Any] | None:
    member = entry.get(kind) if isinstance(entry, dict) else None
    descriptor = member.get("descriptor") if isinstance(member, dict) else None
    return descriptor if isinstance(descriptor, dict) else None


def _stated_quantity(raw: Any) -> tuple[Decimal, str] | None:
    try:
        number = raw["number"]
        return Decimal(f"{int(number['coefficient'])}E{int(number['exponent10'])}"), str(raw["unit"])
    except (KeyError, TypeError, ValueError):
        return None


def _method_limits(bounds: Any) -> MethodLimits:
    bounds = bounds if isinstance(bounds, dict) else {}
    return MethodLimits(*(_stated_quantity(bounds.get(name)) for name in ("min", "max", "step")))


async def read_method_limits(client: Any) -> dict[str, MethodLimits]:
    """Return the limits of each method name of the driver instances.

    No published member joins a method to a resource. A name has limits only
    while every instance that serves it states the same ones.
    """
    stated: dict[str, set[MethodLimits]] = defaultdict(set)
    for entry in await _listing(client, None):
        node = _descriptor(entry, "node")
        if node is None or not node.get("instance"):
            continue
        for member in await _listing(client, node.get("ref")):
            method = _descriptor(member, "method")
            if method is None or method.get("withdrawn"):
                continue
            name = str((method.get("key") or {}).get("local"))
            stated[name].add(_method_limits(method.get("bounds")))
    return {name: next(iter(found)) for name, found in stated.items() if len(found) == 1}


def _is_fact_of(key: Mapping[str, Any], element: ElementRef, resource_id: str) -> bool:
    return (key["pack_id"] == element.owner_id and key["fact_id"] == element.element_id
            and any(d["value"]["kind"] == "text" and d["value"]["text"] == resource_id for d in key["dimensions"]))


def reported_value(read: SemanticRead, resource: ResourceEntry, element: ElementRef, unit: str) -> Any:
    """Return the admitted display value of one element of a resource, or None."""
    from .semantic_snapshot_sensors import admitted_reading, descriptor_for

    asset = next((item for item in read.assets if item["asset_id"] == resource.asset_id), None)
    if asset is None or asset["snapshot"] is None:
        return None
    found = [fact for fact in asset["snapshot"]["facts"]
             if _is_fact_of(fact["key"], element, resource.resource_id)]
    if len(found) != 1:
        return None
    key = found[0]["key"]
    if (resource.asset_id, element_key(key["fact_id"], key["dimensions"])) not in read.readable:
        return None
    descriptor = descriptor_for(key, read.catalog, unit)
    return None if descriptor is None else admitted_reading(read, asset, found[0], descriptor)


def installed_maximum(read: SemanticRead, setting: DeviceSetting) -> Decimal | None:
    """Return the maximum that the installer set on the resource or on what contains it."""
    wanted = _INSTALLED_MAXIMUM.get(setting.argument.element_id)
    element = next((ref for ref in read.catalog.facts
                    if ref.element_id == wanted and ref.owner_id == setting.argument.owner_id), None)
    if element is None:
        return None
    anchors = {item.resource.resource_id: item.resource.anchor_parent
               for lens in (read.composition, *read.lenses.values()) for item in lens.resources}
    listed = {entry.resource_id: entry for entry in read.listing.resources}
    resource_id: str | None = setting.subject.resource_id
    visited: set[str] = set()
    while resource_id in listed and resource_id not in visited:
        value = reported_value(read, listed[resource_id], element, setting.unit)
        if value is not None:
            return value
        visited.add(resource_id)
        resource_id = anchors.get(resource_id)
    return None


def _argument(read: SemanticRead, ref: ElementRef) -> tuple | None:
    """Return kind, unit, limits and symbols of an argument that a control can set."""
    declared = read.catalog.field_metadata.get(ref)
    if declared is None:
        fact = read.catalog.facts.get(ref)
        return ("boolean", "", None, None, ()) if fact is not None and fact.value_kind == "boolean" else None
    kind = declared.value_kind
    unit = "" if declared.unit.definition is None else declared.unit.definition.element_id
    symbols = declared.symbols.values
    if (kind not in _CONTROL_OF_KIND or (kind == "quantity" and not unit)
            or (kind == "symbol" and not symbols)):
        return None
    return kind, unit, declared.minimum.value, declared.maximum.value, symbols


def _operation_of(read: SemanticRead, definition: Mapping[str, Any]) -> CatalogOperation | None:
    pack = definition["pack"]
    return read.catalog.operations.get(
        ElementRef(definition["id"], definition["version"], "pack", pack["id"], pack["version"]))


def _device_setting(
    data: HelianthusRuntime, entry_id: str, read: SemanticRead, asset_id: str, subject: ResourceEntry,
    capability: Mapping[str, Any],
) -> DeviceSetting | None:
    definition = capability["definition"]
    operation = _operation_of(read, definition)
    if operation is None or capability["qualification"] not in _QUALIFIED:
        return None
    argument = _argument(read, operation.argument)
    if argument is None:
        return None
    heating = _HEATING_SETTINGS.get(operation.argument.element_id)
    if heating is not None and shown_by_existing_entity(data, read, subject, heating):
        return None
    request = OperationSetting(definition["id"], operation.definition.element_id,
                               operation.argument.element_id, definition["pack"]["id"])
    unique_id = resource_entity_unique_id(entry_id, subject.resource_id, request.operation)
    return DeviceSetting(
        unique_id, asset_id, subject, request, operation.argument, *argument,
        release=operation.release, usable=capability["availability"] in _USABLE)


def device_settings(data: HelianthusRuntime, entry_id: str, read: SemanticRead) -> dict[str, DeviceSetting]:
    """Return the settings of the read by unique ID, one for each resource and operation."""
    resources = {entry.resource_id: entry for entry in read.listing.resources}
    services = {(service["asset_id"], service["instance_id"]): service["resource"]
                for lens in read.lenses.values() for service in lens.services}
    found: dict[str, DeviceSetting] = {}
    for asset in read.assets:
        for capability in () if asset["snapshot"] is None else asset["snapshot"]["capabilities"]:
            subject = resources.get(services.get((asset["asset_id"], capability["service_instance"])))
            if subject is None:
                continue
            setting = _device_setting(data, entry_id, read, asset["asset_id"], subject, capability)
            if setting is not None:
                found.setdefault(setting.unique_id, setting)
    return found


class SettingControl(CoordinatorEntity):
    """What the number, select and switch of a setting have in common."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, discovery, setting: DeviceSetting, device, component, names: Mapping[str, str]) -> None:
        super().__init__(discovery.coordinator)
        self._discovery = discovery
        self._setting = setting
        self._offered = True
        self._device = device
        self._attr_unique_id = setting.unique_id
        self._set_name(names, component)
        # Every control is created enabled; without a reported value it is hidden.
        self._attr_entity_registry_visible_default = self.reported() is not None

    def _set_name(self, names: Mapping[str, str], component: str | None) -> None:
        key = self._setting.operation.operation.replace(".", "_")
        template = names.get(key)
        if template is None:
            from .sensor_descriptors import element_label

            self._attr_name = element_label(self._setting.argument.element_id, component)
            return
        self._attr_translation_key = key
        if "{component}" in template:
            self._attr_translation_placeholders = {"component": component or ""}

    def offer(self, setting: DeviceSetting | None) -> None:
        """Take the setting of the newest read; None when the resource no longer has it."""
        self._offered = setting is not None
        if setting is not None:
            self._setting = setting

    def use_device(self, device, entry_id: str) -> None:
        """Report the current device of the resource, and move an added entity to it."""
        from .thermal_resource_devices import JoinedDevice

        moved = device.identifier != self._device.identifier
        self._device = device
        if self.hass is not None and (moved or isinstance(device, JoinedDevice)):
            join_device(self, entry_id)

    @property
    def device_info(self):
        return self._device.device_info()

    @property
    def available(self) -> bool:
        return self._offered and self._setting.usable and self._discovery.read() is not None

    def reported(self) -> Any:
        """Return the value that the device reports, or None."""
        if not self.available:
            return None
        return reported_value(
            self._discovery.read(), self._setting.subject, self._setting.argument, self._setting.unit)

    def presentation(self) -> tuple[HaPresentation, UnitConversion | None]:
        return element_presentation(self._setting.argument.element_id, self._setting.unit)

    def display(self, number: Decimal) -> Decimal:
        conversion = self.presentation()[1]
        return number if conversion is None else to_display(number, conversion)

    def wire_quantity(self, value: float | Decimal) -> dict[str, Any]:
        number = Decimal(str(value))
        conversion = self.presentation()[1]
        if conversion is not None:
            try:
                number = to_wire(number, conversion)
            except NonterminatingWireValueError as exc:
                raise HomeAssistantError(f"Helianthus write not sent: {exc}") from exc
        return quantity_value(number, self._setting.unit)

    def _wire_limit(self, stated: tuple[Decimal, str] | None, declared: Decimal | None) -> Decimal | None:
        """Prefer the limit of the driver in the unit of the argument over the declared one."""
        return stated[0] if stated is not None and stated[1] == self._setting.unit else declared

    def _method(self) -> MethodLimits:
        return (self._discovery.limits or {}).get(self._setting.operation.operation, MethodLimits())

    def limits(self) -> tuple[float, float]:
        """Return the display limits of the device."""
        stated = self._method()
        minimum = self._wire_limit(stated.minimum, self._setting.minimum)
        maximum = self._wire_limit(stated.maximum, self._setting.maximum)
        low = -_UNBOUNDED if minimum is None else float(self.display(minimum))
        high = _UNBOUNDED if maximum is None else float(self.display(maximum))
        read = self._discovery.read()
        installed = None if read is None else installed_maximum(read, self._setting)
        return low, high if installed is None else min(high, float(installed))

    def step(self) -> float | None:
        """Return the step that the driver states, as a difference in the display unit."""
        stated = self._method().step
        if stated is None or stated[1] != self._setting.unit:
            return None
        return float(self.display(stated[0]) - self.display(Decimal(0)))

    async def async_send(self, value: Mapping[str, Any]) -> None:
        setting = self._setting
        sent = await async_send_operation(
            self._discovery.coordinator, self._discovery.client, setting.subject.resource_id,
            setting.asset_id, setting.operation, value)
        if not sent:
            raise HomeAssistantError("Helianthus write not sent: the resource no longer has the capability")


class SettingDiscovery:
    """Create the controls of one platform and keep them on the newest read."""

    def __init__(
        self, hass: Any, data: HelianthusRuntime, entry_id: str, platform: str,
        factory: Callable[..., SettingControl], async_add_entities: Callable,
    ) -> None:
        self._hass = hass
        self._data = data
        self._entry_id = entry_id
        self._platform = platform
        self._factory = factory
        self._add = async_add_entities
        self._entities: dict[str, SettingControl] = {}
        self._withheld: set[str] = set()
        self._task: Any = None
        # Method name -> limits of the drivers; None until they were read once.
        self.limits: dict[str, MethodLimits] | None = None

    @property
    def coordinator(self):
        return self._data.semantic_snapshot_coordinator

    @property
    def client(self):
        return self._data.connection.client

    def read(self) -> SemanticRead | None:
        coordinator = self.coordinator
        usable = coordinator.supported is True and coordinator.last_update_success
        return coordinator.data if usable else None

    def start(self) -> None:
        if self.coordinator is None:
            return
        self._data.listeners.unsub_listeners.extend(
            (self.coordinator.async_add_listener(self.update), self._cancel))
        self.update()

    def _cancel(self) -> None:
        if self._task is not None:
            self._task.cancel()

    def update(self) -> None:
        read = self.read()
        if read is None:
            return
        found = self._apply(read)
        # Only a number shows limits.
        if found and self._platform == "number" and (self._task is None or self._task.done()):
            self._task = self._hass.async_create_task(self._read_limits())

    async def _read_limits(self) -> None:
        try:
            limits = await read_method_limits(self.client)
        except GraphQLClientError as exc:
            _LOGGER.debug("Read of the driver limits failed (%s)", type(exc).__name__)
            limits = self.limits or {}
        if limits == self.limits:
            return
        self.limits = limits
        read = self.read()
        if read is None:
            return
        self._apply(read)
        for entity in self._entities.values():
            if entity.hass is not None:
                entity.async_write_ha_state()

    def _apply(self, read: SemanticRead) -> dict[str, DeviceSetting]:
        """Update the existing controls, add the new ones and return the settings."""
        found = {unique_id: setting for unique_id, setting
                 in device_settings(self._data, self._entry_id, read).items()
                 if self._platform in setting.platforms}
        for unique_id, entity in self._entities.items():
            entity.offer(found.get(unique_id))
        # A number is created only once the limits of the drivers are known.
        if found and (self._platform != "number" or self.limits is not None):
            self._place(read, found)
        return found

    def _place(self, read: SemanticRead, found: Mapping[str, DeviceSetting]) -> None:
        from .thermal_resource_devices import HeatingDevices

        heating = HeatingDevices(self._data, self._entry_id, self._hass)
        heating.join(read)
        added = []
        for unique_id, setting in found.items():
            bound = self._device_of(read, setting)
            if bound is None:
                continue
            device, component = heating.placed(bound[0]), bound[1]
            entity = self._entities.get(unique_id)
            if entity is not None:
                entity.use_device(device, self._entry_id)
                continue
            self._register_parent(read, heating, device)
            self._entities[unique_id] = entity = self._factory(self, setting, device, component)
            added.append(entity)
        if added:
            self._add(added)

    def _device_of(self, read: SemanticRead, setting: DeviceSetting):
        """Return the device and component label that the shared sensors of the resource use."""
        from .semantic_equipment_devices import bind_equipment_device

        identity = FactIdentity(setting.asset_id, setting.subject.resource_id, setting.argument.element_id, ())
        try:
            return bind_equipment_device(
                self._entry_id, identity, setting.subject, read.composition, read.catalog.resource_kinds)
        except GraphReadError as exc:
            if setting.unique_id not in self._withheld:
                self._withheld.add(setting.unique_id)
                _LOGGER.warning("Semantic setting %s has no device: %s", setting.operation.operation, exc)
            return None

    def _register_parent(self, read: SemanticRead, heating, device) -> None:
        """Register the equipment above a device before an entity names it as its parent."""
        from .semantic_equipment_devices import equipment_devices

        registry = dr.async_get(self._hass)
        if device.via_device is None or registry.async_get_device(identifiers={device.via_device}) is not None:
            return
        for parent in equipment_devices(self._entry_id, read.composition):
            if registry.async_get_device(identifiers={parent.identifier}) is None:
                registry.async_get_or_create(config_entry_id=self._entry_id, **heating.placed(parent).device_info())


def setup_semantic_settings(
    hass: Any, data: HelianthusRuntime, entry_id: str, platform: str,
    factory: Callable[..., SettingControl], async_add_entities: Callable,
) -> None:
    """Add the setting controls of one platform once the semantic snapshot is attached."""
    discovery = SettingDiscovery(hass, data, entry_id, platform, factory, async_add_entities)
    when_snapshot_attached(data, discovery.start)
