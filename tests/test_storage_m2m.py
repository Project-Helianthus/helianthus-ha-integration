"""Adoption tests for the fixed Gateway SemanticStorageCurrent contract."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from decimal import Decimal, localcontext
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest

homeassistant = sys.modules.setdefault("homeassistant", ModuleType("homeassistant"))
helpers = sys.modules.setdefault("homeassistant.helpers", ModuleType("homeassistant.helpers"))
homeassistant.helpers = helpers
coordinator = sys.modules.setdefault(
    "homeassistant.helpers.update_coordinator", ModuleType("homeassistant.helpers.update_coordinator")
)
helpers.update_coordinator = coordinator
if not hasattr(coordinator, "DataUpdateCoordinator"):
    class DataUpdateCoordinator:
        def __class_getitem__(cls, _item):
            return cls

        def __init__(self, *_args, **_kwargs):
            self.data = None

        def async_set_updated_data(self, value):
            self.data = value

    coordinator.DataUpdateCoordinator = DataUpdateCoordinator

from custom_components.helianthus import storage_m2m


ASSET = "asset:growatt-bms-a"
PACK = "resource:storage-pack"
DIGEST = "sha256:" + "a" * 64
REVISIONS = {"semantic": "1", "identity": "1", "facts": "1", "services": "1", "capabilities": "1"}
FACTS = (
    ("storage.state.soc", "quantity", "unit.ratio", "75", "%", "exact", None),
    ("storage.pack.voltage", "quantity", "unit.volt", "520", "V", "exact", None),
    ("storage.pack.current", "quantity", "unit.ampere", "-10", "A", "transformed", "provenance"),
    ("storage.temperature.pack", "quantity", "unit.kelvin", "29715", "Cel", "exact", None),
    ("storage.capacity.charge", "quantity", "unit.ampere_hour", "1234", "Ah", "transformed", "policy"),
    ("storage.capacity.discharge", "quantity", "unit.ampere_hour", "567", "Ah", "transformed", "policy"),
    ("storage.status.operating", "symbol", "", "active", "1", "transformed", "symbol"),
)
NATIVE = {
    "storage.pack.current": "native.growatt.bms.rs485.v202.pack_current_amps",
    "storage.capacity.charge": "native.growatt.bms.rs485.v202.cumulative_charge_amp_hours",
    "storage.capacity.discharge": "native.growatt.bms.rs485.v202.cumulative_discharge_amp_hours",
    "storage.status.operating": "native.growatt.bms.rs485.v202.operating_state",
}
CAN_NATIVE = {
    "storage.pack.current": "native.example.canbus.storage.pack_current",
    "storage.capacity.charge": "native.example.canbus.storage.charge_ah",
    "storage.capacity.discharge": "native.example.canbus.storage.discharge_ah",
    "storage.status.operating": "native.example.canbus.storage.operating_state",
}


def _key(fact_id: str, *, pack: str = PACK) -> dict:
    return {"pack_id": "helianthus.pack.storage", "pack_version": "1.1.0", "fact_id": fact_id, "dimensions": [{"id": "storage.dimension.pack", "value": {"kind": "text", "text": pack}}]}


def _fact(index: int, definition: tuple[str, str, str, str, str, str, str | None], *, asset_ref: str = ASSET, pack: str = PACK) -> dict:
    fact_id, kind, unit, coefficient, _ha_unit, _outcome, _loss = definition
    key = _key(fact_id, pack=pack)
    exponent = {"storage.state.soc": -3, "storage.temperature.pack": -2}.get(fact_id, -1)
    if kind == "symbol":
        value = {"kind": "symbol", "symbol": {"namespace": fact_id, "token": coefficient, "known": True}}
    else:
        value = {"kind": "quantity", "quantity": {
            "number": {"coefficient": coefficient, "exponent10": exponent}, "unit": unit,
        }}
    candidate_id = f"candidate:storage-{index}"
    candidate = {
        "candidate_id": candidate_id,
        "key": deepcopy(key),
        "value": value,
        "quality": {"assertion": "observed", "qualification": "qualified", "promotion": "promoted", "validity": "good", "availability": "available", "freshness": "fresh", "reasons": []},
        "times": {},
        "freshness_policy": {"policy_id": "policy:gateway-storage-native-receipt", "version": "1.0.0", "fresh_for_ns": "60000000000", "retain_for_ns": "300000000000", "max_wall_uncertainty_ns": "0"},
        "origin": {"origin_id": f"origin:storage-{index}", "kind": "native_observation", "source_id": "source:growatt-bms-a", "source_epoch_id": "epoch:one", "binding_id": "binding:one", "evidence": [{"owner": "helianthus.pack.storage", "kind": "test", "digest": DIGEST, "contract": "helianthus.semantic.kernel/v1", "access": "authorized", "redaction": "metadata_only"}]},
        "evidence": [{}],
        "revision": "1",
        "binding_id": "binding:one",
        "source_epoch_id": "epoch:one",
        "driver_generation": "1",
    }
    return {"asset_id": asset_ref, "key": key, "candidates": [candidate], "conflicts": [], "revision": "1"}


def _payload(*, asset_ref: str = ASSET, pack: str = PACK, operating_withdrawn: bool = False, alternate_protocol: bool = False) -> dict:
    definitions = FACTS[:-1] if operating_withdrawn else FACTS
    facts = [_fact(index, definition, asset_ref=asset_ref, pack=pack) for index, definition in enumerate(definitions)]
    source_id = "source:can-storage-a" if alternate_protocol else "source:growatt-bms-a"
    native = CAN_NATIVE if alternate_protocol else NATIVE
    for row in facts:
        row["candidates"][0]["origin"]["source_id"] = source_id
    requested = [{"kind": "fact", "item_id": fact_id} for fact_id, *_ in FACTS]
    dispositions = []
    for fact_id, _kind, _unit, _coefficient, _ha_unit, outcome, loss_kind in FACTS:
        if operating_withdrawn and fact_id == "storage.status.operating":
            dispositions.append({"kind": "fact", "item_id": fact_id, "outcome": "withheld", "reason": "unsupported_or_withheld", "source_keys": [], "loss": [{"kind": "symbol", "source_items": [native[fact_id]], "description": "soft_starting is withheld"}]})
            continue
        loss = [] if loss_kind is None else [{"kind": loss_kind, "source_items": [native[fact_id]], "description": "accepted projection loss"}]
        dispositions.append({"kind": "fact", "item_id": fact_id, "outcome": outcome, "source_keys": [_key(fact_id, pack=pack)], "loss": loss})
    evaluation_facts = [{"candidate_id": row["candidates"][0]["candidate_id"], "candidate_revision": "1", "freshness": "fresh", "effective_availability": "available"} for row in facts]
    evidence = {"owner": "helianthus.pack.storage", "kind": "test", "digest": DIGEST, "contract": "helianthus.semantic.kernel/v1", "access": "authorized", "redaction": "metadata_only"}
    source = {"source_id": source_id, "source_epoch_id": "epoch:one", "protocol_id": "canbus" if alternate_protocol else "modbus_rtu", "profile_id": "example.storage.public.v1" if alternate_protocol else "growatt.bms.rs485.1xsxxp.v2_02.readonly.v1", "profile_version": "1", "registry_evidence": evidence, "started_at": {}, "state": "current", "revision": "1"}
    binding = {"binding_id": "binding:one", "asset_id": asset_ref, "source_id": source_id, "source_epoch_id": "epoch:one", "driver_generation": "1", "native_resource": evidence, "state": "current", "revision": "1"}
    identity = {"asset_id": asset_ref, "binding_id": "binding:one", "state": "qualified", "basis": [evidence], "revision": "1"}
    slot_evidence = {**evidence, "kind": "synthetic.pack_label"}
    resource = {"resource_id": pack, "kind": "resource.battery_pack", "anchor": {"class": "equipment", "basis": "operator_slot", "slot": "pack-1", "evidence": [slot_evidence]}, "state": "current", "origin": {"origin_id": "origin:pack", "kind": "operator", "evidence": [slot_evidence]}, "revision": "1"}
    snapshot = {"contract": "helianthus.semantic.kernel/v1", "snapshot_id": "snapshot:one", "asset_id": asset_ref, "revisions": REVISIONS, "evaluated_at": {}, "evaluate_monotonic": {}, "sources": [source], "bindings": [binding], "identity_links": [identity], "facts": facts, "services": [], "capabilities": [], "fences": [], "cursors": [], "resources": [resource]}
    evaluation = {"contract": "helianthus.semantic.evaluation/v1", "snapshot_id": "snapshot:one", "revisions": REVISIONS, "context": {}, "facts": evaluation_facts, "evaluation_digest": DIGEST}
    projection = {"contract": "helianthus.semantic.projection/v1", "manifest": {"target_id": "target:gateway-semantic-storage", "target_version": "1.0.0", "kernel_version": "helianthus.semantic.kernel/v1", "pack_versions": [{"id": "helianthus.pack.storage", "version": "1.1.0"}], "mapping_revision": "1"}, "snapshot_id": "snapshot:one", "revisions": REVISIONS, "requested": requested, "dispositions": dispositions}
    return {"data": {"semantic_storage_current": {"snapshot": snapshot, "evaluation": evaluation, "selections": [], "projection": projection}}}


def test_storage_m2m_fixture_maps_the_seven_public_storage_facts() -> None:
    snapshot = storage_m2m.parse_m2m_response(_payload(), expected_asset_ref=ASSET)
    assert [fact.fact_id for fact in snapshot.facts] == [definition[0] for definition in FACTS]
    assert {fact.unit for fact in snapshot.facts} == {"%", "V", "A", "Cel", "Ah", "1"}
    assert snapshot.facts[0].value == Decimal("7.5")
    assert snapshot.facts[2].value == -1
    assert snapshot.facts[3].value == Decimal("24")
    assert snapshot.facts[4].unit == "Ah"
    assert snapshot.facts[4].value == Decimal("123.4")


@pytest.mark.parametrize(
    ("fact_index", "coefficient", "exponent", "display_value", "display_unit"),
    [
        (0, "75", -2, Decimal("75"), "%"),
        (0, "123456789123456789", -18, Decimal("12.3456789123456789"), "%"),
        (3, "29715", -2, Decimal("24"), "Cel"),
        (3, "273149", -3, Decimal("-0.001"), "Cel"),
    ],
)
def test_canonical_wire_conversion_preserves_raw_number_and_display_value(
    fact_index, coefficient, exponent, display_value, display_unit
) -> None:
    payload = _payload()
    snapshot = payload["data"]["semantic_storage_current"]["snapshot"]
    quantity = snapshot["facts"][fact_index]["candidates"][0]["value"]["quantity"]
    quantity["number"] = {"coefficient": coefficient, "exponent10": exponent}
    original = deepcopy(payload)

    with localcontext() as context:
        context.prec = 3
        fact = storage_m2m.parse_m2m_response(payload, expected_asset_ref=ASSET).facts[fact_index]

    assert fact.value == display_value
    assert fact.unit == display_unit
    assert (fact.coefficient, fact.scale) == (coefficient, exponent)
    assert fact.key == (FACTS[fact_index][0], "pack", PACK)
    assert payload == original


@pytest.mark.parametrize(("fact_index", "legacy_unit"), [(0, "unit.percent"), (3, "unit.celsius")])
def test_noncanonical_wire_unit_makes_only_that_reading_unavailable(fact_index, legacy_unit) -> None:
    payload = _payload()
    snapshot = payload["data"]["semantic_storage_current"]["snapshot"]
    snapshot["facts"][fact_index]["candidates"][0]["value"]["quantity"]["unit"] = legacy_unit

    facts = storage_m2m.parse_m2m_response(payload, expected_asset_ref=ASSET).facts
    assert (facts[fact_index].value, facts[fact_index].availability) == (None, "UNAVAILABLE")
    assert all(fact.availability == "AVAILABLE" for index, fact in enumerate(facts) if index != fact_index)


@pytest.mark.parametrize("change", [
    {"resource_id": "resource:other"}, {"kind": "resource.battery"}, {"state": "retired"},
])
def test_facts_must_describe_a_current_battery_pack_of_the_reply(change) -> None:
    payload = _payload()
    payload["data"]["semantic_storage_current"]["snapshot"]["resources"][0].update(change)
    with pytest.raises(storage_m2m.StorageM2MProtocolError):
        storage_m2m.parse_m2m_response(payload, expected_asset_ref=ASSET)


@pytest.mark.parametrize("length", [96, 97, 256])
def test_semreg_asset_id_above_legacy_key_limit_refreshes_with_stable_ids(length: int) -> None:
    asset_ref = "a" * length
    snapshot = storage_m2m.parse_m2m_response(
        _payload(asset_ref=asset_ref, pack=asset_ref), expected_asset_ref=asset_ref
    )
    unique_id = storage_m2m.build_storage_unique_id(
        "entry-1", "storage.state.soc", ("pack", asset_ref)
    )
    assert snapshot.asset_ref == asset_ref
    assert all(fact.dimension == ("pack", asset_ref) for fact in snapshot.facts)
    assert unique_id == storage_m2m.build_storage_unique_id(
        "entry-1", "storage.state.soc", ("pack", asset_ref)
    )


def _enabled_options(asset_ref: str) -> dict[str, object]:
    return {
        "storage_m2m_enabled": True,
        "storage_m2m_endpoint": "https://storage.example.test/graphql/m2m/v1",
        "storage_m2m_asset_ref": asset_ref,
        "storage_m2m_ca_cert_file": "/config/pki/ca.pem",
        "storage_m2m_client_cert_file": "/config/pki/client.pem",
        "storage_m2m_client_key_file": "/config/pki/client.key",
    }


@pytest.mark.parametrize("asset_ref", ["a" * 257, "a" * 512, "a" * 513, "asset with space", f" {ASSET}", f"{ASSET} "])
def test_config_and_response_reject_noncanonical_or_oversize_semreg_asset_ids(
    asset_ref: str,
) -> None:
    with pytest.raises(storage_m2m.StorageM2MProtocolError, match="asset reference"):
        storage_m2m.parse_m2m_response(
            _payload(asset_ref=asset_ref), expected_asset_ref=asset_ref
        )
    with pytest.raises(storage_m2m.StorageM2MProtocolError, match="asset reference"):
        storage_m2m.storage_m2m_config_from_options(_enabled_options(asset_ref))


def test_soft_start_withdraws_only_operating_state() -> None:
    snapshot = storage_m2m.parse_m2m_response(_payload(operating_withdrawn=True), expected_asset_ref=ASSET)
    assert {fact.fact_id for fact in snapshot.facts} == {definition[0] for definition in FACTS[:-1]}


@pytest.mark.parametrize("path", [
    ("snapshot", "asset_id", "other"),
    ("evaluation", "evaluation_digest", "not-a-semreg-digest"),
    ("projection", "manifest", {"target_id": "wrong"}),
])
def test_identity_digest_and_manifest_mismatches_reject(path) -> None:
    payload = _payload()
    current = payload["data"]["semantic_storage_current"]
    if path[0] == "projection":
        current["projection"][path[1]] = path[2]
    else:
        current[path[0]][path[1]] = path[2]
    with pytest.raises(storage_m2m.StorageM2MProtocolError):
        storage_m2m.parse_m2m_response(payload, expected_asset_ref=ASSET)


def test_source_and_binding_identity_mismatches_reject() -> None:
    payload = _payload()
    snapshot = payload["data"]["semantic_storage_current"]["snapshot"]
    snapshot["bindings"][0]["source_id"] = "source:other"
    with pytest.raises(storage_m2m.StorageM2MProtocolError, match="identity"):
        storage_m2m.parse_m2m_response(payload, expected_asset_ref=ASSET)


def test_candidate_provenance_must_match_the_verified_binding() -> None:
    payload = _payload()
    candidate = payload["data"]["semantic_storage_current"]["snapshot"]["facts"][0]["candidates"][0]
    candidate["origin"]["binding_id"] = "binding:other"
    with pytest.raises(storage_m2m.StorageM2MProtocolError, match="provenance"):
        storage_m2m.parse_m2m_response(payload, expected_asset_ref=ASSET)


def test_candidate_generation_must_exactly_match_the_verified_binding() -> None:
    payload = _payload()
    candidate = payload["data"]["semantic_storage_current"]["snapshot"]["facts"][0]["candidates"][0]
    candidate["driver_generation"] = "2"
    with pytest.raises(storage_m2m.StorageM2MProtocolError, match="driver generation"):
        storage_m2m.parse_m2m_response(payload, expected_asset_ref=ASSET)


@pytest.mark.parametrize("target, value", [
    ("binding", None),
    ("binding", "01"),
    ("binding", "0"),
    ("binding", "18446744073709551616"),
    ("candidate", None),
    ("candidate", "not-a-generation"),
])
def test_driver_generation_absent_or_malformed_rejects(target, value) -> None:
    payload = _payload()
    snapshot = payload["data"]["semantic_storage_current"]["snapshot"]
    item = snapshot["bindings"][0] if target == "binding" else snapshot["facts"][0]["candidates"][0]
    if value is None:
        del item["driver_generation"]
    else:
        item["driver_generation"] = value
    with pytest.raises(storage_m2m.StorageM2MProtocolError):
        storage_m2m.parse_m2m_response(payload, expected_asset_ref=ASSET)


def test_qualified_non_modbus_source_uses_the_same_public_storage_contract() -> None:
    payload = _payload(alternate_protocol=True)
    assert storage_m2m.parse_m2m_response(payload, expected_asset_ref=ASSET).facts


@pytest.mark.parametrize("source_items", [
    [],
    [""],
    ["Native/Invalid"],
    ["native.example.canbus.storage.pack_current", "native.example.canbus.storage.pack_current"],
    ["native.example.canbus.storage.pack_current", "native.example.canbus.storage.other"],
])
def test_loss_source_items_must_be_one_canonical_definition_id(source_items) -> None:
    payload = _payload(alternate_protocol=True)
    loss = payload["data"]["semantic_storage_current"]["projection"]["dispositions"][2]["loss"][0]
    loss["source_items"] = source_items
    with pytest.raises(storage_m2m.StorageM2MProtocolError, match="source items"):
        storage_m2m.parse_m2m_response(payload, expected_asset_ref=ASSET)


def test_persisted_descriptor_survives_enabled_boundary_restart_with_its_stable_id(monkeypatch) -> None:
    stored = {
        "schema_version": 1,
        "asset_ref": ASSET,
        "descriptors": [{
            "fact_id": "storage.state.soc",
            "dimension": {"kind": "pack", "value": PACK},
            "unique_id": "entry-1|resource:storage-pack|persisted-soc",
        }],
    }
    first = storage_m2m.load_storage_descriptor_store(
        stored, entry_id="entry-1", asset_ref=ASSET
    )
    persisted = storage_m2m.serialize_storage_descriptor_store(ASSET, first)
    restarted = storage_m2m.load_storage_descriptor_store(
        persisted, entry_id="entry-1", asset_ref=ASSET
    )
    assert restarted[0].unique_id == "entry-1|resource:storage-pack|persisted-soc"
    assert restarted[0].key == ("storage.state.soc", "pack", PACK)

    class Entry:
        entry_id = "entry-1"
        options = {
            "storage_m2m_enabled": True,
            "storage_m2m_endpoint": "https://storage.example.test/graphql/m2m/v1",
            "storage_m2m_asset_ref": ASSET,
            "storage_m2m_ca_cert_file": "/config/pki/ca.pem",
            "storage_m2m_client_cert_file": "/config/pki/client.pem",
            "storage_m2m_client_key_file": "/config/pki/client.key",
            "storage_m2m_descriptors": persisted,
        }

    class Client:
        def __init__(self, **_kwargs):
            pass

        async def async_close(self):
            return None

    async def no_network_refresh(_coordinator, _client):
        return None

    async def tls(_hass, _config):
        return object()

    monkeypatch.setattr(storage_m2m, "StorageM2MClient", Client)
    monkeypatch.setattr(storage_m2m, "async_first_refresh_with_cleanup", no_network_refresh)
    monkeypatch.setattr(storage_m2m, "async_build_storage_ssl_context", tls)
    monkeypatch.setitem(
        sys.modules,
        "aiohttp",
        SimpleNamespace(
            ClientSession=lambda **_kwargs: object(),
            TCPConnector=lambda **_kwargs: object(),
            DummyCookieJar=lambda: object(),
            ClientTimeout=lambda **_kwargs: object(),
        ),
    )
    boundary = asyncio.run(storage_m2m.async_setup_storage_m2m_boundary(object(), Entry(), scan_interval=60))
    assert boundary is not None
    assert boundary.coordinator.data.descriptors[0].unique_id == "entry-1|resource:storage-pack|persisted-soc"


@pytest.mark.parametrize("descriptor", [
    {"fact_id": "storage.unknown", "dimension": {"kind": "pack", "value": PACK}, "unique_id": "entry-1|invalid"},
    {"fact_id": "storage.state.soc", "dimension": {"kind": "scope", "value": "total"}, "unique_id": "entry-1|invalid"},
    {"fact_id": "storage.state.soc", "dimension": {"kind": "pack", "value": PACK}, "unique_id": "entry-1-storage-invalid"},
])
def test_invalid_persisted_descriptor_fails_closed(descriptor) -> None:
    with pytest.raises(storage_m2m.StorageM2MProtocolError):
        storage_m2m.load_storage_descriptor_store(
            {"schema_version": 1, "asset_ref": ASSET, "descriptors": [descriptor]},
            entry_id="entry-1",
            asset_ref=ASSET,
        )


@pytest.mark.parametrize("mutate", [
    lambda payload: payload["data"]["semantic_storage_current"].update({"selections": [{}]}),
    lambda payload: payload["data"]["semantic_storage_current"]["projection"]["dispositions"][2].update({"loss": []}),
    lambda payload: payload["data"]["semantic_storage_current"]["snapshot"]["facts"][0]["candidates"][0]["quality"].update({"qualification": "unqualified"}),
])
def test_selection_loss_and_quality_rejections_do_not_parse(mutate) -> None:
    payload = _payload()
    mutate(payload)
    with pytest.raises(storage_m2m.StorageM2MProtocolError):
        storage_m2m.parse_m2m_response(payload, expected_asset_ref=ASSET)


def test_stale_is_retained_but_expired_is_not_available() -> None:
    payload = _payload()
    evaluations = payload["data"]["semantic_storage_current"]["evaluation"]["facts"]
    evaluations[0]["freshness"] = "stale"
    evaluations[1]["freshness"] = "expired"
    snapshot = storage_m2m.parse_m2m_response(payload, expected_asset_ref=ASSET)
    assert snapshot.facts[0].freshness == "STALE"
    assert snapshot.facts[1].freshness == "EXPIRED"


def test_rejected_update_keeps_last_accepted_coordinator_facts() -> None:
    class Client:
        def __init__(self):
            self.calls = 0

        async def async_current_snapshot(self):
            self.calls += 1
            if self.calls == 1:
                return storage_m2m.parse_m2m_response(_payload(), expected_asset_ref=ASSET)
            raise storage_m2m.StorageM2MProtocolError("revision mismatch")

    async def persist(_descriptors):
        return None

    value = storage_m2m.HelianthusStorageM2MCoordinator(hass=object(), client=Client(), scan_interval=60, entry_id="entry-1", asset_ref=ASSET, descriptors=(), persist_descriptors=persist)
    first = asyncio.run(value._async_update_data())
    second = asyncio.run(value._async_update_data())
    assert second.facts == first.facts
    assert second.error == "contract_failure"


def _rows(payload, fact_id):
    return [row for row in payload["data"]["semantic_storage_current"]["projection"]["dispositions"] if row["item_id"] == fact_id]


def _with_cell(payload, *, fact_id="storage.cell.voltage_minimum", resource="resource:cell"):
    """Add one cell element with its cell record and its item."""
    current = payload["data"]["semantic_storage_current"]
    snapshot = current["snapshot"]
    row = deepcopy(snapshot["facts"][1])
    key = _key(fact_id, pack=resource)
    key["dimensions"][0]["id"] = "storage.dimension.cell"
    row["key"] = key
    row["candidates"][0].update(candidate_id="candidate:cell", key=deepcopy(key))
    snapshot["facts"].append(row)
    cell = deepcopy(snapshot["resources"][0])
    cell.update(resource_id="resource:cell", kind="resource.battery_cell")
    cell["anchor"].update({"class": "component", "slot": "cell-1"})
    snapshot["resources"].append(cell)
    current["evaluation"]["facts"].append({"candidate_id": "candidate:cell", "candidate_revision": "1", "freshness": "fresh", "effective_availability": "available"})
    current["projection"]["requested"].append({"kind": "fact", "item_id": fact_id})
    current["projection"]["dispositions"].append({"kind": "fact", "item_id": fact_id, "outcome": "exact", "source_keys": [deepcopy(key)], "loss": []})
    return payload


def test_a_cell_element_is_accounted_but_not_published() -> None:
    snapshot = storage_m2m.parse_m2m_response(_with_cell(_payload()), expected_asset_ref=ASSET)
    assert [fact.fact_id for fact in snapshot.facts] == [definition[0] for definition in FACTS]


@pytest.mark.parametrize("change", [{"resource": PACK}, {"resource": "resource:absent"}, {"fact_id": "storage.pack.power_of_a_cell", "resource": PACK}])
def test_a_cell_dimension_must_name_a_cell_of_the_reply(change) -> None:
    with pytest.raises(storage_m2m.StorageM2MProtocolError, match="dimension"):
        storage_m2m.parse_m2m_response(_with_cell(_payload(), **change), expected_asset_ref=ASSET)


def test_a_shown_element_cannot_use_the_cell_dimension() -> None:
    payload = _with_cell(_payload(), fact_id="storage.pack.voltage")
    with pytest.raises(storage_m2m.StorageM2MProtocolError, match="dimension"):
        storage_m2m.parse_m2m_response(payload, expected_asset_ref=ASSET)


def test_a_lossy_element_may_be_served_exact_without_loss() -> None:
    payload = _payload()
    row, = _rows(payload, "storage.pack.current")
    row.update(outcome="exact", loss=[])
    assert len(storage_m2m.parse_m2m_response(payload, expected_asset_ref=ASSET).facts) == len(FACTS)


@pytest.mark.parametrize("fact_id, change", [
    ("storage.state.soc", {"outcome": "transformed", "loss": [{"kind": "policy", "source_items": ["native.example.item"], "description": "loss"}]}),
    ("storage.state.soc", {"outcome": "unknown"}),
    ("storage.state.soc", {"outcome": "withheld", "source_keys": [], "reason": "unsupported_or_withheld"}),
])
def test_projection_accepts_only_the_battery_outcomes(fact_id, change) -> None:
    payload = _payload()
    row, = _rows(payload, fact_id)
    row.update(change)
    with pytest.raises(storage_m2m.StorageM2MProtocolError):
        storage_m2m.parse_m2m_response(payload, expected_asset_ref=ASSET)


def test_a_degraded_reading_keeps_its_accounting_and_is_not_published() -> None:
    payload = _payload()
    payload["data"]["semantic_storage_current"]["evaluation"]["facts"][0]["effective_availability"] = "degraded"
    facts = storage_m2m.parse_m2m_response(payload, expected_asset_ref=ASSET).facts
    assert [fact.fact_id for fact in facts] == [definition[0] for definition in FACTS[1:]]


# Recorded reply: helianthus-gateway pull request 2003,
# TestRecordedCurrentsAreTheDriverHostReplies.
def test_the_served_reply_keeps_the_existing_display_values_and_units() -> None:
    path = Path(__file__).parent / "fixtures" / "gateway_m2m_storage_si.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    asset = payload["data"]["semantic_storage_current"]["snapshot"]["asset_id"]
    snapshot = storage_m2m.parse_m2m_response(payload, expected_asset_ref=asset)
    assert {fact.fact_id: (fact.value, fact.unit) for fact in snapshot.facts} == {
        "storage.capacity.charge": (Decimal("0.5"), "Ah"),
        "storage.capacity.discharge": (Decimal("0.6"), "Ah"),
        "storage.pack.current": (Decimal(-1), "A"),
        "storage.pack.voltage": (Decimal(52), "V"),
        "storage.state.soc": (Decimal(75), "%"),
        "storage.status.operating": ("active", "1"),
        "storage.temperature.pack": (Decimal(25), "Cel"),
    }
    assert all((fact.availability, fact.freshness) == ("AVAILABLE", "FRESH") for fact in snapshot.facts)
    pack, = {fact.dimension[1] for fact in snapshot.facts}
    assert pack == payload["data"]["semantic_storage_current"]["snapshot"]["resources"][0]["resource_id"]


@pytest.mark.parametrize("field", ["entry", "element", "pack"])
def test_each_identity_field_changes_the_unique_id(field) -> None:
    base = ("entry-1", "storage.state.soc", ("pack", PACK))
    changed = {"entry": ("entry-2", *base[1:]), "element": (base[0], "storage.pack.voltage", base[2]),
               "pack": (*base[:2], ("pack", "resource:other"))}[field]
    assert storage_m2m.build_storage_unique_id(*changed) != storage_m2m.build_storage_unique_id(*base)


def _add_second_source(payload):
    """Bind the pack voltage to a second source of the same battery."""
    snapshot = payload["data"]["semantic_storage_current"]["snapshot"]
    source = deepcopy(snapshot["sources"][0]) | {"source_id": "source:second", "source_epoch_id": "epoch:second"}
    binding = deepcopy(snapshot["bindings"][0]) | {
        "binding_id": "binding:second", "source_id": "source:second",
        "source_epoch_id": "epoch:second", "driver_generation": "7"}
    link = deepcopy(snapshot["identity_links"][0]) | {"binding_id": "binding:second"}
    snapshot["sources"].append(source)
    snapshot["bindings"].append(binding)
    snapshot["identity_links"].append(link)
    candidate = snapshot["facts"][1]["candidates"][0]
    candidate.update(binding_id="binding:second", source_epoch_id="epoch:second", driver_generation="7")
    candidate["origin"].update(source_id="source:second", source_epoch_id="epoch:second", binding_id="binding:second")
    return snapshot


def test_a_battery_with_two_sources_publishes_the_facts_of_both() -> None:
    payload = _payload()
    _add_second_source(payload)
    snapshot = storage_m2m.parse_m2m_response(payload, expected_asset_ref=ASSET)
    assert [fact.fact_id for fact in snapshot.facts] == [definition[0] for definition in FACTS]


@pytest.mark.parametrize("mutate", [
    lambda snapshot: snapshot["sources"].pop(),
    lambda snapshot: snapshot["bindings"].pop(),
    lambda snapshot: snapshot["identity_links"].pop(),
    lambda snapshot: snapshot["sources"][1].update(state="retired"),
    lambda snapshot: snapshot["bindings"][1].update(state="retired"),
    lambda snapshot: snapshot["identity_links"][1].update(state="candidate"),
    lambda snapshot: snapshot["identity_links"][1].update(resource="resource:absent"),
    lambda snapshot: snapshot["facts"][1]["candidates"][0].update(driver_generation="1"),
    lambda snapshot: snapshot["facts"][1]["candidates"][0]["origin"].update(source_id="source:growatt-bms-a"),
])
def test_a_shown_battery_fact_needs_a_qualified_binding_among_several(mutate) -> None:
    payload = _payload()
    mutate(_add_second_source(payload))
    with pytest.raises(storage_m2m.StorageM2MProtocolError):
        storage_m2m.parse_m2m_response(payload, expected_asset_ref=ASSET)
