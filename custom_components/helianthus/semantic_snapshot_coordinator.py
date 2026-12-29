"""One entry-owned polling lifecycle for the detached public SemReg read."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
import logging
from time import monotonic
from typing import Any

from .const import DEFAULT_SCAN_INTERVAL
from .coordinator_availability import recorded_paths_absent, recorded_query_offered
from .graph_read import (
    CatalogMetadata, FactIdentity, GraphEntry, GraphReadError, LensResult, ResourceEntry, ResourcePage,
    fetch_catalog, fetch_lens, fetch_resources, fetch_rooted_lens,
)
from .resource_identity import element_key
from .graphql import GraphQLClientError
from .semantic_snapshot import MAX_ASSET_IDS, fetch_semantic_snapshot
from .thermal_lens_entities import QUERY_NATIVE_RESOURCES, NativeRecord, lists_heating, read_native_resources

COMPOSITION_LENS = "lens.equipment_composition"
_ELECTRICAL_LENS = "lens.electrical"
_ROOTS = ("semantic_resources", "semantic_lens", "semantic_element_catalog", "semantic_snapshot")
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class SemanticRead:
    """One whole read: the newest cut, its catalog and the detail of the assets.

    An asset that published during the read has the detail and the lens facts
    of another cut than its siblings, but always both of the same cut.

    ``readable`` holds the observing asset and the element key of every fact
    that a lens of the cut carries fresh, available and without conflict.
    ``carried`` holds every fact that a lens of the cut carries, in any state.
    ``expected`` adds the facts of the last detail of an asset that has none now.
    """

    listing: ResourcePage
    composition: LensResult
    catalog: CatalogMetadata
    assets: tuple[Mapping[str, Any], ...]
    readable: frozenset[tuple[str, str]]
    carried: frozenset[tuple[str, str]]
    # Asset ID -> monotonic seconds at which the detail of its cut was requested.
    read_at: Mapping[str, float] = field(default_factory=dict)
    # The assets that did not settle and keep the cut of an earlier update.
    kept: frozenset[str] = frozenset()
    expected: frozenset[tuple[str, str]] = frozenset()
    # Every lens of the newest cut, by lens ID.
    lenses: Mapping[str, LensResult] = field(default_factory=dict)
    # Native heating record -> the resource ID it names; None while that is not known.
    native: Mapping[NativeRecord, str] | None = None

    def outlived(self, asset: Mapping[str, Any], candidate: Mapping[str, Any]) -> bool:
        """Return whether a reading of a kept cut is older than its own retention."""
        if asset["asset_id"] not in self.kept:
            return False
        received = candidate["times"]["receipt_monotonic"]
        evaluated = asset["evaluation"]["context"]["evaluate_monotonic"]
        age = (monotonic() - self.read_at[asset["asset_id"]]) * 1_000_000_000
        if received["clock_epoch_id"] == evaluated["clock_epoch_id"]:
            age += int(evaluated["nanoseconds"]) - int(received["nanoseconds"])
        return age > int(candidate["freshness_policy"]["retain_for_ns"])


@dataclass(frozen=True)
class _CutRead:
    """The documents of one cut, with the detail of the assets that are still at it."""

    listing: ResourcePage
    composition: LensResult
    catalog: CatalogMetadata
    facts: tuple[FactIdentity, ...]
    assets: Mapping[str, Mapping[str, Any]]
    advanced: tuple[str, ...]
    read_at: float
    lenses: Mapping[str, LensResult]

    def lens_facts(self) -> set[tuple[str, str, bool]]:
        """Return the lens facts of the assets whose detail has the same cut."""
        return {(fact.asset_id, element_key(fact.element_id, fact.dimensions), fact.readable)
                for fact in self.facts if fact.asset_id in self.assets}


class SemanticSnapshotCoordinator:
    """Retain immutable whole reads; transport health grants no entity admission."""

    def __init__(
        self,
        hass: object,
        client: object,
        scan_interval: int = DEFAULT_SCAN_INTERVAL,
        capabilities: object = None,
    ) -> None:
        self.hass = hass
        self.client = client
        self.update_interval = max(1, int(scan_interval))
        self._capabilities = capabilities
        self._absence_warned = False
        self.data: SemanticRead | None = None
        # The shared sensors that discovery created, by unique ID.
        self.sensors: Mapping[str, Any] = {}
        # The elements with a malformed reading in the last applied read.
        self._withheld: frozenset[str] = frozenset()
        self.last_update_success = False
        self.last_exception = None
        self.supported: bool | None = None
        self._reported_state = None
        self._listeners: list[Callable[[], None]] = []
        self._poll_task = None
        self._refresh_task = None
        self._closed = False
        self._lifecycle_lock = asyncio.Lock()

    def async_add_listener(self, listener: Callable[[], None], context=None):
        self._listeners.append(listener)

        def remove():
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    def _notify(self) -> None:
        for listener in tuple(self._listeners):
            try:
                listener()
            except Exception:
                _LOGGER.exception("Semantic snapshot consumer notification failed")

    async def _refresh(self) -> None:
        if self._closed:
            return
        if recorded_paths_absent(self, "semantic snapshot", _ROOTS):
            self.supported = False
            self.last_update_success = False
            self.last_exception = None
        elif not await self._read_snapshot():
            return
        self._report_refresh()
        self._notify()

    async def _read_snapshot(self) -> bool:
        """Apply one read. Return false when the consumer closed during the read."""
        try:
            value = await self._read_cut()
        except Exception as exc:
            if self._closed:
                return False
            self.last_update_success = False
            self.last_exception = exc
            return True
        if self._closed:
            return False
        if self.supported is None:
            self.supported = True
        self.data = value
        self.last_update_success = True
        self.last_exception = None
        return True

    async def _read_cut(self) -> SemanticRead:
        """Read one cut, and once more for the assets that published during the read."""
        withheld: dict[str, str] = {}
        first = newest = await self._read_documents(None if self.data is None else self.data.catalog, withheld)
        unsettled = first.advanced
        if unsettled:
            try:
                newest = await self._read_documents(first.catalog, withheld, unsettled)
                unsettled = newest.advanced
            except Exception as exc:
                # The settled assets stay admitted; the next poll reads the others again.
                _LOGGER.debug("Semantic read of the advanced assets failed (%s)", type(exc).__name__)
        self._report_withheld(withheld)
        return self._joined(first, newest, unsettled, await self._read_native(newest.listing))

    async def _read_native(self, listing: ResourcePage) -> Mapping[NativeRecord, str] | None:
        """Read which resources the native heating records name; a failed read keeps the last answer."""
        previous = None if self.data is None else self.data.native
        try:
            native = (await read_native_resources(self.client)
                      if lists_heating(listing) and recorded_query_offered(self._capabilities, QUERY_NATIVE_RESOURCES)
                      else {})
        except GraphQLClientError as exc:
            _LOGGER.debug("Read of the native heating resources failed (%s)", type(exc).__name__)
            return previous
        if listing.completeness != "complete" and previous:
            listed = {entry.resource_id for entry in listing.resources}
            # Omission from a partial cut does not withdraw a previously joined source.
            return {**{record: resource for record, resource in previous.items() if resource not in listed}, **native}
        return native

    async def _read_documents(
        self, catalog: CatalogMetadata | None, withheld: dict[str, str], wanted: Collection[str] | None = None,
    ) -> _CutRead:
        """Read the listing, then every other document for the wanted assets of its cut."""
        listing = await fetch_resources(self.client)
        if catalog is None or catalog.digest != listing.catalog:
            catalog = await fetch_catalog(self.client)
        # A lens carries only the facts of its own planes, so every declared lens is read.
        lenses = [await fetch_rooted_lens(self.client, catalog, lens, listing.cut_id, withheld)
                  for lens in dict.fromkeys((COMPOSITION_LENS, *catalog.lens_depths))]
        if (catalog.digest != listing.catalog
                or {(lens.catalog, lens.cut.cut_id) for lens in lenses} != {(listing.catalog, listing.cut_id)}):
            raise GraphReadError("semantic read: documents come from different cuts")
        listed = dict(listing.members)
        members = [asset_id for asset_id in listed if wanted is None or asset_id in wanted]
        rooted = {lens.lens: lens for lens in lenses}
        pack_facts = await self._read_pack_facts(listing, rooted, set(members), withheld)
        read_at = monotonic()
        assets: dict[str, Mapping[str, Any]] = {}
        for start in range(0, len(members), MAX_ASSET_IDS):
            view = await fetch_semantic_snapshot(self.client, members[start:start + MAX_ASSET_IDS], withheld)
            assets.update((asset["asset_id"], asset) for asset in view["assets"])
        advanced = tuple(asset_id for asset_id, asset in assets.items() if asset["snapshot"] is not None
                         and asset["snapshot"]["snapshot_id"] != listed[asset_id])
        for asset_id in advanced:
            del assets[asset_id]
        facts = tuple(fact for lens in lenses for fact in lens.facts) + pack_facts
        return _CutRead(listing, lenses[0], catalog, facts, assets, advanced, read_at, rooted)

    async def _read_pack_facts(
        self, listing: ResourcePage, rooted: Mapping[str, LensResult], members: set[str], withheld: dict[str, str],
    ) -> tuple[FactIdentity, ...]:
        """Read the electrical facts of listed packs the rooted energy reads missed."""
        if _ELECTRICAL_LENS not in rooted:
            return ()
        reached = {item.resource.resource_id for lens in rooted.values() for item in lens.resources
                   if lens.lens == _ELECTRICAL_LENS or "energy" in item.planes}
        facts = []
        for pack in listing.resources:
            if (pack.kind != "resource.battery_pack" or "energy" not in pack.planes
                    or pack.resource_id in reached or pack.asset_id not in members):
                continue
            try:
                facts.extend(await self._read_pack(listing, pack, withheld))
            except (GraphReadError, GraphQLClientError) as exc:
                _LOGGER.debug("Standalone pack electrical read failed (%s)", type(exc).__name__)
        return tuple(facts)

    async def _read_pack(
        self, listing: ResourcePage, pack: ResourceEntry, withheld: dict[str, str],
    ) -> tuple[FactIdentity, ...]:
        """Take only the current addressed resource's facts from the listed cut."""
        entry = GraphEntry("resource", pack.resource_id)
        lens = await fetch_lens(self.client, _ELECTRICAL_LENS, {"kind": entry.kind, "resource": pack.resource_id},
                                "both", 0, withheld, cut_id=listing.cut_id)
        if (lens.lens, lens.entry, lens.cut.cut_id, lens.catalog) != (
            _ELECTRICAL_LENS, entry, listing.cut_id, listing.catalog,
        ):
            raise GraphReadError("standalone pack: lens, entry, cut or catalog changed")
        addressed = [(item.resource.resource_id, item.resource.kind, item.asset_id, item.resource.state, item.depth)
                     for item in lens.resources]
        if addressed and addressed != [(pack.resource_id, pack.kind, pack.asset_id, "current", 0)]:
            raise GraphReadError("standalone pack: unexpected resource")
        return lens.facts

    def _joined(
        self, first: _CutRead, newest: _CutRead, unsettled: tuple[str, ...],
        native: Mapping[NativeRecord, str] | None,
    ) -> SemanticRead:
        """Join the settled assets with the last admitted cut of each unsettled one."""
        assets = {**first.assets, **newest.assets}
        read_at = {**dict.fromkeys(first.assets, first.read_at), **dict.fromkeys(newest.assets, newest.read_at)}
        facts = first.lens_facts() | newest.lens_facts()
        readable = {(asset_id, element) for asset_id, element, admitted in facts if admitted}
        carried = {(asset_id, element) for asset_id, element, _ in facts}
        kept: frozenset[str] = frozenset()
        previous = self.data
        if previous is not None and unsettled:
            last = {asset["asset_id"]: asset for asset in previous.assets if asset["asset_id"] in unsettled}
            kept = frozenset(last)
            assets.update(last)
            read_at.update((asset_id, previous.read_at[asset_id]) for asset_id in last)
            readable |= {fact for fact in previous.readable if fact[0] in kept}
            carried |= {fact for fact in previous.carried if fact[0] in kept}
        detailed = {asset_id for asset_id, asset in assets.items() if asset["snapshot"] is not None}
        missing = set() if previous is None else {fact for fact in previous.expected if fact[0] not in detailed}
        return SemanticRead(newest.listing, newest.composition, newest.catalog, tuple(assets.values()),
                            readable=frozenset(readable), carried=frozenset(carried), read_at=read_at, kept=kept,
                            expected=frozenset(carried | missing), lenses=newest.lenses, native=native)

    def _report_withheld(self, withheld: Mapping[str, str]) -> None:
        """Log each element once, when its reading becomes malformed."""
        for element_id in withheld.keys() - self._withheld:
            _LOGGER.warning("Semantic reading unavailable for %s: %s", element_id, withheld[element_id])
        self._withheld = frozenset(withheld)

    def _report_refresh(self) -> None:
        state = (self.supported, self.last_update_success)
        if state == self._reported_state:
            return
        self._reported_state = state
        if self.supported is not False and not self.last_update_success:
            _LOGGER.warning(
                "Semantic snapshot refresh failed (%s)",
                type(self.last_exception).__name__,
            )
        elif self.last_update_success:
            _LOGGER.info("Semantic snapshot refresh available")

    async def async_request_refresh(self) -> None:
        """Coalesce overlapping requests into one read and one notification."""
        if self._closed or self.supported is False:
            return
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = self.hass.async_create_task(self._refresh())
        await asyncio.shield(self._refresh_task)

    async def _poll(self) -> None:
        while not self._closed and self.supported is not False:
            await asyncio.sleep(self.update_interval)
            await self.async_request_refresh()

    async def async_start(self) -> None:
        """Refresh once then start exactly one timer; repeated starts are inert."""
        async with self._lifecycle_lock:
            if self._poll_task is not None and not self._poll_task.done():
                return
            self._closed = False
            try:
                await self.async_request_refresh()
                if self.supported is not False:
                    self._poll_task = self.hass.async_create_background_task(
                        self._poll(), "helianthus semantic snapshot polling"
                    )
            except BaseException:
                await self._close()
                raise

    async def _close(self) -> None:
        self._closed = True
        tasks = [task for task in (self._poll_task, self._refresh_task)
                 if task is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._poll_task = self._refresh_task = None
        self.last_update_success = False
        self._notify()

    async def async_close(self) -> None:
        """Cancel and join timer and in-flight read before releasing the entry."""
        async with self._lifecycle_lock:
            await self._close()


async def async_setup_semantic_snapshot(
    hass: object,
    client: object,
    scan_interval: int = DEFAULT_SCAN_INTERVAL,
    capabilities: object = None,
):
    """Start the entry's one discovery consumer."""
    coordinator = SemanticSnapshotCoordinator(hass, client, scan_interval, capabilities)
    await coordinator.async_start()
    return coordinator
