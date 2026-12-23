"""Settings that Home Assistant sends as one shared semantic operation.

A request takes its revisions from a snapshot that is read just before it. A
heating entity chooses the operation or the driver method from that snapshot.
After a request was sent, the driver method is never used.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError

from .graphql import GraphQLClientError, GraphQLResponseError
from .semantic_snapshot import SemanticSnapshotError, fetch_semantic_snapshot
from .unit_conversion import UnitConversion, to_wire

if TYPE_CHECKING:
    from .entry_runtime import HelianthusRuntime
    from .semantic_snapshot_coordinator import SemanticRead, SemanticSnapshotCoordinator
    from .thermal_lens_entities import NativeRecord

_LOGGER = logging.getLogger(__name__)
_THERMAL_PACK = "helianthus.pack.thermal"
# The longest wait that the gateway's operation contract accepts.
_TIMEOUT_MS = 5000
_CONFIRMED = frozenset({"protocol_ack", "readback_confirmed"})

SEMANTIC_OPERATION_MUTATION = """
mutation SemanticOperation($input: semantic_operation_input!) {
  semantic_operation(input: $input) {
    status
    kernel_outcome
    delivery
    acknowledgement
    readback_relation
    reason
  }
}
"""


@dataclass(frozen=True)
class OperationSetting:
    """One setting: the capability a resource needs, its operation and the argument."""

    capability: str
    operation: str
    argument: str
    pack: str = _THERMAL_PACK


ZONE_TEMPERATURE = OperationSetting(
    "thermal.capability.set_temperature", "thermal.operation.set_temperature",
    "thermal.setpoint.temperature_setpoint")
DHW_MODE_SETTING = OperationSetting(
    "thermal.capability.set_dhw_mode", "thermal.operation.set_dhw_mode", "thermal.mode.dhw")
ZONE_MODE_SETTING = OperationSetting(
    "thermal.capability.set_zone_mode", "thermal.operation.set_zone_mode", "thermal.mode.zone")
# The quick veto. Its duration and setpoint are parameters of the same request.
ZONE_HOLD_SETTING = OperationSetting(
    "thermal.capability.set_hold", "thermal.operation.set_hold", "thermal.hold.state")
DHW_TEMPERATURE_SETTING = OperationSetting(
    "thermal.capability.set_dhw_temperature", "thermal.operation.set_dhw_temperature",
    "thermal.setpoint.dhw_temperature_setpoint")
HEATING_FLOW_MAXIMUM_SETTING = OperationSetting(
    "thermal.capability.set_heat_generator_heating_flow_temperature_maximum",
    "thermal.operation.set_heat_generator_heating_flow_temperature_maximum",
    "thermal.limit.heat_generator_heating_flow_temperature_maximum")


def symbol_value(namespace: str, token: str) -> dict[str, Any]:
    """Return the wire value of one symbol of a field."""
    return {"kind": "symbol", "symbol": {"namespace": namespace, "token": token, "known": True}}


def quantity_value(number: Decimal, unit: str) -> dict[str, Any]:
    """Return the wire value of an exact quantity in its wire unit."""
    sign, digits, exponent = number.as_tuple()
    text = "".join(map(str, digits))
    coefficient = text.rstrip("0") or "0"
    exponent = 0 if coefficient == "0" else exponent + len(text) - len(coefficient)
    return {"kind": "quantity", "quantity": {
        "number": {"coefficient": ("-" if sign and coefficient != "0" else "") + coefficient,
                   "exponent10": exponent}, "unit": unit}}


def temperature_value(celsius: float) -> dict[str, Any]:
    """Return degrees Celsius as an exact kelvin quantity."""
    return quantity_value(to_wire(Decimal(str(celsius)), UnitConversion.KELVIN_POINT_TO_CELSIUS), "unit.kelvin")


def duration_value(hours: float) -> dict[str, Any]:
    """Return hours as an exact quantity in seconds."""
    return quantity_value(Decimal(str(hours)) * 3600, "unit.second")


def _wire_value(setting: OperationSetting, value: float | str) -> dict[str, Any]:
    """Return a mode as a symbol of its field, and degrees Celsius as an exact kelvin quantity."""
    if isinstance(value, str):
        return symbol_value(setting.argument, value)
    return temperature_value(value)


def _joined_asset(read: SemanticRead | None, record: NativeRecord) -> tuple[str, str] | None:
    """Return the resource that the native record names and its home asset."""
    resource_id = None if read is None else (read.native or {}).get(record)
    return next(((entry.resource_id, entry.asset_id) for entry in (() if read is None else read.listing.resources)
                 if entry.resource_id == resource_id), None)


async def _read_snapshot(client: Any, asset_id: str) -> Mapping[str, Any]:
    try:
        view = await fetch_semantic_snapshot(client, [asset_id])
    except (GraphQLClientError, SemanticSnapshotError) as exc:
        raise HomeAssistantError(f"Helianthus write not sent: the semantic snapshot is unavailable ({exc})") from exc
    snapshot = next((asset["snapshot"] for asset in view["assets"] if asset["asset_id"] == asset_id), None)
    if snapshot is None:
        raise HomeAssistantError("Helianthus write not sent: the semantic snapshot is unavailable")
    return snapshot


def _capability(
    read: SemanticRead, snapshot: Mapping[str, Any], resource_id: str, setting: OperationSetting,
) -> Mapping[str, Any] | None:
    """Return the capability of the resource for one setting, joined by the resource of its service."""
    services = {service["instance_id"] for lens in read.lenses.values() for service in lens.services
                if service["resource"] == resource_id}
    found = [item for item in snapshot["capabilities"]
             if item["service_instance"] in services and item["definition"]["id"] == setting.capability
             and item["definition"]["pack"]["id"] == setting.pack]
    if len(found) > 1:
        raise HomeAssistantError("Helianthus write not sent: the resource has more than one such capability")
    return found[0] if found else None


def _request(
    snapshot: Mapping[str, Any], capability: Mapping[str, Any], setting: OperationSetting,
    values: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    definition = capability["definition"]
    return {
        "asset_id": snapshot["asset_id"],
        "binding_id": capability["binding_id"],
        "capability_instance_id": capability["instance_id"],
        "operation": {"pack": dict(definition["pack"]), "id": setting.operation, "version": definition["version"]},
        "arguments": [{"id": name, "value": dict(values[name])} for name in sorted(values)],
        "expected_semantic_revision": snapshot["revisions"]["semantic"],
        "expected_capability_revision": snapshot["revisions"]["capabilities"],
        "expected_capability_instance_revision": capability["revision"],
        "expected_source_epoch_id": capability["source_epoch_id"],
        "expected_driver_generation": capability["driver_generation"],
        "preconditions": [],
        "timeout_ms": _TIMEOUT_MS,
    }


async def _send(client: Any, request: dict[str, Any]) -> Mapping[str, Any]:
    """Send one request once; the client's own retries would send the operation again."""
    try:
        payload = await client.execute(SEMANTIC_OPERATION_MUTATION, {"input": request}, retries=0)
    except GraphQLResponseError as exc:
        raise HomeAssistantError(f"Helianthus write refused by the gateway: {_codes(exc.errors)}") from exc
    except GraphQLClientError as exc:
        raise HomeAssistantError(
            f"Helianthus write result is unknown ({type(exc).__name__}); nothing more was sent") from exc
    result = payload.get("semantic_operation") if isinstance(payload, dict) else None
    if not isinstance(result, dict) or not isinstance(result.get("status"), str):
        raise HomeAssistantError("Helianthus write result is unknown (malformed reply); nothing more was sent")
    return result


def _codes(errors: object) -> str:
    rows = [row for row in errors if isinstance(row, dict)] if isinstance(errors, list) else []
    codes = [str((row.get("extensions") or {}).get("code") or row.get("message") or "") for row in rows]
    return ", ".join(code for code in codes if code) or "no reason"


def _revision_conflict(result: Mapping[str, Any]) -> bool:
    """Return whether the gateway sent nothing because a revision of the request was old."""
    reason = str(result.get("reason") or "")
    return (result["status"] == "failed" and result.get("delivery") == "not_sent"
            and reason.rpartition(":")[2] == "revision_conflict")


def _report(result: Mapping[str, Any]) -> None:
    status, reason = result["status"], result.get("reason") or "no reason"
    if status in _CONFIRMED:
        return
    if status == "failed":
        raise HomeAssistantError(f"Helianthus write failed: {reason}")
    raise HomeAssistantError(f"Helianthus write result is unknown ({status}, {reason}); nothing more was sent")


async def async_send_operation(
    coordinator: SemanticSnapshotCoordinator, client: Any, resource_id: str, asset_id: str,
    setting: OperationSetting, value: Mapping[str, Any], parameters: Mapping[str, Mapping[str, Any]] | None = None,
) -> bool:
    """Send one wire value to the capability of a resource as a semantic operation.

    Return false, with nothing sent, when the snapshot read just before the
    request has no such capability for the resource. A revision conflict causes
    one new read and one new request. Every other result that is not a
    confirmation raises.
    """
    read = coordinator.data
    values = {setting.argument: value, **(parameters or {})}
    snapshot = await _read_snapshot(client, asset_id)
    capability = _capability(read, snapshot, resource_id, setting)
    if capability is None:
        return False
    result = await _send(client, _request(snapshot, capability, setting, values))
    if _revision_conflict(result):
        _LOGGER.debug("Semantic operation %s: revision conflict, reading the snapshot again", setting.operation)
        snapshot = await _read_snapshot(client, asset_id)
        capability = _capability(read, snapshot, resource_id, setting)
        if capability is None:
            raise HomeAssistantError("Helianthus write failed: the resource no longer has the capability")
        result = await _send(client, _request(snapshot, capability, setting, values))
    _report(result)
    await coordinator.async_request_refresh()
    return True


async def async_send_setting(
    runtime: HelianthusRuntime | None, record: NativeRecord, setting: OperationSetting, value: float | str,
    parameters: Mapping[str, Mapping[str, Any]] | None = None,
) -> bool:
    """Send one heating setting of the joined resource as a semantic operation.

    Return false, with nothing sent, when the native record names no resource or
    the resource does not have the capability; the caller then uses the driver
    method.
    """
    coordinator = None if runtime is None else runtime.semantic_snapshot_coordinator
    read = None if coordinator is None or coordinator.supported is not True else coordinator.data
    joined = _joined_asset(read, record)
    if joined is None:
        return False
    return await async_send_operation(
        coordinator, runtime.connection.client, *joined, setting, _wire_value(setting, value), parameters)
