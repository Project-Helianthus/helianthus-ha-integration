"""B503 boiler active-error diagnostic sensor (plan §M4_HA).

Surfaces :code:`vaillant_errors.first_active_error` as a HA sensor entity
gated by :code:`vaillant_capabilities.vaillant_b503.reason`. Follows the lifecycle
rules from plan AD11 (3-poll hysteresis on NOT_SUPPORTED flips) and
AD15 (state transitions per capability reason). No F.xxx translation
(AD05) — native_value is the raw decimal integer from GraphQL.

This module is test-surface oriented: the coordinator exposes
``async_refresh_once()`` and ``should_create_entity()`` so unit tests
can drive the lifecycle without spinning up a full HA loop. Production
``async_setup_entry`` wiring will be added by the platform integration
step; the sensor + coordinator classes here are the load-bearing
pieces.
"""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator_ebusreg import call_ebus_member, ebus_member_keys
from .graphql import GraphQLResponseError


_LOGGER = logging.getLogger(__name__)

# Plan AD11 — number of consecutive NOT_SUPPORTED polls required to
# destroy the entity after it has been created. The first two polls
# keep the entity alive (state=unavailable) so a transient capability
# flip does not churn the entity registry.
NOT_SUPPORTED_HYSTERESIS_POLLS = 3

# Capability reason enum values that keep the entity alive but report
# state=unavailable per plan AD15.
_UNAVAILABLE_REASONS = frozenset({"TRANSPORT_DOWN", "UNKNOWN", "SESSION_BUSY"})
_AVAILABLE_REASON = "AVAILABLE"
_NOT_SUPPORTED_REASON = "NOT_SUPPORTED"

CALL_B503_STATE = """
mutation VaillantB503State($key: member_key_input!, $input: String) {
  ebusreg_call(key: $key, input: $input) {
    native
    error
  }
}
"""


def _coerce_int(value: Any) -> int | None:
    """Coerce to int; return None for bools, None, or non-numeric values."""
    if isinstance(value, bool):
        return None
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_slots(raw: Any) -> list[int | None]:
    """Normalize the 5-slot error history array.

    Always returns a list of 5 entries (int or None). Non-list input
    collapses to all-None. Extra entries are truncated; shorter lists
    are padded with None.
    """
    out: list[int | None] = [None, None, None, None, None]
    if not isinstance(raw, list):
        return out
    for idx, entry in enumerate(raw[:5]):
        out[idx] = _coerce_int(entry)
    return out


class VaillantB503Coordinator:
    """Coordinator for B503 capability + error telemetry.

    Not a DataUpdateCoordinator subclass in the unit-test surface so we
    can drive it synchronously without HA's event loop scaffolding. The
    contract exposed to the sensor entity is:

    - :py:attr:`data` — the most recent normalized payload, or None.
    - :py:meth:`should_create_entity` — honors plan AD11 hysteresis.
    - :py:meth:`async_refresh_once` — fetches one poll and updates
      state. Production wiring can subclass or adapt this into a
      :class:`DataUpdateCoordinator`.
    """

    def __init__(self, hass: Any, client: Any, scan_interval: int) -> None:
        self.hass = hass
        self._client = client
        self.update_interval = timedelta(seconds=max(1, scan_interval))
        self.data: dict[str, Any] | None = None
        # Hysteresis state machine:
        # - _entity_ever_created: once we observe a non-NOT_SUPPORTED reason,
        #   the entity is created and stays until 3 consecutive NOT_SUPPORTED
        #   polls elapse.
        # - _not_supported_streak: count of consecutive NOT_SUPPORTED polls
        #   since the last non-NOT_SUPPORTED observation.
        # - _entity_destroyed: sticky flag set when the streak reaches
        #   NOT_SUPPORTED_HYSTERESIS_POLLS.
        self._entity_ever_created = False
        self._not_supported_streak = 0
        self._entity_destroyed = False

    # ------------------------------------------------------------------
    # Polling
    # ------------------------------------------------------------------

    async def async_refresh_once(self) -> None:
        """Execute one poll and update lifecycle state."""
        try:
            payload = await _read_b503_state(self._client)
        except Exception as exc:  # noqa: BLE001 — keep entity alive on transport errors
            _LOGGER.debug("B503 poll failed: %s", exc)
            # Treat transport failure as UNKNOWN — entity stays, state=unavailable.
            self._apply_reason("UNKNOWN")
            self.data = {"reason": "UNKNOWN", "first_active_error": None, "slots": [None] * 5}
            return

        reason = _extract_reason(payload)
        errors = payload.get("vaillant_errors") if isinstance(payload, dict) else None
        first_active: int | None = None
        slots: list[int | None] = [None, None, None, None, None]
        if isinstance(errors, dict):
            first_active = _coerce_int(errors.get("first_active_error"))
            slots = _normalize_slots(errors.get("slots"))

        self._apply_reason(reason)
        self.data = {
            "reason": reason,
            "first_active_error": first_active,
            "slots": slots,
        }

    def _apply_reason(self, reason: str) -> None:
        if reason == _NOT_SUPPORTED_REASON:
            if self._entity_ever_created and not self._entity_destroyed:
                self._not_supported_streak += 1
                if self._not_supported_streak >= NOT_SUPPORTED_HYSTERESIS_POLLS:
                    self._entity_destroyed = True
            # If the entity was never created (cold-start NOT_SUPPORTED),
            # leave all lifecycle flags untouched — no entity is born.
            return
        # Any non-NOT_SUPPORTED reason creates the entity (if not already)
        # and resets the hysteresis counter.
        self._entity_ever_created = True
        self._not_supported_streak = 0
        # NOTE: once destroyed, we do NOT resurrect the entity mid-runtime.
        # A fresh config-entry reload is required to re-probe capability.

    # ------------------------------------------------------------------
    # Lifecycle predicate
    # ------------------------------------------------------------------

    def should_create_entity(self) -> bool:
        """Return True iff the entity should exist in the registry."""
        if not self._entity_ever_created:
            return False
        if self._entity_destroyed:
            return False
        return True

    # ------------------------------------------------------------------
    # State views consumed by the sensor entity
    # ------------------------------------------------------------------

    def current_reason(self) -> str:
        if not isinstance(self.data, dict):
            return "UNKNOWN"
        reason = self.data.get("reason")
        return str(reason) if isinstance(reason, str) else "UNKNOWN"

    def current_first_active(self) -> int | None:
        if not isinstance(self.data, dict):
            return None
        return _coerce_int(self.data.get("first_active_error"))

    def current_slots(self) -> list[int | None]:
        if not isinstance(self.data, dict):
            return [None, None, None, None, None]
        slots = self.data.get("slots")
        if isinstance(slots, list):
            return list(slots)
        return [None, None, None, None, None]


async def async_setup_b503(
    hass: Any,
    entry: Any,
    async_add_entities: Any,
    client: Any,
    device_id: tuple,
    scan_interval: int = 30,
) -> None:
    """Production wiring for the B503 diagnostic sensor.

    Call from sensor.py async_setup_entry. Uses a DataUpdateCoordinator
    subclass that delegates to VaillantB503Coordinator.async_refresh_once.

    Honors plan AD11 hysteresis via should_create_entity() — if the cold-
    start poll returns NOT_SUPPORTED the entity is simply not added.
    """
    from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

    inner = VaillantB503Coordinator(hass, client, scan_interval=scan_interval)

    # The DUC delegates state-read methods to the inner coordinator so
    # BoilerActiveErrorSensor can call current_reason()/current_first_active()/
    # current_slots() on its coordinator (whether constructed with the DUC in
    # production or VaillantB503Coordinator directly in tests). Without
    # these delegations, HA raises AttributeError on the first state
    # evaluation because DataUpdateCoordinator has no such methods.
    class _B503DUC(DataUpdateCoordinator):
        def __init__(self) -> None:
            super().__init__(
                hass,
                _LOGGER,
                name="helianthus_vaillant_b503",
                update_interval=inner.update_interval,
            )
            self.b503_inner = inner
            # Production-teardown hook: set by async_setup_b503 after the
            # entity is added so runtime NOT_SUPPORTED hysteresis can
            # remove the entity.
            self._b503_entity = None  # type: Any

        async def _async_update_data(self) -> dict[str, Any] | None:
            await inner.async_refresh_once()
            # AD11 runtime teardown: if the hysteresis streak destroyed
            # the entity, fire an async removal. Initial-setup uses
            # should_create_entity() to skip add; this path handles the
            # runtime flip to NOT_SUPPORTED after the entity already
            # exists.
            if (
                inner._entity_destroyed  # noqa: SLF001
                and self._b503_entity is not None
            ):
                entity = self._b503_entity
                self._b503_entity = None
                try:
                    await entity.async_remove(force_remove=True)
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("B503 entity async_remove failed", exc_info=True)
            return inner.data

        # --- state-read delegations to inner coordinator (so a sensor
        #     constructed against this DUC can read VaillantB503Coordinator-
        #     shaped methods directly) ---
        def current_reason(self) -> str:
            return inner.current_reason()

        def current_first_active(self) -> int | None:
            return inner.current_first_active()

        def current_slots(self) -> list[int | None]:
            return inner.current_slots()

    duc = _B503DUC()

    await duc.async_config_entry_first_refresh()

    if not inner.should_create_entity():
        # Cold-start NOT_SUPPORTED → entity absent (plan AD11).
        return

    entity = BoilerActiveErrorSensor(duc, entry.entry_id, device_id)
    duc._b503_entity = entity  # noqa: SLF001 — teardown hook for AD11 runtime flip
    async_add_entities([entity])


async def _read_b503_state(client: Any) -> dict[str, Any]:
    """Call the two B503 reads of the driver; a failure of either fails the poll."""
    keys = await ebus_member_keys(client, "method")
    state: dict[str, Any] = {}
    for method in ("vaillant_capabilities", "vaillant_errors"):
        result = await call_ebus_member(client, CALL_B503_STATE, keys.get(method), {})
        if isinstance(result, dict) and result.get("error"):
            raise GraphQLResponseError([result["error"]])
        state[method] = result
    return state


def _extract_reason(payload: Any) -> str:
    if not isinstance(payload, dict):
        return "UNKNOWN"
    caps = payload.get("vaillant_capabilities")
    if not isinstance(caps, dict):
        return "UNKNOWN"
    b503 = caps.get("vaillant_b503")
    if not isinstance(b503, dict):
        return "UNKNOWN"
    reason = b503.get("reason")
    if isinstance(reason, str) and reason:
        return reason
    return "UNKNOWN"


class BoilerActiveErrorSensor(CoordinatorEntity, SensorEntity):
    """HA diagnostic sensor exposing the boiler's first active error.

    Plan §M4_HA: state = decimal int (or None when healthy); attribute
    ``error_history`` = 5-slot array; attribute ``capability_reason`` =
    current capability enum string.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:alert-circle-outline"
    _attr_has_entity_name = True
    _attr_name = "Boiler Active Error"

    def __init__(
        self,
        coordinator: VaillantB503Coordinator,
        entry_id: str,
        boiler_device_id: tuple[str, str] | None = None,
    ) -> None:
        CoordinatorEntity.__init__(self, coordinator)
        self._coordinator = coordinator
        self._entry_id = entry_id
        self._attr_unique_id = f"{entry_id}-boiler-active-error"
        if boiler_device_id is not None:
            self._attr_device_info = DeviceInfo(identifiers={boiler_device_id})

    # ------------------------------------------------------------------
    # HA entity surface
    # ------------------------------------------------------------------

    @property
    def available(self) -> bool:
        reason = self._coordinator.current_reason()
        if reason == _AVAILABLE_REASON:
            return True
        # NOT_SUPPORTED during hysteresis window, TRANSPORT_DOWN, UNKNOWN,
        # SESSION_BUSY all render state=unavailable per AD15.
        return False

    @property
    def native_value(self) -> int | None:
        if not self.available:
            return None
        return self._coordinator.current_first_active()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "error_history": self._coordinator.current_slots(),
            "capability_reason": self._coordinator.current_reason(),
        }


__all__ = [
    "BoilerActiveErrorSensor",
    "CALL_B503_STATE",
    "NOT_SUPPORTED_HYSTERESIS_POLLS",
    "VaillantB503Coordinator",
]


# Suppress unused-import warning for DOMAIN in static analysis; the const
# is re-exported for integration wiring downstream.
_ = DOMAIN
