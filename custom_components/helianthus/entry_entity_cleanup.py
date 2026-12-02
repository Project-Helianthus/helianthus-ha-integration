"""Entity and device registry reconciliation of one Helianthus config entry."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import TYPE_CHECKING

from .admission import (
    REPAIR_EMPTY_INVENTORY_UNTRUSTED,
    status_admission_trusted,
    update_effective_admission,
)
from .const import DOMAIN
from .device_ids import build_radio_bus_key, should_remove_missing_radio_bus_key
from .entry_devices import (
    is_stale_bus_identifier,
    stale_bus_address_unique_id,
)
from .entry_ownership import iter_identifier_pairs

if TYPE_CHECKING:
    from .entry_coordinators import DomainCoordinators
    from .entry_devices import DeviceIdentities

_LOGGER = logging.getLogger(__package__)

# Suffixes of the circuit sensors the integration creates. Trusted cleanup
# matches only these, so a circuit-sensor registry row with any other suffix
# stays as it is.
CIRCUIT_SENSOR_SPARSE_KEYS = (
    "circuit_flow_temperature",
    "circuit_flow_temperature_setpoint",
    "calc_flow_temp_c",
    "circuit_mixer_position",
    "circuit_state",
    "circuit_room_humidity",
    "circuit_dew_point_temperature",
    "circuit_pump_operating_time_total",
    "circuit_pump_start_count_total",
)


def _cylinder_count_is_published(setup_fm5_mode: str, current_fm5_mode: str) -> bool:
    """Return whether the FM5 cylinder count can prune cylinder registry rows.

    Only an INTERPRETED mode publishes a cylinder count; any other mode carries
    no cylinder evidence. The count read at setup is used only while the mode
    was INTERPRETED then and still is.
    """
    return setup_fm5_mode == "INTERPRETED" and current_fm5_mode == "INTERPRETED"


def _record_disabled_sparse_entities(
    entity_entries: tuple,
    seen_disabled: set[str],
    is_candidate: Callable[[str], bool],
) -> None:
    """Record in ``seen_disabled`` every sparse entity that is disabled now.

    The integration never writes the enabled state of an entity; a disabled
    entity was disabled by someone else and stays disabled. The record only
    lets entry setup recognise a later enable of that entity in this Home
    Assistant run.
    """
    for entity_entry in entity_entries:
        unique_id = str(entity_entry.unique_id or "")
        if entity_entry.platform != DOMAIN or not is_candidate(unique_id):
            continue
        if entity_entry.disabled_by is not None:
            seen_disabled.add(unique_id)


def claim_sparse_reloads(reloaded: set[str], unique_ids: list[str]) -> list[str]:
    """Record and return the IDs that have not caused a reload in this run."""
    claimed = sorted(set(unique_ids) - reloaded)
    reloaded.update(claimed)
    return claimed


# ADR-027: build set of merged B524 slot prefixes for entity cleanup.
# bus_key format: "g0c-i01" -> unique_id slot format: "0c-01"
def _bus_key_to_uid_slot(bk: str) -> str:
    return bk.replace("g", "").replace("-i", "-")


class EntryEntityReconciler:
    """Reconcile one entry's entity and device registry rows with live data.

    The object holds the admission clean-up state of the entry (the shared
    consecutive-observation counts, whether the trusted clean-up is admitted
    and whether it has run) and the record of sparse unique IDs seen disabled
    in this Home Assistant run). Entry setup calls it from listeners and
    after platform forwarding. Each check reads current data from the
    coordinators it received.
    """

    def __init__(
        self,
        hass: object,
        entry: object,
        *,
        device_registry: object,
        entity_registry: object,
        coordinators: DomainCoordinators,
        identities: DeviceIdentities,
        admission: dict,
        sparse_seen_disabled_ids: set[str],
        parse_identifier_index: Callable[[str, str], int | None],
    ) -> None:
        from homeassistant.helpers import device_registry as dr
        from homeassistant.helpers import entity_registry as er

        self._dr = dr
        self._er = er
        self._entry_id = entry.entry_id
        self._device_registry = device_registry
        self._entity_registry = entity_registry
        self._coordinators = coordinators
        self._identities = identities
        self._admission = admission
        self._parse_identifier_index = parse_identifier_index
        self.sparse_seen_disabled_ids = sparse_seen_disabled_ids
        self.cleanup_counts = hass.data.setdefault(DOMAIN, {}).setdefault(
            "_admission_cleanup_counts", {}
        )
        self.cleanup_allowed = False
        self.cleanup_ran = False
        self._compile_unique_id_patterns(re.escape(entry.entry_id))
        self._b524_merged_uid_prefixes = frozenset(
            f"{entry.entry_id}-radio-{_bus_key_to_uid_slot(bus_key)}-sensor-"
            for bus_key in identities.b524_merge_targets
        )

    def _compile_unique_id_patterns(self, escaped_entry_id: str) -> None:
        """Compile the sparse and radio unique-ID patterns of the entry."""
        self.radio_sensor_unique_id_re = re.compile(
            rf"^{escaped_entry_id}-radio-(?P<group>[0-9a-f]{{2}})-(?P<instance>\d{{2}})-sensor-(?P<key>.+)$"
        )
        self.radio_connected_unique_id_re = re.compile(
            rf"^{escaped_entry_id}-radio-(?P<group>[0-9a-f]{{2}})-(?P<instance>\d{{2}})-connected$"
        )
        self.solar_unique_id_re = re.compile(
            rf"^{escaped_entry_id}-solar-(?P<kind>sensor|binary)-(?P<key>.+)$"
        )
        self.cylinder_unique_id_re = re.compile(
            rf"^{escaped_entry_id}-cylinder-(?P<index>\d+)-(?:(?:config-(?P<config_key>.+))|(?P<kind>temperature))$"
        )
        self.status_sparse_unique_ids = frozenset(
            {
                f"daemon-{self._entry_id}-admission_repair_code",
            }
        )
        self.boiler_temp_unique_id_re = re.compile(
            rf"^{escaped_entry_id}-boiler-(?P<key>flow_temperature|(?:return|dhw|dhw_storage)_temperature_c)$"
        )
        self.boiler_sensor_sparse_unique_id_re = re.compile(
            rf"^{escaped_entry_id}-boiler-sensor-(?P<key>service_time_remaining)$"
        )
        self.boiler_number_unique_id_re = re.compile(
            rf"^{escaped_entry_id}-boiler-number-(?P<key>.+)$"
        )
        self.boiler_text_unique_id_re = re.compile(
            rf"^{escaped_entry_id}-boiler-text-(?P<key>installer_phone_number)$"
        )
        sensor_keys = "|".join(
            re.escape(key)
            for key in sorted(CIRCUIT_SENSOR_SPARSE_KEYS, key=len, reverse=True)
        )
        self.circuit_sensor_unique_id_re = re.compile(
            rf"^{escaped_entry_id}-circuit-(?P<index>\d+)-sensor-"
            rf"(?P<key>{sensor_keys})$"
        )
        self.circuit_number_unique_id_re = re.compile(
            rf"^{escaped_entry_id}-circuit-(?P<index>\d+)-number-(?P<key>.+)$"
        )
        self.adapter_hw_unique_id_re = re.compile(
            rf"^{escaped_entry_id}-adapter-hw-(?P<key>.+)$"
        )
        self.zone_demand_unique_id_re = re.compile(
            rf"^{escaped_entry_id}-zone-(?P<zone_id>.+)-heating-demand$"
        )
        self.zone_valve_unique_id_re = re.compile(
            rf"^{escaped_entry_id}-zone-(?P<zone_id>.+)-sensor-zone_valve_position$"
        )
        self.dhw_demand_unique_id = f"{self._entry_id}-dhw-dhw-heating-demand"
        self.system_text_unique_id_re = re.compile(
            rf"^{escaped_entry_id}-system-text-(?P<key>installer_name|installer_phone_number)$"
        )

    def record_cleanup_evidence(self, current_devices: list[dict]) -> bool:
        """Count one admission observation; return whether the clean-up is admitted.

        The count of the entry grows on each trusted observation with a
        non-empty inventory and drops to zero on any other one. The trusted
        clean-up is admitted from the second consecutive trusted observation.
        """
        status_coordinator = self._coordinators.status_coordinator
        update_effective_admission(status_coordinator, current_devices)
        if status_admission_trusted(status_coordinator) and current_devices:
            self.cleanup_counts[self._entry_id] = int(self.cleanup_counts.get(self._entry_id) or 0) + 1
        else:
            self.cleanup_counts[self._entry_id] = 0
        self.cleanup_allowed = self.cleanup_counts.get(self._entry_id, 0) >= 2
        return self.cleanup_allowed

    def _entry_entities(self) -> tuple:
        return tuple(self._er.async_entries_for_config_entry(self._entity_registry, self._entry_id))

    def _device_has_entities(self, device_id: str) -> bool:
        return any(
            entity_entry.device_id == device_id
            for entity_entry in self._entity_registry.entities.values()
        )

    def _current_fm5_payload(self) -> dict:
        fm5_coordinator = self._coordinators.fm5_coordinator
        payload = fm5_coordinator.data if fm5_coordinator else None
        return payload if isinstance(payload, dict) else {}

    def _current_fm5_mode(self) -> str:
        return str(self._current_fm5_payload().get("fm5_semantic_mode") or "ABSENT").strip().upper()

    def _is_sparse_entity_candidate(self, unique_id: str | None) -> bool:
        if not unique_id:
            return False
        return (
            unique_id in self.status_sparse_unique_ids
            or unique_id == self.dhw_demand_unique_id
            or self.radio_sensor_unique_id_re.match(unique_id) is not None
            or self.solar_unique_id_re.match(unique_id) is not None
            or self.cylinder_unique_id_re.match(unique_id) is not None
            or self.boiler_temp_unique_id_re.match(unique_id) is not None
            or self.boiler_sensor_sparse_unique_id_re.match(unique_id) is not None
            or self.boiler_number_unique_id_re.match(unique_id) is not None
            or self.boiler_text_unique_id_re.match(unique_id) is not None
            or self.circuit_sensor_unique_id_re.match(unique_id) is not None
            or self.circuit_number_unique_id_re.match(unique_id) is not None
            or self.adapter_hw_unique_id_re.match(unique_id) is not None
            or self.zone_demand_unique_id_re.match(unique_id) is not None
            or self.zone_valve_unique_id_re.match(unique_id) is not None
            or self.system_text_unique_id_re.match(unique_id) is not None
        )

    def _radio_bus_key_from_unique_id(self, unique_id: str | None) -> str | None:
        if not unique_id:
            return None
        for pattern in (self.radio_sensor_unique_id_re, self.radio_connected_unique_id_re):
            match = pattern.match(unique_id)
            if match is None:
                continue
            return build_radio_bus_key(
                int(match.group("group"), 16),
                int(match.group("instance")),
            )
        return None

    def cleanup_obsolete_entity_registry_entries(self) -> None:
        entry_id = self._entry_id
        identities = self._identities
        removed = 0
        for entity_entry in self._entry_entities():
            if entity_entry.platform != DOMAIN:
                continue
            unique_id = str(entity_entry.unique_id or "")
            remove_entry = False
            if entity_entry.domain in {"fan", "valve", "switch"}:
                remove_entry = True
            elif stale_bus_address_unique_id(unique_id, entry_id, identities.known_bus_devices):
                remove_entry = True
            elif entity_entry.domain == "number" and re.match(
                rf"^{re.escape(entry_id)}-cylinder-\d+-number-",
                unique_id,
            ):
                remove_entry = True
            # ADR-027: remove redundant sensor entities from merged B524 slots.
            elif entity_entry.domain == "sensor" and any(
                unique_id.startswith(prefix) for prefix in self._b524_merged_uid_prefixes
            ):
                remove_entry = True
            elif (radio_bus_key := self._radio_bus_key_from_unique_id(unique_id)) is not None:
                remove_entry = should_remove_missing_radio_bus_key(
                    radio_bus_key,
                    identities.known_radio_bus_keys,
                    set(identities.b524_merge_targets),
                )
            else:
                cylinder_match = self.cylinder_unique_id_re.match(unique_id)
                if (
                    cylinder_match
                    and int(cylinder_match.group("index")) not in identities.known_cylinder_indexes
                    and _cylinder_count_is_published(identities.known_fm5_mode, self._current_fm5_mode())
                ):
                    remove_entry = True
            if remove_entry:
                self._entity_registry.async_remove(entity_entry.entity_id)
                removed += 1
        if removed:
            _LOGGER.info(
                "Helianthus cleanup removed %d obsolete entities for entry %s",
                removed,
                entry_id,
            )

    def cleanup_nonexportable_radio_registry_entries(
        self,
        radio_keys: set[str],
        reason: str,
    ) -> None:
        identities = self._identities
        if not radio_keys:
            radio_keys = set()
        radio_keys_to_remove = set(radio_keys)
        removed_entities = 0
        for entity_entry in self._entry_entities():
            if entity_entry.platform != DOMAIN:
                continue
            unique_id = str(entity_entry.unique_id or "")
            radio_bus_key = self._radio_bus_key_from_unique_id(unique_id)
            if radio_bus_key is None:
                continue
            if radio_bus_key not in radio_keys_to_remove and not should_remove_missing_radio_bus_key(
                radio_bus_key,
                identities.known_radio_bus_keys,
                set(identities.b524_merge_targets),
            ):
                continue
            self._entity_registry.async_remove(entity_entry.entity_id)
            removed_entities += 1

        removed_devices = 0
        radio_prefix = f"{self._entry_id}-radio-"
        for device_entry in tuple(self._dr.async_entries_for_config_entry(self._device_registry, self._entry_id)):
            remove_device = False
            for identifier_domain, token in iter_identifier_pairs(device_entry.identifiers):
                if identifier_domain != DOMAIN or not token.startswith(radio_prefix):
                    continue
                radio_bus_key = token[len(radio_prefix):]
                if radio_bus_key in radio_keys_to_remove or should_remove_missing_radio_bus_key(
                    radio_bus_key,
                    identities.known_radio_bus_keys,
                    set(identities.b524_merge_targets),
                ):
                    remove_device = True
                    break
            if not remove_device:
                continue
            if self._device_has_entities(device_entry.id):
                continue
            self._device_registry.async_remove_device(device_entry.id)
            removed_devices += 1

        if removed_entities or removed_devices:
            _LOGGER.info(
                "Helianthus cleanup removed %d entities and %d devices for non-exportable radio slots %s (%s)",
                removed_entities,
                removed_devices,
                sorted(radio_keys),
                reason,
            )

    def cleanup_obsolete_devices(self, reason: str) -> None:
        entry_id = self._entry_id
        identities = self._identities
        # Remove stale calendar entities with old zone_N unique_id format
        # (pre-fix: B555 zone indices were used directly instead of semantic zone IDs).
        _stale_schedule_re = re.compile(
            rf"^{re.escape(entry_id)}-schedule-zone_\d+-"
        )
        stale_removed = 0
        for entity_entry in tuple(self._entry_entities()):
            uid = str(entity_entry.unique_id or "")
            if _stale_schedule_re.match(uid):
                self._entity_registry.async_remove(entity_entry.entity_id)
                stale_removed += 1
        if stale_removed:
            _LOGGER.info(
                "Helianthus cleanup removed %d stale schedule entities for entry %s (%s)",
                stale_removed,
                entry_id,
                reason,
            )

        removed = 0
        for device_entry in tuple(self._dr.async_entries_for_config_entry(self._device_registry, entry_id)):
            identifier_pairs = iter_identifier_pairs(device_entry.identifiers)
            domain_tokens = [
                token for identifier_domain, token in identifier_pairs if identifier_domain == DOMAIN
            ]
            if not domain_tokens:
                continue
            remove_device = False
            for token in domain_tokens:
                if token in {
                    f"{entry_id}-boiler-burner",
                    f"{entry_id}-boiler-hydraulics",
                }:
                    remove_device = True
                    break
                if is_stale_bus_identifier(token, entry_id, identities.known_bus_devices):
                    remove_device = True
                    break
                if token.startswith(f"{entry_id}-zone-"):
                    remove_device = True
                    break
                cylinder_index = self._parse_identifier_index(token, f"{entry_id}-cylinder-")
                if (
                    cylinder_index is not None
                    and cylinder_index not in identities.known_cylinder_indexes
                    and _cylinder_count_is_published(identities.known_fm5_mode, self._current_fm5_mode())
                ):
                    remove_device = True
                    break
                # ADR-027: remove shadow radio device for merged B524 function modules.
                radio_prefix = f"{entry_id}-radio-"
                if token.startswith(radio_prefix):
                    radio_bus_key = token[len(radio_prefix):]
                    if should_remove_missing_radio_bus_key(
                        radio_bus_key,
                        identities.known_radio_bus_keys,
                        set(identities.b524_merge_targets),
                    ):
                        remove_device = True
                        break
            if not remove_device:
                continue
            if self._device_has_entities(device_entry.id):
                continue
            self._device_registry.async_remove_device(device_entry.id)
            removed += 1
        if removed:
            _LOGGER.info(
                "Helianthus cleanup removed %d obsolete devices for entry %s (%s)",
                removed,
                entry_id,
                reason,
            )

    def record_disabled_sparse_entities(self) -> None:
        """Record disabled rows so a subsequent user enable can be recognised."""
        _record_disabled_sparse_entities(
            self._entry_entities(),
            self.sparse_seen_disabled_ids,
            self._is_sparse_entity_candidate,
        )

    def run_trusted_cleanup(self, reason: str) -> None:
        if self.cleanup_ran:
            return
        if not self.cleanup_allowed:
            _LOGGER.info(
                "Helianthus cleanup skipped for entry %s until admission and inventory are trusted (%s)",
                self._entry_id,
                self._admission.get("repair_code") or REPAIR_EMPTY_INVENTORY_UNTRUSTED,
            )
            return
        self.cleanup_obsolete_entity_registry_entries()
        self.record_disabled_sparse_entities()
        self.cleanup_obsolete_devices(reason)
        self.cleanup_ran = True
