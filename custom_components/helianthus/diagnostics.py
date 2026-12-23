"""Config-entry diagnostics download.

One on-demand read of the gateway's bus observability and runtime status,
together with each coordinator's last update state and the newest semantic cut
with the resource count of each served lens. The download polls nothing,
creates no entity and triggers no reload. Bus message items,
periodicity items and identification evidence are never requested.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import fields
from typing import TYPE_CHECKING, Any

from homeassistant.components.diagnostics import async_redact_data

from .const import (
    CONF_EVSE_M2M_ASSET_REF,
    CONF_EVSE_M2M_DESCRIPTORS,
    CONF_EVSE_M2M_CA_CERT_FILE,
    CONF_EVSE_M2M_CLIENT_CERT_FILE,
    CONF_EVSE_M2M_CLIENT_KEY_FILE,
    CONF_EVSE_M2M_ENDPOINT,
    CONF_HOST_ALIASES,
    CONF_INSTANCE_GUID,
    CONF_PV_M2M_ASSET_REF,
    CONF_PV_M2M_DESCRIPTORS,
    CONF_PV_M2M_CA_CERT_FILE,
    CONF_PV_M2M_CLIENT_CERT_FILE,
    CONF_PV_M2M_CLIENT_KEY_FILE,
    CONF_PV_M2M_ENDPOINT,
    CONF_STORAGE_M2M_ASSET_REF,
    CONF_STORAGE_M2M_DESCRIPTORS,
    CONF_STORAGE_M2M_CA_CERT_FILE,
    CONF_STORAGE_M2M_CLIENT_CERT_FILE,
    CONF_STORAGE_M2M_CLIENT_KEY_FILE,
    CONF_STORAGE_M2M_ENDPOINT,
)
from .coordinator_ebusreg import ebus_instance_absent, lift_ebus_view
from .coordinator_status import QUERY_STATUS_MINIMAL
from .equipment_diagnostics import relay_relations
from .graph_read import GraphReadError, fetch_rooted_lens
from .graph_read_services import refusal_code
from .graphql import GraphQLClientError, GraphQLResponseError

if TYPE_CHECKING:
    from .entry_runtime import HelianthusConfigEntry, HelianthusRuntime

TO_REDACT = frozenset({
    "host",
    CONF_HOST_ALIASES,
    CONF_INSTANCE_GUID,
    "serial_number",
    "mac_address",
    "asset_ref",
    CONF_PV_M2M_ENDPOINT,
    CONF_PV_M2M_ASSET_REF,
    CONF_PV_M2M_CA_CERT_FILE,
    CONF_PV_M2M_CLIENT_CERT_FILE,
    CONF_PV_M2M_CLIENT_KEY_FILE,
    CONF_STORAGE_M2M_ENDPOINT,
    CONF_STORAGE_M2M_ASSET_REF,
    CONF_STORAGE_M2M_CA_CERT_FILE,
    CONF_STORAGE_M2M_CLIENT_CERT_FILE,
    CONF_STORAGE_M2M_CLIENT_KEY_FILE,
    CONF_EVSE_M2M_ENDPOINT,
    CONF_EVSE_M2M_ASSET_REF,
    CONF_EVSE_M2M_CA_CERT_FILE,
    CONF_EVSE_M2M_CLIENT_CERT_FILE,
    CONF_EVSE_M2M_CLIENT_KEY_FILE,
    CONF_PV_M2M_DESCRIPTORS,
    CONF_STORAGE_M2M_DESCRIPTORS,
    CONF_EVSE_M2M_DESCRIPTORS,
})

DIAGNOSTICS_QUERY = """
query Diagnostics {
  ebusreg_view_ebusreg_query(instance: "primary") {
    bus_summary {
      status {
        capability {
          passive_supported
          passive_available
          passive_state
          passive_reason
          active_supported
          broadcast_supported
          endpoint_state
          tap_connected
        }
        warmup {
          state
          completed_transactions
          required_transactions
          completion_mode
          elapsed_seconds
          blocker
        }
        degraded {
          active
          reasons
        }
        timing_quality {
          passive
          busy
          active
          periodicity
        }
        feature_flags {
          observe_first_enabled
          passive_config_direct_apply
          passive_state_direct_apply
          external_write_policy
          normalizations
          last_updated_at
        }
        startup {
          phase
          reason
          cache_epoch
          live_epoch
          last_updated_at
        }
        bus_admission {
          source_selection {
            state
            mode
            outcome
            reason
            selected_source
            failed_source
            companion_target
            active_probe {
              target
              opcode
              status
            }
            retryable
            next_action
            last_successful_source
            automatic_retry_scheduled
            rejected_candidates {
              source
              reason
              occupancy_state
              evidence_provenance
            }
          }
        }
        transport_class
        publisher_cadence_sec
        publisher_cadence_source
        last_updated_at
      }
      counters {
        periodicity_budget_overflow_total
        series_budget_overflow_total
      }
      messages {
        count
        capacity
      }
      periodicity {
        count
        capacity
      }
      reconstructor_invalid_src_class_skipped_total
      reconstructor_prefix_resync_skipped_total
      last_updated_at
    }
    fm5_interpretation {
      mode
      degraded_reason
      evidence_revision
    }
    vaillant_regulator_capability
  }
  watch_summary {
    activation_counts {
      active_keys
      catalog_descriptors
      source_classes {
        class
        count
      }
    }
    freshness_classes {
      class
      count
    }
    direct_apply_eligibility_classes {
      class
      count
    }
    inventory {
      total_entries
      pinned_entries
      evictable_entries
      static_pinned_footprint
      write_confirm_pinned_active
      pin_classes {
        class
        count
      }
      state_classes {
        class
        count
      }
    }
    degraded {
      active
      reasons
      compactor_degraded
      pinned_budget_degraded
      shadowing_enabled
    }
    last_updated_at
  }
  daemon_status {
    status
    firmware_version
    updates_available
    initiator_address
  }
  adapter_status {
    status
    firmware_version
    updates_available
    initiator_address
  }
}
"""

_SERVICE_COORDINATORS = (
    "eebus_admin_coordinator",
    "pv_m2m_coordinator",
    "storage_m2m_coordinator",
    "evse_m2m_coordinator",
)


def _named_coordinators(runtime: HelianthusRuntime) -> Iterator[tuple[str, Any]]:
    """Yield every coordinator of the runtime with its field name, domain coordinators first."""
    for field in fields(runtime.coordinators):
        yield field.name, getattr(runtime.coordinators, field.name)
    for name in _SERVICE_COORDINATORS:
        yield name, getattr(runtime.services, name)
    yield "semantic_snapshot_coordinator", runtime.semantic_snapshot_coordinator


def _coordinator_states(runtime: HelianthusRuntime) -> dict[str, dict[str, Any]]:
    """Last update state per present coordinator; an error is named by its type only."""
    states: dict[str, dict[str, Any]] = {}
    for name, coordinator in _named_coordinators(runtime):
        if coordinator is None:
            continue
        exception = getattr(coordinator, "last_exception", None)
        states[name] = {
            "last_update_success": bool(getattr(coordinator, "last_update_success", False)),
            "last_exception": type(exception).__name__ if exception is not None else None,
        }
    return states


async def _diagnostics_reply(client: Any) -> Any:
    try:
        return await client.query(DIAGNOSTICS_QUERY)
    except GraphQLResponseError:
        if not await ebus_instance_absent(client):
            raise
    return await client.query(QUERY_STATUS_MINIMAL)


async def _gateway_read(runtime: HelianthusRuntime) -> dict[str, Any]:
    client = runtime.connection.client
    if client is None:
        return {"error": "no client"}
    try:
        data = lift_ebus_view(await _diagnostics_reply(client))
    except Exception as exc:  # noqa: BLE001 - a download reports, never raises
        return {"error": type(exc).__name__}
    if not isinstance(data, dict) or not data:
        return {"error": "no data"}
    return data


async def _lens_resource_count(client: Any, data: Any, lens: str) -> int | dict[str, str]:
    try:
        result = await fetch_rooted_lens(client, data.catalog, lens, data.listing.cut_id)
    except (GraphQLClientError, GraphReadError) as exc:
        return {"error": refusal_code(exc)}
    return len(result.resources)


async def _semantic_graph(runtime: HelianthusRuntime) -> dict[str, Any]:
    """The newest cut the entry read, and how many resources each served lens reaches in it."""
    data = getattr(runtime.semantic_snapshot_coordinator, "data", None)
    if data is None:
        return {"error": "no cut"}
    listing = data.listing
    relays = relay_relations(getattr(data, "lenses", {}))
    return {
        "cut_id": listing.cut_id,
        "completeness": listing.completeness,
        "not_included": [{"asset_id": asset_id, "reason": reason} for asset_id, reason in listing.not_included],
        "catalog": listing.catalog,
        "lens_resources": {
            lens: await _lens_resource_count(runtime.connection.client, data, lens)
            for lens in data.catalog.lens_depths
        },
        **({"relays": relays} if relays else {}),
    }


async def async_get_config_entry_diagnostics(
    hass: Any, entry: HelianthusConfigEntry
) -> dict[str, Any]:
    """Return the redacted diagnostics download of one config entry."""
    runtime = getattr(entry, "runtime_data", None)
    if runtime is None:
        coordinators: dict[str, dict[str, Any]] = {}
        gateway: dict[str, Any] = {"error": "entry not loaded"}
        semantic_graph: dict[str, Any] = {"error": "entry not loaded"}
    else:
        coordinators = _coordinator_states(runtime)
        gateway = await _gateway_read(runtime)
        semantic_graph = await _semantic_graph(runtime)
    return async_redact_data(
        {
            "entry": {"data": dict(entry.data), "options": dict(entry.options)},
            "coordinators": coordinators,
            "gateway": gateway,
            "semantic_graph": semantic_graph,
        },
        TO_REDACT,
    )
