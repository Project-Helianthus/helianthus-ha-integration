"""Read-only, explicitly mapped consumers of the detached semantic snapshot."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .asset_device import AssetDevice
from .equipment_diagnostics import present_diagnostic
from .graph_governed import join_device
from .graph_read import (
    CatalogBound, CatalogFact, CatalogFieldDeclaration, CatalogMetadata, CatalogSymbol, CatalogUnit,
    CatalogVocabulary, FactIdentity, GraphReadError, LensResult, ResourceEntry,
)
from .ha_class_map import presentation_for, sensor_presentation, visible_by_default
from .resource_identity import element_key, resource_device_identifier, resource_entity_unique_id
from .semantic_equipment_devices import bind_equipment_device, equipment_devices
from .sensor_descriptors import element_label, element_translation
from .thermal_lens_entities import shown_by_existing_entity, when_snapshot_attached
from .thermal_resource_devices import HeatingDevices, JoinedDevice
from .unit_conversion import UnitConversion, to_display


@dataclass(frozen=True)
class SemanticSensorDescriptor:
    pack_id: str
    pack_version: str
    fact_id: str
    dimension_id: str
    unit: str
    display_unit: str | None
    device_class: str | None
    state_class: str | None
    legacy_covered: bool
    minimum: str | None = None
    maximum: str | None = None
    symbols: tuple[str, ...] = ()
    conversion: UnitConversion | None = None
    kind: str = "quantity"
    minimum_inclusive: bool = True
    maximum_inclusive: bool = True
    planes: tuple[str, ...] = ()


_LOGGER = logging.getLogger(__name__)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _sensor_descriptor(
    pack_id, pack_version, fact_id, dimension_id, unit, legacy_covered,
    minimum=None, maximum=None, symbols=(), *, conversion=None,
):
    presentation = presentation_for(fact_id)
    return SemanticSensorDescriptor(
        pack_id, pack_version, fact_id, dimension_id, unit, presentation.display_unit,
        presentation.device_class, presentation.state_class, legacy_covered,
        minimum, maximum, symbols, conversion, "quantity" if unit else "symbol",
    )


# Declarations for a gateway whose catalog omits field metadata, with K24 coverage.
# A served declaration of the same element replaces the unit, bounds and symbols.
# Quantity units and bounds are in SemReg wire units. Convert only after
# validating the decoded Decimal, keeping the existing HA display units.
DESCRIPTORS = (
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.dc.voltage', 'pv.dimension.input', 'unit.volt', False, '0e0', '2e3', ()),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.dc.current', 'pv.dimension.input', 'unit.ampere', False, '0e0', '2e3', ()),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.dc.power', 'pv.dimension.input', 'unit.watt', False, '0e0', '1e7', ()),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.ac.voltage', 'pv.dimension.phase', 'unit.volt', True, '0e0', '1e3', ()),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.ac.current', 'pv.dimension.phase', 'unit.ampere', True, '0e0', '2e3', ()),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.ac.active_power', 'pv.dimension.phase', 'unit.watt', False, '-1e7', '1e7', ()),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.ac.frequency', 'pv.dimension.inverter', 'unit.hertz', True, '0e0', '1e3', ()),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.ac.power_factor', 'pv.dimension.inverter', 'unit.ratio', False, '-1e0', '1e0', ()),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.energy.generated', 'pv.dimension.system', 'unit.joule', True, '0e0', '36e17', conversion=UnitConversion.JOULE_TO_KILOWATT_HOUR),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.temperature.inverter', 'pv.dimension.inverter', 'unit.kelvin', True, '223.15', '473.15', conversion=UnitConversion.KELVIN_POINT_TO_CELSIUS),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.limit.active_power', 'pv.dimension.inverter', 'unit.watt', False, '0e0', '1e7', ()),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.limit.export_power', 'pv.dimension.system', 'unit.watt', False, '0e0', '1e7', ()),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.status.operating', 'pv.dimension.inverter', '', True, None, None, ('generating', 'idle', 'standby')),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.status.derating', 'pv.dimension.inverter', '', False, None, None, ('active', 'clear')),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.status.fault', 'pv.dimension.inverter', '', False, None, None, ('clear', 'present')),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.dc.aggregate_voltage', 'pv.dimension.inverter', 'unit.volt', False, '0e0', '2e3', ()),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.dc.aggregate_current', 'pv.dimension.inverter', 'unit.ampere', False, '0e0', '2e3', ()),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.dc.aggregate_power', 'pv.dimension.inverter', 'unit.watt', False, '0e0', '1e7', ()),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.ac.aggregate_voltage', 'pv.dimension.inverter', 'unit.volt', False, '0e0', '1e3', ()),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.ac.aggregate_current', 'pv.dimension.inverter', 'unit.ampere', False, '0e0', '2e3', ()),
    _sensor_descriptor('helianthus.pack.pv', '1.0.0', 'pv.ac.aggregate_active_power', 'pv.dimension.inverter', 'unit.watt', True, '-1e7', '1e7', ()),
    _sensor_descriptor('helianthus.pack.storage', '1.1.0', 'storage.state.soc', 'storage.dimension.pack', 'unit.ratio', True, '0e0', '1', conversion=UnitConversion.RATIO_TO_PERCENT),
    _sensor_descriptor('helianthus.pack.storage', '1.1.0', 'storage.state.soh', 'storage.dimension.pack', 'unit.ratio', False, '0e0', '1', conversion=UnitConversion.RATIO_TO_PERCENT),
    _sensor_descriptor('helianthus.pack.storage', '1.1.0', 'storage.pack.voltage', 'storage.dimension.pack', 'unit.volt', True, '0e0', None, ()),
    _sensor_descriptor('helianthus.pack.storage', '1.1.0', 'storage.pack.current', 'storage.dimension.pack', 'unit.ampere', True, None, None, ()),
    _sensor_descriptor('helianthus.pack.storage', '1.1.0', 'storage.pack.power', 'storage.dimension.pack', 'unit.watt', False, None, None, ()),
    _sensor_descriptor('helianthus.pack.storage', '1.1.0', 'storage.energy.charged', 'storage.dimension.pack', 'unit.joule', False, '0e0', None, conversion=UnitConversion.JOULE_TO_KILOWATT_HOUR),
    _sensor_descriptor('helianthus.pack.storage', '1.1.0', 'storage.energy.discharged', 'storage.dimension.pack', 'unit.joule', False, '0e0', None, conversion=UnitConversion.JOULE_TO_KILOWATT_HOUR),
    _sensor_descriptor('helianthus.pack.storage', '1.1.0', 'storage.capacity.charge', 'storage.dimension.pack', 'unit.ampere_hour', True, '0e0', None, ()),
    _sensor_descriptor('helianthus.pack.storage', '1.1.0', 'storage.capacity.discharge', 'storage.dimension.pack', 'unit.ampere_hour', True, '0e0', None, ()),
    _sensor_descriptor('helianthus.pack.storage', '1.1.0', 'storage.temperature.pack', 'storage.dimension.pack', 'unit.kelvin', True, '0e0', None, conversion=UnitConversion.KELVIN_POINT_TO_CELSIUS),
    _sensor_descriptor('helianthus.pack.storage', '1.1.0', 'storage.temperature.cell', 'storage.dimension.cell', 'unit.kelvin', False, '0e0', None, conversion=UnitConversion.KELVIN_POINT_TO_CELSIUS),
    _sensor_descriptor('helianthus.pack.storage', '1.1.0', 'storage.cell.voltage_minimum', 'storage.dimension.cell', 'unit.volt', False, '0e0', None, ()),
    _sensor_descriptor('helianthus.pack.storage', '1.1.0', 'storage.cell.voltage_maximum', 'storage.dimension.cell', 'unit.volt', False, '0e0', None, ()),
    _sensor_descriptor('helianthus.pack.storage', '1.1.0', 'storage.limit.charge_power', 'storage.dimension.interface', 'unit.watt', False, '0e0', None, ()),
    _sensor_descriptor('helianthus.pack.storage', '1.1.0', 'storage.limit.discharge_power', 'storage.dimension.interface', 'unit.watt', False, '0e0', None, ()),
    _sensor_descriptor('helianthus.pack.storage', '1.1.0', 'storage.status.operating', 'storage.dimension.pack', '', True, None, None, ('active', 'idle', 'standby')),
    _sensor_descriptor('helianthus.pack.storage', '1.1.0', 'storage.status.alarm', 'storage.dimension.pack', '', False, None, None, ('clear', 'present')),
    _sensor_descriptor('helianthus.pack.storage', '1.1.0', 'storage.status.protection', 'storage.dimension.pack', '', False, None, None, ('active', 'clear')),
    _sensor_descriptor('helianthus.pack.storage', '1.1.0', 'storage.status.warning', 'storage.dimension.pack', '', False, None, None, ('clear', 'present')),
    _sensor_descriptor('helianthus.pack.infrastructure', '1.0.0', 'infrastructure.ac.active_power', 'infrastructure.dimension.phase', 'unit.watt', False, '-1e7', '1e7', ()),
    _sensor_descriptor('helianthus.pack.infrastructure', '1.0.0', 'infrastructure.ac.apparent_power', 'infrastructure.dimension.phase', 'unit.volt_ampere', False, '0e0', '1e7', ()),
    _sensor_descriptor('helianthus.pack.infrastructure', '1.0.0', 'infrastructure.ac.current', 'infrastructure.dimension.phase', 'unit.ampere', False, '0e0', '1e3', ()),
    _sensor_descriptor('helianthus.pack.infrastructure', '1.0.0', 'infrastructure.ac.frequency', 'infrastructure.dimension.grid_connection', 'unit.hertz', False, '0e0', '1e3', ()),
    _sensor_descriptor('helianthus.pack.infrastructure', '1.0.0', 'infrastructure.ac.power_factor', 'infrastructure.dimension.grid_connection', 'unit.ratio', False, '-1e0', '1e0', ()),
    _sensor_descriptor('helianthus.pack.infrastructure', '1.0.0', 'infrastructure.ac.reactive_power', 'infrastructure.dimension.phase', 'unit.volt_ampere_reactive', False, '-1e7', '1e7', ()),
    _sensor_descriptor('helianthus.pack.infrastructure', '1.0.0', 'infrastructure.ac.voltage', 'infrastructure.dimension.phase', 'unit.volt', False, '0e0', '1e3', ()),
    _sensor_descriptor('helianthus.pack.infrastructure', '1.0.0', 'infrastructure.energy.export', 'infrastructure.dimension.meter', 'unit.joule', False, '0e0', '36e17', conversion=UnitConversion.JOULE_TO_KILOWATT_HOUR),
    _sensor_descriptor('helianthus.pack.infrastructure', '1.0.0', 'infrastructure.energy.import', 'infrastructure.dimension.meter', 'unit.joule', False, '0e0', '36e17', conversion=UnitConversion.JOULE_TO_KILOWATT_HOUR),
    _sensor_descriptor('helianthus.pack.infrastructure', '1.0.0', 'infrastructure.power.apparent', 'infrastructure.dimension.grid_connection', 'unit.volt_ampere', False, '0e0', '1e7', ()),
    _sensor_descriptor('helianthus.pack.infrastructure', '1.0.0', 'infrastructure.power.export_active', 'infrastructure.dimension.grid_connection', 'unit.watt', False, '0e0', '1e7', ()),
    _sensor_descriptor('helianthus.pack.infrastructure', '1.0.0', 'infrastructure.power.export_reactive', 'infrastructure.dimension.grid_connection', 'unit.volt_ampere_reactive', False, '0e0', '1e7', ()),
    _sensor_descriptor('helianthus.pack.infrastructure', '1.0.0', 'infrastructure.power.import_active', 'infrastructure.dimension.grid_connection', 'unit.watt', False, '0e0', '1e7', ()),
    _sensor_descriptor('helianthus.pack.infrastructure', '1.0.0', 'infrastructure.power.import_reactive', 'infrastructure.dimension.grid_connection', 'unit.volt_ampere_reactive', False, '0e0', '1e7', ()),
    _sensor_descriptor('helianthus.pack.infrastructure', '1.0.0', 'infrastructure.status.breaker', 'infrastructure.dimension.circuit', '', False, None, None, ('closed', 'open')),
    _sensor_descriptor('helianthus.pack.infrastructure', '1.0.0', 'infrastructure.status.connection', 'infrastructure.dimension.grid_connection', '', False, None, None, ('connected', 'disconnected')),
    _sensor_descriptor('helianthus.pack.infrastructure', '1.0.0', 'infrastructure.status.fault', 'infrastructure.dimension.site', '', False, None, None, ('clear', 'present')),
    _sensor_descriptor('helianthus.pack.infrastructure', '1.0.0', 'infrastructure.status.readiness', 'infrastructure.dimension.grid_connection', '', False, None, None, ('not_ready', 'ready')),
    _sensor_descriptor('helianthus.pack.evse', '1.0.0', 'evse.ac.voltage', 'evse.dimension.phase', 'unit.volt', False, '0e0', '1e3', ()),
    _sensor_descriptor('helianthus.pack.evse', '1.0.0', 'evse.ac.current', 'evse.dimension.phase', 'unit.ampere', False, '0e0', '1e3', ()),
    _sensor_descriptor('helianthus.pack.evse', '1.0.0', 'evse.ac.active_power', 'evse.dimension.phase', 'unit.watt', False, '-1e7', '1e7', ()),
    _sensor_descriptor('helianthus.pack.evse', '1.0.0', 'evse.ac.total_active_power', 'evse.dimension.evse', 'unit.watt', False),
    _sensor_descriptor('helianthus.pack.evse', '1.0.0', 'evse.ac.frequency', 'evse.dimension.evse', 'unit.hertz', False, '0e0', '1e3', ()),
    _sensor_descriptor('helianthus.pack.evse', '1.0.0', 'evse.energy.session', 'evse.dimension.session', 'unit.joule', False, '0e0', '36e17', conversion=UnitConversion.JOULE_TO_KILOWATT_HOUR),
    _sensor_descriptor('helianthus.pack.evse', '1.0.0', 'evse.energy.lifetime', 'evse.dimension.meter', 'unit.joule', False, '0e0', '36e17', conversion=UnitConversion.JOULE_TO_KILOWATT_HOUR),
    _sensor_descriptor('helianthus.pack.evse', '1.0.0', 'evse.limit.advertised_current', 'evse.dimension.connector', 'unit.ampere', False, '0e0', '1e3', ()),
    _sensor_descriptor('helianthus.pack.evse', '1.0.0', 'evse.limit.configured_current', 'evse.dimension.evse', 'unit.ampere', True, '0e0', '1e3', ()),
    _sensor_descriptor('helianthus.pack.evse', '1.0.0', 'evse.limit.allocated_current', 'evse.dimension.connector', 'unit.ampere', True, '0e0', '1e3', ()),
    _sensor_descriptor('helianthus.pack.evse', '1.0.0', 'evse.limit.actual_current', 'evse.dimension.connector', 'unit.ampere', False, '0e0', '1e3', ()),
    _sensor_descriptor('helianthus.pack.evse', '1.0.0', 'evse.status.connection', 'evse.dimension.connector', '', False, None, None, ('connected', 'disconnected')),
    _sensor_descriptor('helianthus.pack.evse', '1.0.0', 'evse.status.charging', 'evse.dimension.connector', '', False, None, None, ('charging', 'complete', 'idle')),
    _sensor_descriptor('helianthus.pack.evse', '1.0.0', 'evse.status.readiness', 'evse.dimension.evse', '', False, None, None, ('not_ready', 'ready')),
    _sensor_descriptor('helianthus.pack.evse', '1.0.0', 'evse.status.fault', 'evse.dimension.evse', '', False, None, None, ('clear', 'present')),
)


LEGACY_COORDINATORS = {
    'helianthus.pack.pv': 'pv_m2m_coordinator',
    'helianthus.pack.storage': 'storage_m2m_coordinator',
    'helianthus.pack.evse': 'evse_m2m_coordinator',
}
_STATIC = {(row.pack_id, row.fact_id): row for row in DESCRIPTORS}
_UNSERVED_KINDS = frozenset(("records",))
# The qualifications with which a source can promote a fact.
_PROMOTABLE = frozenset(("qualified", "candidate"))


def _legacy_bound_asset(data, pack_id):
    """The one asset the legacy single-asset consumer for this pack already owns."""
    field = LEGACY_COORDINATORS.get(pack_id)
    coordinator = None if field is None else getattr(data.services, field)
    asset_ref = getattr(coordinator, 'asset_ref', None)
    return asset_ref if isinstance(asset_ref, str) and asset_ref else None


def _consumer_unique_ids(data, pack_id) -> set[str]:
    """The unique IDs that the single-asset consumer for this pack already shows."""
    field = LEGACY_COORDINATORS.get(pack_id)
    coordinator = None if field is None else getattr(data.services, field)
    shown = getattr(coordinator, "data", None)
    return set() if shown is None else {descriptor.unique_id for descriptor in shown.descriptors}


def _bound(bound) -> tuple[str | None, bool]:
    return (None, True) if bound.value is None else (str(bound.value), bool(bound.inclusive))


def _undeclared_field(fact: CatalogFact) -> CatalogFieldDeclaration | None:
    """Describe a promoted member that the catalog publishes without a field declaration."""
    if fact.disposition != "member":
        return None
    namespace = fact.definition.element_id
    symbols = tuple(CatalogSymbol(namespace, token.removeprefix(namespace + ".")) for token in fact.symbols or ())
    unknown = CatalogBound("unknown")
    return CatalogFieldDeclaration(
        fact.definition, fact.value_kind, CatalogUnit("unknown"), unknown, unknown,
        CatalogVocabulary("declared" if symbols else "unknown", symbols))


def _field_unit(
    declared: CatalogFieldDeclaration, static: SemanticSensorDescriptor | None, served_unit: str | None,
) -> str | None:
    """Return the wire unit of an element; None while nothing names the unit of a quantity."""
    if declared.unit.definition is not None:
        return declared.unit.definition.element_id
    if declared.value_kind != "quantity":
        return ""
    return served_unit if static is None else static.unit


def _declared_descriptor(
    fact: CatalogFact, catalog: CatalogMetadata, static: SemanticSensorDescriptor | None, served_unit: str | None,
) -> SemanticSensorDescriptor | None:
    """Build the presentation of one element from its catalog entry and field declaration."""
    ref = fact.definition
    declared = catalog.field_metadata.get(ref) or _undeclared_field(fact)
    if declared is None or declared.value_kind in _UNSERVED_KINDS:
        return None
    unit = _field_unit(declared, static, served_unit)
    if unit is None:
        return None
    presentation, conversion = sensor_presentation(
        ref.element_id, unit, operation_argument=ref in catalog.operation_arguments)
    minimum, minimum_inclusive = _bound(declared.minimum)
    maximum, maximum_inclusive = _bound(declared.maximum)
    return SemanticSensorDescriptor(
        ref.owner_id, ref.owner_version or "", ref.element_id,
        "" if fact.subject_dimension is None else fact.subject_dimension.element_id, unit,
        presentation.display_unit, presentation.device_class, presentation.state_class,
        static is not None and static.legacy_covered, minimum, maximum,
        tuple(symbol.token for symbol in declared.symbols.values), conversion, declared.value_kind,
        minimum_inclusive, maximum_inclusive, fact.planes,
    )


def descriptor_for(
    key: Mapping[str, Any], catalog: CatalogMetadata, served_unit: str | None = None,
) -> SemanticSensorDescriptor | None:
    """Prefer the served declaration, then the static row, then the bare catalog entry.

    ``served_unit`` is the unit of the reading. It is used only when neither
    the catalog nor a static row names the unit.
    """
    static = _STATIC.get((key["pack_id"], key["fact_id"]))
    fact = catalog.fact(key["pack_id"], key["pack_version"], key["fact_id"])
    if fact is None:
        return static
    if static is not None and fact.definition not in catalog.field_metadata:
        return replace(static, planes=fact.planes)
    return _declared_descriptor(fact, catalog, static, served_unit) or static


def _served_unit(fact) -> str | None:
    """Return the one unit that the candidates of a fact carry."""
    values = [candidate["value"] for candidate in fact["candidates"]]
    units = {value["quantity"]["unit"] for value in values if value is not None and value["quantity"] is not None}
    return units.pop() if len(units) == 1 else None


def _subject(
    key: Mapping[str, Any], descriptor: SemanticSensorDescriptor, resources: Mapping[str, ResourceEntry],
) -> ResourceEntry | None:
    """Return the listed resource named by the subject dimension of the fact key."""
    texts = {d["id"]: d["value"]["text"] for d in key["dimensions"] if d["value"]["kind"] == "text"}
    if descriptor.dimension_id:
        return resources.get(texts.get(descriptor.dimension_id, ""))
    named = [resources[text] for text in texts.values() if text in resources]
    return named[0] if len(named) == 1 else None


def _source_admitted(snapshot, candidate):
    """Retain the existing native qualification boundary without native decoding."""
    origin = candidate["origin"]
    if (origin["kind"] != "native_observation" or not origin["evidence"]
            or not candidate["evidence"] or candidate["quality"]["assertion"] != "observed"):
        return False
    bindings = [b for b in snapshot["bindings"] if b["binding_id"] == candidate["binding_id"]]
    if len(bindings) != 1:
        return False
    binding = bindings[0]
    if (binding["state"] != "current"
            or candidate["source_epoch_id"] != binding["source_epoch_id"]
            or candidate["driver_generation"] != binding["driver_generation"]
            or origin["binding_id"] != binding["binding_id"]
            or origin["source_id"] != binding["source_id"]
            or origin["source_epoch_id"] != binding["source_epoch_id"]):
        return False
    sources = [s for s in snapshot["sources"]
               if (s["source_id"], s["source_epoch_id"])
               == (binding["source_id"], binding["source_epoch_id"])]
    links = [link for link in snapshot["identity_links"]
             if link["binding_id"] == binding["binding_id"]]
    return (len(sources) == 1 and sources[0]["state"] == "current"
            and len(links) == 1 and links[0]["state"] == "qualified" and bool(links[0]["basis"]))


def _within_bounds(number: Decimal, descriptor: SemanticSensorDescriptor) -> bool:
    if descriptor.minimum is not None:
        low = Decimal(descriptor.minimum)
        if number < low or (number == low and not descriptor.minimum_inclusive):
            return False
    if descriptor.maximum is not None:
        high = Decimal(descriptor.maximum)
        if number > high or (number == high and not descriptor.maximum_inclusive):
            return False
    return True


def _quantity_reading(value, descriptor: SemanticSensorDescriptor) -> Decimal | None:
    if value["quantity"]["unit"] != descriptor.unit:
        return None
    number = value["quantity"]["number"]
    if not isinstance(number, Decimal) or not number.is_finite() or not _within_bounds(number, descriptor):
        return None
    if descriptor.conversion is not None:
        return to_display(number, descriptor.conversion)
    return number


def _known_symbol(symbol, descriptor: SemanticSensorDescriptor) -> str | None:
    if not symbol["known"] or symbol["namespace"] != descriptor.fact_id:
        return None
    if descriptor.symbols and symbol["token"] not in descriptor.symbols:
        return None
    return symbol["token"]


def _symbols_reading(symbols, descriptor: SemanticSensorDescriptor) -> str | None:
    tokens = [_known_symbol(symbol, descriptor) for symbol in symbols]
    return None if None in tokens else ", ".join(tokens)


def _typed_reading(value, descriptor: SemanticSensorDescriptor):
    """Return the state of one admitted typed value, or None when it is not valid."""
    kind = value["kind"]
    if kind != descriptor.kind or value[kind] is None:
        return None
    if kind == "quantity":
        return _quantity_reading(value, descriptor)
    if kind == "symbol":
        return _known_symbol(value["symbol"], descriptor)
    if kind == "symbols":
        return _symbols_reading(value["symbols"], descriptor)
    if kind == "boolean":
        return "true" if value["boolean"] else "false"
    if kind == "time":
        moment = _EPOCH + timedelta(microseconds=int(value["time"]["unix_nanoseconds"]) // 1000)
        return moment.isoformat()
    return value["text"]


def _promoted(fact) -> bool:
    """Return whether a source publishes the fact as promoted, whatever its reading is now."""
    qualities = [candidate["quality"] for candidate in fact["candidates"]]
    return any(quality is not None and quality["qualification"] in _PROMOTABLE
               and quality["promotion"] == "promoted" for quality in qualities)


def _admitted_value(asset, fact):
    """Return the one fresh, available, unconflicted value of a fact, else None."""
    if fact["conflicts"] or len(fact["candidates"]) != 1:
        return None
    candidate = fact["candidates"][0]
    if candidate["value"] is None or not _source_admitted(asset["snapshot"], candidate):
        return None
    quality = candidate["quality"]
    if (quality["qualification"] not in _PROMOTABLE or quality["promotion"] != "promoted"
            or quality["validity"] != "good" or quality["availability"] != "available"):
        return None
    evaluations = [e for e in asset["evaluation"]["facts"]
                   if (e["candidate_id"], e["candidate_revision"])
                   == (candidate["candidate_id"], candidate["revision"])]
    if (len(evaluations) != 1 or evaluations[0]["freshness"] != "fresh"
            or evaluations[0]["effective_availability"] != "available"):
        return None
    return candidate["value"]


def admitted_reading(read, asset, fact, descriptor: SemanticSensorDescriptor):
    """Return the display value of one admitted fact of a read, or None."""
    value = _admitted_value(asset, fact)
    if value is None or read.outlived(asset, fact["candidates"][0]):
        return None
    return _typed_reading(value, descriptor)


class SemanticSnapshotSensor(CoordinatorEntity, SensorEntity):
    """A read-only view; admission never changes the entity's semantic identity."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_icon = "mdi:chart-line"

    def __init__(self, coordinator, asset_id, key, descriptor, device, *, unique_id, component=None):
        super().__init__(coordinator)
        self._device = device
        self._asset_id = asset_id
        self._key = key
        self._element = element_key(key["fact_id"], key["dimensions"])
        self.descriptor = descriptor
        self._attr_unique_id = unique_id
        translation = element_translation(descriptor.fact_id, component)
        if translation is None:
            self._attr_name = element_label(descriptor.fact_id, component)
        else:
            self._attr_translation_key, self._attr_translation_placeholders = translation
        present_diagnostic(self, descriptor.fact_id, descriptor.planes)
        self._consumer = None
        self.describe(descriptor)
        self._added = False
        # False for an element that an M2M entity shows: this sensor then only
        # gives that entity the graph's admission and device.
        self.shown = True
        # A diagnostic or advanced element, and one without a reading now, is
        # created hidden. It is always created enabled.
        self._attr_entity_registry_visible_default = (
            visible_by_default(descriptor.fact_id, descriptor.planes) and self._reading() is not None)

    def describe(self, descriptor):
        """Validate and present by the current declaration; the identity and name stay."""
        self.descriptor = descriptor
        if self._consumer is None:
            self._attr_native_unit_of_measurement = descriptor.display_unit
            self._attr_device_class = descriptor.device_class
            self._attr_state_class = descriptor.state_class

    def use_device(self, device, entry_id):
        """Report the current device, and move an added entity whose owner changed."""
        moved = device.identifier != self._device.identifier
        self._device = device
        # A heating join can move the same resource identifier to another registry device.
        if self._added and (moved or isinstance(device, JoinedDevice)):
            join_device(self, entry_id)

    def follow(self, consumer):
        """Show the reading of the single-asset consumer entity with this unique ID.

        A consumer descriptor always decides the value of its element, whether
        it appears before this sensor or after it. A reading that the graph
        withholds stays unavailable. ``consumer`` itself is not added to Home
        Assistant.
        """
        self._consumer = consumer
        self._attr_native_unit_of_measurement = getattr(consumer, "_attr_native_unit_of_measurement", None)
        self._attr_device_class = getattr(consumer, "_attr_device_class", None)
        self._attr_state_class = getattr(consumer, "_attr_state_class", None)
        self._attr_entity_category = getattr(consumer, "_attr_entity_category", None)
        if self._added:
            self._listen_to_consumer()
            self.async_write_ha_state()

    def _listen_to_consumer(self):
        self.async_on_remove(self._consumer.coordinator.async_add_listener(self.async_write_ha_state))

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self._added = True
        if self._consumer is not None:
            self._listen_to_consumer()

    @property
    def device_info(self):
        return self._device.device_info()

    def _observed(self):
        """Return the resource's home asset and its fact; no other observer replaces them.

        The pack version and the order of the qualifiers are not part of the
        identity. A fact that no lens carries as readable is not shown.
        """
        if (self._asset_id, self._element) not in self.coordinator.data.readable:
            return None
        for asset in self.coordinator.data.assets:
            if asset["asset_id"] == self._asset_id and asset["snapshot"] is not None:
                for fact in asset["snapshot"]["facts"]:
                    key = fact["key"]
                    if (all(key[member] == self._key[member] for member in ("pack_id", "fact_id"))
                            and element_key(key["fact_id"], key["dimensions"]) == self._element):
                        return asset, fact
        return None

    def _reading(self):
        coordinator = self.coordinator
        if not coordinator.last_update_success or coordinator.supported is not True or coordinator.data is None:
            return None
        observed = self._observed()
        return None if observed is None else admitted_reading(coordinator.data, *observed, self.descriptor)

    @property
    def withheld(self) -> bool:
        """Whether the newest cut refuses this reading.

        A failed read, and a cut whose lenses do not carry the fact, decide nothing.
        """
        coordinator = self.coordinator
        if not coordinator.last_update_success or coordinator.supported is not True or coordinator.data is None:
            return False
        if self._unavailable_reason() is not None:
            return True
        return (self._asset_id, self._element) in coordinator.data.carried and self._reading() is None

    @property
    def available(self):
        if self._consumer is not None:
            return not self.withheld and self._consumer.available
        return self._reading() is not None

    @property
    def native_value(self):
        if self._consumer is not None:
            return None if self.withheld else self._consumer.native_value
        return self._reading()

    @property
    def extra_state_attributes(self):
        """Report why the served cut has no detail for the resource's home asset."""
        if self._consumer is not None:
            return self._consumer.extra_state_attributes
        reason = self._unavailable_reason()
        return {} if reason is None else {"unavailable_reason": reason}

    def _unavailable_reason(self) -> str | None:
        read = self.coordinator.data
        if read is None:
            return None
        reasons = dict(read.listing.not_included)
        # The read of an admitted asset decides, whatever a later cut includes.
        reasons.update((asset["asset_id"], asset["unavailable_reason"]) for asset in read.assets)
        return reasons.get(self._asset_id)


class _Discovery:
    """Turn each successful read into the sensors that were not created before."""

    def __init__(self, data, entry_id: str, coordinator, m2m_entities) -> None:
        self._data = data
        self._m2m_entities = m2m_entities
        self._entry_id = entry_id
        self._coordinator = coordinator
        self._known: dict[str, SemanticSnapshotSensor] = {}
        coordinator.sensors = self._known
        self._devices: dict[tuple[str, str], AssetDevice] = {}
        # Devices whose lack of a parent the registry already reflects.
        self._unlinked: set[tuple[str, str]] = set()
        # Unique ID -> resource ID that the sensor describes.
        self._subjects: dict[str, str] = {}
        self._withheld: set[str] = set()
        self._heating = HeatingDevices(data, entry_id, coordinator.hass)

    def sensors(self) -> list[SemanticSnapshotSensor]:
        coordinator = self._coordinator
        if coordinator.supported is not True or not coordinator.last_update_success:
            return []
        read = coordinator.data
        self._heating.join(read)
        equipment = self._register_devices(read.composition)
        resources = {entry.resource_id: entry for entry in read.listing.resources}
        self._update_known(read, resources, equipment)
        found = []
        for asset in read.assets:
            for fact in () if asset["snapshot"] is None else asset["snapshot"]["facts"]:
                sensor = self._sensor(read, resources, asset["asset_id"], fact)
                if sensor is not None:
                    found.append(sensor)
        return found

    def _register_devices(self, composition: LensResult) -> dict[tuple[str, str], AssetDevice]:
        """Register every new or changed equipment, also a parent without entities."""
        devices = {}
        for device in (*equipment_devices(self._entry_id, composition), *self._heating.devices()):
            # A heating resource takes its parent only after that parent is registered.
            placed = self._heating.placed(devices.get(device.identifier, device))
            self._register(placed, composition)
            devices[device.identifier] = placed
        self._heating.link_devices()
        return devices

    def _register(self, device: AssetDevice, composition: LensResult) -> None:
        """Bring the registry entry of a new or changed device up to date.

        A registry entry keeps its parent while a registration names none, so a
        parent that a complete cut no longer shows is removed explicitly. A
        partial cut does not decide that. A joined device keeps the entry that
        its native setup registers.
        """
        if isinstance(device, JoinedDevice):
            self._devices[device.identifier] = device
            return
        unlinked = device.via_device is None and composition.cut.completeness == "complete"
        if self._devices.get(device.identifier) == device and (
                not unlinked or device.identifier in self._unlinked):
            return
        registry = dr.async_get(self._coordinator.hass)
        entry = registry.async_get_or_create(config_entry_id=self._entry_id, **device.device_info())
        self._devices[device.identifier] = device
        if not unlinked:
            self._unlinked.discard(device.identifier)
            return
        self._unlinked.add(device.identifier)
        if getattr(entry, "via_device_id", None) is not None:
            registry.async_update_device(entry.id, via_device_id=None)

    def _update_known(self, read, resources, equipment) -> None:
        """Give the existing sensors the catalog declaration and device of this read."""
        facts = {
            (asset["asset_id"], element_key(fact["key"]["fact_id"], fact["key"]["dimensions"])): fact
            for asset in read.assets if asset["snapshot"] is not None
            for fact in asset["snapshot"]["facts"]}
        placed = {item.resource.resource_id for item in read.composition.resources
                  if item.resource.state == "current"}
        on_lens = {resource_device_identifier(self._entry_id, resource_id) for resource_id in placed}
        complete = read.composition.cut.completeness == "complete"
        for unique_id, sensor in self._known.items():
            fact = facts.get((sensor._asset_id, sensor._element))
            if fact is not None:
                # A unit that nothing declares stays the one found at discovery.
                descriptor = descriptor_for(
                    fact["key"], read.catalog, sensor.descriptor.unit or _served_unit(fact))
                if descriptor is not None:
                    sensor.describe(descriptor)
            resource_id = self._subjects[unique_id]
            device = self._devices.get(sensor._device.identifier, sensor._device)
            decided = False
            if resource_id in placed:
                identity = FactIdentity(
                    sensor._asset_id, resource_id, sensor._key["fact_id"], sensor._key["dimensions"])
                try:
                    bound, _ = bind_equipment_device(
                        self._entry_id, identity, resources.get(resource_id), read.composition,
                        read.catalog.resource_kinds)
                except GraphReadError:
                    pass  # A component without a resolved owner keeps its last device.
                else:
                    device = equipment.get(bound.identifier, bound)
                    decided = True
            if complete and device.identifier not in on_lens:
                # A complete cut shows no parent for a device outside the lens.
                device = replace(device, via_device=None)
                decided = True
            device = self._heating.placed(device)
            if decided and (sensor.shown or unique_id in self._m2m_entities):
                self._register(device, read.composition)
            sensor.use_device(device, self._entry_id)

    def _sensor(self, read, resources, observer, fact) -> SemanticSnapshotSensor | None:
        key = fact["key"]
        descriptor = descriptor_for(key, read.catalog, _served_unit(fact))
        subject = None if descriptor is None else _subject(key, descriptor, resources)
        if subject is None:
            return None
        unique_id = resource_entity_unique_id(
            self._entry_id, subject.resource_id, key["fact_id"], key["dimensions"])
        consumed = self._consumed(unique_id, descriptor, observer)
        known = self._known.get(unique_id)
        if known is not None and (known.shown or consumed):
            return None
        carried = (subject.asset_id, element_key(key["fact_id"], key["dimensions"])) in read.carried
        if not consumed and not (carried and _promoted(fact)):
            return None
        if shown_by_existing_entity(self._data, read, subject, key["fact_id"]):
            return None
        identity = FactIdentity(observer, subject.resource_id, key["fact_id"], key["dimensions"])
        try:
            device, component = bind_equipment_device(
                self._entry_id, identity, subject, read.composition, read.catalog.resource_kinds)
        except GraphReadError as exc:
            if unique_id not in self._withheld:
                self._withheld.add(unique_id)
                _LOGGER.warning("Semantic element %s has no device: %s", key["fact_id"], exc)
            return None
        device = self._heating.placed(device)
        sensor = SemanticSnapshotSensor(
            self._coordinator, subject.asset_id, key, descriptor, device,
            unique_id=unique_id, component=component)
        self._known[unique_id] = sensor
        self._subjects[unique_id] = subject.resource_id
        if not consumed or unique_id in self._m2m_entities:
            # Adding an entity leaves an earlier run's parent in the registry.
            self._register(device, read.composition)
        if not consumed:
            return sensor
        sensor.shown = False
        entity = self._m2m_entities.get(unique_id)
        if entity is not None:
            entity.follow_graph(sensor)
        return None

    def _consumed(self, unique_id, descriptor, observer) -> bool:
        """Return whether an M2M consumer shows this element, or owns it on its bound asset."""
        return (unique_id in self._m2m_entities
                or unique_id in _consumer_unique_ids(self._data, descriptor.pack_id)
                or (descriptor.legacy_covered
                    and observer == _legacy_bound_asset(self._data, descriptor.pack_id)))


def setup_semantic_snapshot_sensors(data, entry_id, async_add_entities, m2m_entities=None):
    """Discover supported keys once, retaining entities through missing/lost reads.

    ``m2m_entities`` holds the added M2M entities by unique ID; the platform
    setup fills it and discovery reads it on every update.
    """
    m2m_entities = {} if m2m_entities is None else m2m_entities
    coordinator = data.semantic_snapshot_coordinator
    if coordinator is None:
        if not data.semantic_snapshot_attached:
            def setup_when_ready():
                entities = setup_semantic_snapshot_sensors(data, entry_id, async_add_entities, m2m_entities)
                if entities:
                    async_add_entities(entities)

            when_snapshot_attached(data, setup_when_ready)
        return []
    discovery = _Discovery(data, entry_id, coordinator, m2m_entities)

    def add_discovered():
        entities = discovery.sensors()
        if entities:
            async_add_entities(entities)

    # Subscribed before the first pass, so that every entity that pass hands to
    # the graph hears an update only after discovery has applied it.
    data.listeners.unsub_listeners.append(coordinator.async_add_listener(add_discovered))
    return discovery.sensors()
