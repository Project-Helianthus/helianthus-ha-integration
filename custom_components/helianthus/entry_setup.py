"""Config-entry setup orchestration for the Helianthus integration.

``async_setup_entry`` runs the setup phases in order: prepare, connect,
discover capabilities, register the gateway devices, create the coordinators,
set up the optional admin boundary, register the inventory devices, reconcile
entities, start listeners and subscriptions, set up the consumer boundaries,
publish the entry's runtime to ``entry.runtime_data``, add the option-change
listener, register the platforms with the post-platform clean-up, then attach
the semantic snapshot.

Every phase that acquires a resource registers its release with the entry's
one ``EntryResources``. A setup that fails or is cancelled releases everything
registered so far, newest first, and withdraws the runtime it published. A
gateway connection failure whose releases succeeded, and a connection failure
whose platforms stayed loaded, are raised as ``ConfigEntryNotReady``. A
connection failure whose release failed, with the platforms confirmed
unloaded, raises that release failure.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast
from urllib.parse import quote, urlsplit

from .admission import update_effective_admission
from .const import (
    CONF_USE_SUBSCRIPTIONS,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_USE_SUBSCRIPTIONS,
    DOMAIN,
    PLATFORMS,
)
from .device_ids import (
    boiler_burner_identifier,
    boiler_hydraulics_identifier,
    resolve_boiler_physical_device_id,
    resolve_boiler_via_device_id,
)
from .entry_connection import ConnectionSkipped, GatewayConnection, async_connect_gateway
from .entry_cleanup import EntryResources
from .entry_coordinators import DomainCoordinators, async_create_domain_coordinators
from .entry_devices import (
    DeviceIdentities,
    GatewayDevices,
    register_gateway_devices,
    register_inventory_devices,
)
from .entry_entity_cleanup import EntryEntityReconciler, claim_sparse_reloads
from .entry_listeners import EntryCoordinatorListeners, entry_reload_scheduler
from .entry_ownership import (
    DuplicateOwnerRefusal,
    PreparedEntry,
    async_prepare_entry,
    refuse_duplicate_setup,
)
from .entry_runtime import HelianthusRuntime, ServiceBoundaries, StartedListeners
from .entry_schedule_helpers import register_schedule_helper_listeners
from .entry_services import (
    async_setup_m2m_boundaries,
    register_option_reload_listener,
    service_boundaries,
)
from .gateway_capabilities import async_discover_gateway_capabilities
from .graphql import GraphQLRequestError, GraphQLTimeoutError
from .semantic_snapshot_coordinator import async_setup_semantic_snapshot
from .zone_parent import ZoneParentBindings, normalize_zone_id, registered_graph_zone_devices

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .entry_runtime import HelianthusConfigEntry

_LOGGER = logging.getLogger(__package__)

# Failures to reach the gateway; setup raises them as ``ConfigEntryNotReady``.
_CONNECTION_FAILURES = (GraphQLRequestError, GraphQLTimeoutError, OSError)


def _parse_identifier_index(token: str, prefix: str) -> int | None:
    if not token.startswith(prefix):
        return None
    suffix = token[len(prefix) :]
    if not suffix.isdigit():
        return None
    value = int(suffix)
    if value < 0:
        return None
    return value


async def _async_forward_platforms_and_finalize(
    hass: object,
    entry: object,
    platforms: list[str],
    *,
    reconciler: EntryEntityReconciler,
    nonexportable_radio_keys: set[str],
    resources: EntryResources,
) -> None:
    """Own the platform unload, forward the platforms, then run the two post-setup cleanup passes.

    The unload is registered before forwarding starts, so a failure or a
    cancellation that arrives after some platforms were set up unloads them.
    """
    resources.own_platforms(hass, entry, platforms)
    await hass.config_entries.async_forward_entry_setups(entry, platforms)
    reconciler.cleanup_nonexportable_radio_registry_entries(
        nonexportable_radio_keys,
        "post-platform setup",
    )
    reconciler.run_trusted_cleanup("post-platform setup")


_SPARSE_RELOAD_KEY = "_sparse_reload_unique_ids"
_SPARSE_SEEN_DISABLED_KEY = "_sparse_seen_disabled_unique_ids"
_TRIGGER_RELOAD_KEY = "_trigger_reload_times"


def _entry_record(
    hass: object, entry_id: str, active_entry_ids: set[str], key: str, factory: type
) -> object:
    """Return one entry's record under ``key``; drop the records of removed entries."""
    store = hass.data.setdefault(DOMAIN, {}).setdefault(key, {})
    for removed_entry_id in set(store) - set(active_entry_ids) - {entry_id}:
        del store[removed_entry_id]
    return store.setdefault(entry_id, factory())


def _sparse_reload_unique_ids(
    hass: object,
    entry_id: str,
    active_entry_ids: set[str],
    key: str = _SPARSE_RELOAD_KEY,
) -> set[str]:
    """Return the sparse unique IDs of one entry that have caused a reload.

    The set lives in the domain data next to the admission clean-up counts.
    Unloading the entry does not remove it, so it holds across reloads and
    ends with the Home Assistant run. The sets of entries that are no longer
    configured are dropped here.
    """
    return cast(set, _entry_record(hass, entry_id, active_entry_ids, key, set))


def _entry_run_records(
    hass: object,
    entry_id: str,
    active_entry_ids: set[str],
    entity_entries: object,
) -> tuple[set[str], dict[str, float]]:
    """Record sparse enable observations and return the cleanup and trigger records.

    This updates the sparse reload record and returns the disabled IDs and
    trigger times. The three records live through entry reloads and are
    dropped when the entry is no longer configured or Home Assistant stops.
    """
    entity_entries = tuple(entity_entries)
    seen_disabled = _sparse_reload_unique_ids(
        hass, entry_id, active_entry_ids, _SPARSE_SEEN_DISABLED_KEY
    )
    reloaded = _sparse_reload_unique_ids(hass, entry_id, active_entry_ids)
    # Home Assistant already reloads a registry enable. Claim it before the
    # platforms build optional null sensors, which consult this run record.
    claim_sparse_reloads(reloaded, [
        str(entity_entry.unique_id or "")
        for entity_entry in entity_entries
        if entity_entry.platform == DOMAIN
        and entity_entry.disabled_by is None
        and str(entity_entry.unique_id or "") in seen_disabled
    ])
    seen_disabled.update(
        str(entity_entry.unique_id or "")
        for entity_entry in entity_entries
        if entity_entry.platform == DOMAIN and entity_entry.disabled_by is not None
    )
    return (
        seen_disabled,
        cast(dict, _entry_record(hass, entry_id, active_entry_ids, _TRIGGER_RELOAD_KEY, dict)),
    )


def sparse_entity_has_reloaded(hass: object, entry_id: str, unique_id: str) -> bool:
    """Return whether a sparse entity of one entry has had its one reload in this run.

    Entry setup records a sparse entity (by entry and unique ID) when it
    schedules the one reload that the entity is allowed per Home Assistant
    run. The sensor platform reads the record through this function: a
    recorded entity is created whether or not its value is null, so a null
    value at that reload cannot leave it absent for the rest of the run. This
    function only reads; it never creates or changes the record.
    """
    store = getattr(hass, "data", {}).get(DOMAIN, {}).get(_SPARSE_RELOAD_KEY, {})
    return unique_id in store.get(entry_id, ())


@dataclass(frozen=True)
class EntityReconciliation:
    """The reconcile-entities phase: admission, the one reconciler and the trigger record."""

    admission: dict
    reconciler: EntryEntityReconciler
    trigger_reload_times: dict[str, float]


def reconcile_entities(
    hass: object,
    entry: object,
    prepared: PreparedEntry,
    coordinators: DomainCoordinators,
    identities: DeviceIdentities,
) -> EntityReconciliation:
    """Create the entry's reconciler on its run records and record the first admission."""
    from homeassistant.helpers import entity_registry as er

    devices = coordinators.device_coordinator.data or []
    admission = update_effective_admission(coordinators.status_coordinator, devices)
    sparse_seen_disabled_ids, trigger_reload_times = _entry_run_records(
        hass,
        entry.entry_id,
        prepared.active_entry_ids,
        er.async_entries_for_config_entry(prepared.entity_registry, entry.entry_id),
    )
    reconciler = EntryEntityReconciler(
        hass,
        entry,
        device_registry=prepared.device_registry,
        entity_registry=prepared.entity_registry,
        coordinators=coordinators,
        identities=identities,
        admission=admission,
        sparse_seen_disabled_ids=sparse_seen_disabled_ids,
        parse_identifier_index=_parse_identifier_index,
    )
    reconciler.record_cleanup_evidence(devices)
    _keep_setting_switches(reconciler, entry.entry_id)
    return EntityReconciliation(admission, reconciler, trigger_reload_times)


def _keep_setting_switches(reconciler: object, entry_id: str) -> None:
    """Keep the rows of the setting switches through the removal of retired switch rows.

    A setting switch has the ID of a semantic resource, which no retired switch had.
    """
    rows = getattr(reconciler, "_entry_entities", None)
    if rows is None:
        return
    prefix = quote(entry_id, safe="") + "|"
    reconciler._entry_entities = lambda: tuple(
        row for row in rows()
        if not (getattr(row, "domain", None) == "switch" and str(row.unique_id or "").startswith(prefix)))


def radio_device_zone_names(
    semantic_data: object,
    zone_parent_device_ids: dict[str, tuple[str, str]],
    regulator_device_id: tuple[str, str] | None,
) -> dict[tuple[str, str], str]:
    """Map each radio parent device of a named zone to that zone's name."""
    names: dict[tuple[str, str], str] = {}
    if not isinstance(semantic_data, dict):
        return names
    for zone in semantic_data.get("zones", []) or []:
        if not isinstance(zone, dict):
            continue
        zone_name = zone.get("name")
        normalized = normalize_zone_id(zone.get("id"))
        if normalized is None or not zone_name:
            continue
        device_id = zone_parent_device_ids.get(normalized)
        if device_id is not None and device_id != regulator_device_id:
            names[device_id] = str(zone_name).strip()
    return names


def _bind_zone_parents(
    hass: object,
    entry: object,
    prepared: PreparedEntry,
    coordinators: DomainCoordinators,
    identities: DeviceIdentities,
) -> tuple[ZoneParentBindings, dict[str, tuple[str, str]], tuple[str, ...]]:
    """Bind, store and resolve the zone parents; log the zones left unresolved."""
    from homeassistant.helpers import entity_registry as er

    zone_parents = ZoneParentBindings(
        hass,
        entry,
        semantic_coordinator=coordinators.semantic_coordinator,
        radio_coordinator=coordinators.radio_coordinator,
        regulator_device_id=identities.regulator_device_id,
        entity_entries=er.async_entries_for_config_entry(prepared.entity_registry, entry.entry_id),
        device_registry=prepared.device_registry,
    )
    zone_parents.persist()
    zone_parent_device_ids, unresolved_zone_ids = zone_parents.current_parent_device_ids()
    if unresolved_zone_ids:
        _LOGGER.warning(
            "Helianthus zone parent resolution incomplete for entry %s; skipping unresolved zones until reload: %s",
            entry.entry_id,
            ", ".join(unresolved_zone_ids),
        )
    return zone_parents, zone_parent_device_ids, unresolved_zone_ids


async def _async_start_subscriptions(
    entry: object, connection: GatewayConnection, coordinators: DomainCoordinators
) -> object | None:
    """Start the GraphQL subscriptions when the entry's option enables them."""
    from .subscriptions import start_subscriptions

    if not entry.options.get(CONF_USE_SUBSCRIPTIONS, DEFAULT_USE_SUBSCRIPTIONS):
        return None
    boiler_coordinator = coordinators.boiler_coordinator
    return await start_subscriptions(
        connection.session,
        connection.graphql_url,
        coordinators.semantic_coordinator,
        coordinators.energy_coordinator,
        boiler_coordinator if getattr(boiler_coordinator, "boiler_supported", False) else None,
        coordinators.radio_coordinator,
    )


async def async_start_listeners(
    hass: object,
    entry: object,
    *,
    prepared: PreparedEntry,
    connection: GatewayConnection,
    coordinators: DomainCoordinators,
    identities: DeviceIdentities,
    reconciliation: EntityReconciliation,
    schedule_reload: Callable[[str], None],
    resources: EntryResources,
) -> StartedListeners:
    """Bind the zone parents, add the listeners and helpers, then start subscriptions.

    The callback list is owned by ``resources`` before the first listener is
    added and the subscription task as soon as it exists; the list is read
    when it is released, so the callbacks the platforms add later are
    released with it.
    """
    zone_parents, zone_parent_device_ids, unresolved_zone_ids = _bind_zone_parents(
        hass, entry, prepared, coordinators, identities
    )
    zone_names = radio_device_zone_names(
        coordinators.semantic_coordinator.data,
        zone_parent_device_ids,
        identities.regulator_device_id,
    )
    listeners = EntryCoordinatorListeners(
        coordinators,
        identities,
        reconciliation.reconciler,
        zone_parents,
        zone_parent_device_ids=zone_parent_device_ids,
        unresolved_zone_ids=unresolved_zone_ids,
        trigger_reload_times=reconciliation.trigger_reload_times,
        schedule_reload=schedule_reload,
    )
    # The list is owned before the first listener is added; each registration
    # appends its unsubscribe callback as soon as it has it.
    unsub_listeners: list[Callable[[], None]] = []
    resources.own_unsubscribes("listener callbacks", unsub_listeners)
    listeners.register(unsub_listeners)
    register_schedule_helper_listeners(
        hass,
        entry,
        client=connection.client,
        semantic_coordinator=coordinators.semantic_coordinator,
        status_coordinator=coordinators.status_coordinator,
        regulator_bus_address=identities.regulator_bus_address,
        unsubscribes=unsub_listeners,
    )
    subscription_task = await _async_start_subscriptions(entry, connection, coordinators)
    if subscription_task is not None:
        resources.own("subscription task", subscription_task.cancel)
    return StartedListeners(
        listeners=listeners,
        unsub_listeners=unsub_listeners,
        subscription_task=subscription_task,
        zone_parent_device_ids=zone_parent_device_ids,
        unresolved_zone_ids=unresolved_zone_ids,
        radio_device_zone_names=zone_names,
        graph_zone_devices=registered_graph_zone_devices(
            coordinators.semantic_coordinator, entry.entry_id, prepared.device_registry),
    )


def publish_entry_runtime(
    entry: object,
    *,
    connection: GatewayConnection,
    coordinators: DomainCoordinators,
    gateway_devices: GatewayDevices,
    identities: DeviceIdentities,
    reconciliation: EntityReconciliation,
    listeners: StartedListeners,
    services: ServiceBoundaries,
    resources: EntryResources,
) -> None:
    """Publish the entry's complete runtime to ``entry.runtime_data`` in one assignment."""
    boiler_device = identities.boiler_device_id
    regulator_device = identities.regulator_device_id
    admission = reconciliation.admission
    entry.runtime_data = HelianthusRuntime(
        connection=connection,
        coordinators=coordinators,
        identities=identities,
        services=services,
        listeners=listeners,
        resources=resources,
        admission_repair_code=admission.get("repair_code"),
        source_selection=admission.get("source_selection"),
        boiler_physical_device_id=resolve_boiler_physical_device_id(boiler_device, regulator_device),
        boiler_via_device_id=resolve_boiler_via_device_id(
            boiler_device, regulator_device, gateway_devices.adapter_device_id
        ),
        # HA-1 reduced profile: boiler Burner/Hydraulics sub-devices are not registered yet.
        boiler_burner_device_id=boiler_burner_identifier(entry.entry_id),
        boiler_hydraulics_device_id=boiler_hydraulics_identifier(entry.entry_id),
    )


async def async_attach_semantic_snapshot(
    hass: object,
    entry: object,
    client: object,
    scan_interval: object,
    *,
    resources: EntryResources,
    capabilities: object = None,
) -> None:
    """Attach the semantic snapshot coordinator and own its close, then run the deferred sensor setup."""
    runtime: HelianthusRuntime = entry.runtime_data
    coordinator = await async_setup_semantic_snapshot(
        hass, client, scan_interval, capabilities
    )
    if coordinator is not None:
        resources.own("semantic snapshot coordinator", coordinator.async_close)
    runtime.semantic_snapshot_coordinator = coordinator
    runtime.semantic_snapshot_attached = True
    setup_snapshot_sensors = runtime.semantic_snapshot_sensors_setup
    runtime.semantic_snapshot_sensors_setup = None
    if setup_snapshot_sensors is not None:
        setup_snapshot_sensors()


def _admin_origin(graphql_url: str) -> str:
    parsed = urlsplit(graphql_url)
    return f"{parsed.scheme}://{parsed.netloc}"


async def async_setup_entry(hass: HomeAssistant, entry: HelianthusConfigEntry) -> bool:
    """Set up Helianthus from a config entry; a failed setup releases what it acquired.

    A failure or a cancellation releases every resource the phases registered,
    newest first, and withdraws the runtime this setup published. A gateway
    connection failure whose releases succeeded, and a connection failure whose
    platforms stayed loaded, are raised as ``ConfigEntryNotReady``. A
    connection failure whose release failed, with the platforms confirmed
    unloaded, raises that release failure. When the rollback cannot confirm
    the forwarded platforms unloaded, the platforms, the older resources and
    the published runtime are kept; the next setup releases them first, raises
    ``ConfigEntryNotReady`` while they stay loaded and raises the first release
    failure instead of setting up again.
    """
    await _async_release_retained_setup(entry)
    resources = EntryResources(entry.entry_id)
    try:
        return await _async_run_setup_phases(hass, entry, resources)
    except BaseException as err:
        release_error = await _async_roll_back(entry, resources)
        if isinstance(err, _CONNECTION_FAILURES):
            _raise_rolled_back_connection_failure(err, resources, release_error)
        raise


def _raise_rolled_back_connection_failure(
    err: BaseException, resources: EntryResources, release_error: Exception | None
) -> None:
    """Raise a connection failure after its rollback.

    A release that failed while the platforms were confirmed unloaded
    propagates, so a later setup does not run beside a resource that may still
    be open. A connection failure whose releases succeeded, and one whose
    platforms stayed loaded, is ``ConfigEntryNotReady``.
    """
    from homeassistant.exceptions import ConfigEntryNotReady

    if release_error is not None and not resources.platforms_retained:
        raise release_error
    raise ConfigEntryNotReady(f"Helianthus gateway connection failed: {err}") from err


async def _async_release_retained_setup(entry: object) -> None:
    """Release what an earlier failed setup kept because its platforms stayed loaded."""
    resources = getattr(getattr(entry, "runtime_data", None), "resources", None)
    if resources is None or not resources.platforms_retained:
        return
    error = await _async_roll_back(entry, resources)
    if resources.platforms_retained:
        from homeassistant.exceptions import ConfigEntryNotReady

        raise ConfigEntryNotReady(
            "Helianthus platforms of an earlier failed setup are still loaded"
        )
    if error is not None:
        # A kept resource whose release failed may still be open: acquiring a
        # replacement now could duplicate it.
        raise error


async def _async_roll_back(entry: object, resources: EntryResources) -> Exception | None:
    """Release what a failed setup acquired, then withdraw the runtime it published.

    Return the first release failure. A platform unload that is not confirmed
    keeps the runtime published, with the platforms and the resources they
    use, for the next setup to release.
    """
    try:
        return await resources.async_release()
    finally:
        if resources.platforms_retained:
            _LOGGER.warning(
                "Helianthus entry %s keeps the platforms of its failed setup loaded",
                entry.entry_id,
            )
        elif getattr(getattr(entry, "runtime_data", None), "resources", None) is resources:
            object.__delattr__(entry, "runtime_data")


def _bind_device_schema_drift(
    coordinators: object, capabilities: object, request_reload: object
) -> None:
    """Give the device inventory the paths discovery offered and one reload."""
    coordinator = getattr(coordinators, "device_coordinator", None)
    bind = getattr(coordinator, "bind_schema_drift", None)
    if bind is None:
        return
    bind(capabilities, request_reload)


async def _async_run_setup_phases(
    hass: HomeAssistant, entry: HelianthusConfigEntry, resources: EntryResources
) -> bool:
    """Run the ordered setup phases; each acquiring phase registers with ``resources``."""
    from homeassistant.const import CONF_SCAN_INTERVAL
    from homeassistant.helpers import device_registry as dr

    from .entry_services import async_setup_optional_eebus_admin_service

    prepared = await async_prepare_entry(hass, entry)
    connection = await async_connect_gateway(hass, entry)
    if isinstance(connection, ConnectionSkipped):
        return True
    if isinstance(connection, DuplicateOwnerRefusal):
        return refuse_duplicate_setup(hass, entry, prepared, connection)

    capabilities = await async_discover_gateway_capabilities(connection.client)

    device_registry = prepared.device_registry
    existing_entry_devices = tuple(dr.async_entries_for_config_entry(device_registry, entry.entry_id))
    gateway_devices = register_gateway_devices(device_registry, entry.entry_id, existing_entry_devices)
    scan_interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    coordinators = await async_create_domain_coordinators(hass, connection.client, scan_interval)

    # AdminV1 is optional and isolated from the GraphQL session. Its failure
    # must leave the primary integration available with diagnostics only.
    admin = await async_setup_optional_eebus_admin_service(
        hass,
        entry_id=entry.entry_id,
        origin=_admin_origin(connection.graphql_url),
        graphql_url=connection.graphql_url,
        instance_guid=connection.instance_guid or entry.entry_id,
        scan_interval=scan_interval,
        resources=resources,
    )
    identities = register_inventory_devices(device_registry, entry.entry_id, gateway_devices, coordinators)

    schedule_reload = entry_reload_scheduler(hass, entry.entry_id)
    _bind_device_schema_drift(coordinators, capabilities, schedule_reload)
    reconciliation = reconcile_entities(hass, entry, prepared, coordinators, identities)
    listeners = await async_start_listeners(
        hass, entry, prepared=prepared, connection=connection, coordinators=coordinators,
        identities=identities, reconciliation=reconciliation, schedule_reload=schedule_reload,
        resources=resources,
    )

    boundaries = await async_setup_m2m_boundaries(hass, entry, scan_interval, resources=resources)
    publish_entry_runtime(
        entry,
        connection=connection,
        coordinators=coordinators,
        gateway_devices=gateway_devices,
        identities=identities,
        reconciliation=reconciliation,
        listeners=listeners,
        services=service_boundaries(entry, admin, boundaries),
        resources=resources,
    )
    register_option_reload_listener(entry, resources=resources)

    # Run stale cleanup again after platform setup so registry-backed entities
    # created by prior installs are removed from the fully materialized registry.
    await _async_forward_platforms_and_finalize(
        hass,
        entry,
        PLATFORMS,
        reconciler=reconciliation.reconciler,
        nonexportable_radio_keys=listeners.listeners.nonexportable_radio_keys,
        resources=resources,
    )
    await async_attach_semantic_snapshot(
        hass,
        entry,
        connection.client,
        scan_interval,
        resources=resources,
        capabilities=capabilities,
    )
    return True
