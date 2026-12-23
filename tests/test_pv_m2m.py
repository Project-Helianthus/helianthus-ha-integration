"""SemReg public-PV contract tests."""
from __future__ import annotations
import asyncio
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal, Inexact, Rounded, localcontext
import json
from pathlib import Path
import sys
from types import ModuleType
import pytest

homeassistant = sys.modules.setdefault("homeassistant", ModuleType("homeassistant"))
helpers = sys.modules.setdefault("homeassistant.helpers", ModuleType("homeassistant.helpers")); homeassistant.helpers = helpers
coordinator = sys.modules.setdefault("homeassistant.helpers.update_coordinator", ModuleType("homeassistant.helpers.update_coordinator")); helpers.update_coordinator = coordinator
if not hasattr(coordinator, "DataUpdateCoordinator"):
    class DataUpdateCoordinator:
        def __class_getitem__(cls, _item): return cls
        def __init__(self, *_args, **_kwargs): self.data = None
        def async_set_updated_data(self, value): self.data = value
    coordinator.DataUpdateCoordinator = DataUpdateCoordinator

from custom_components.helianthus import pv_m2m

DIGEST = "sha256:" + "a" * 64
REVISIONS = {"semantic": "1", "identity": "1", "facts": "1", "services": "1", "capabilities": "1"}
def _key(fact="pv.energy.generated", dimension="pv.dimension.system", value="system"):
    return {"pack_id":"helianthus.pack.pv", "pack_version":"1.0.0", "fact_id":fact, "dimensions":[{"id":dimension,"value":{"kind":"text","text":value}}]}
def _candidate(fact="pv.energy.generated", dimension="pv.dimension.system", value="system", *, coefficient="324259173170675748", exponent=3, unit="unit.joule"):
    key = _key(fact, dimension, value)
    return {"asset_id":"pv-asset-01","key":key,"candidates":[{"candidate_id":"candidate:one","key":deepcopy(key),"value":{"kind":"quantity","quantity":{"number":{"coefficient":coefficient,"exponent10":exponent},"unit":unit}},"quality":{"assertion":"observed","qualification":"qualified","promotion":"promoted","validity":"good","availability":"available","freshness":"fresh","reasons":[]},"times":{},"freshness_policy":{"policy_id":"pv.accumulator.v1","version":"1.0.0","fresh_for_ns":"1","retain_for_ns":"2","max_wall_uncertainty_ns":"0"},"origin":{"origin_id":"origin:one","kind":"native_observation","evidence":[{"owner":"test","kind":"test","digest":DIGEST,"contract":"test/v1","access":"public","redaction":"none"}]},"evidence":[{}],"revision":"1"}],"conflicts":[],"revision":"1"}
PREFIX = "projection.gateway.pv."
# The fourteen items of the gateway's photovoltaic target, in its order.
ITEMS = tuple(PREFIX + "inverter." + name for name in (
    "ac.current.phase_a", "ac.current.phase_b", "ac.current.phase_c", "ac.current.total",
    "ac.energy_lifetime", "ac.frequency", "ac.power.active", "ac.voltage.phase_a",
    "ac.voltage.phase_b", "ac.voltage.phase_c", "events.1", "events.2", "operating_state",
    "temperature.cabinet"))
ENERGY_ITEM, FREQUENCY_ITEM, POWER_ITEM = (
    PREFIX + "inverter.ac." + name for name in ("energy_lifetime", "frequency", "power.active"))
def _account(projection, item, key=None, outcome="exact", loss=(), reason=None):
    """Replace the disposition of one item; without a source key it is withheld."""
    row = next(row for row in projection["dispositions"] if row["item_id"] == item)
    row.pop("reason", None)
    row.update(outcome=outcome if key else "withheld", source_keys=[deepcopy(key)] if key else [],
               loss=[{"kind": kind} for kind in loss] if key else [{"kind": "provenance"}])
    if reason or not key:
        row["reason"] = reason or "mapping.native_fact_missing"
def _items():
    projection = {"requested": [{"item_id": item, "kind": "fact"} for item in ITEMS],
                  "dispositions": [{"item_id": item, "kind": "fact"} for item in ITEMS]}
    for item in ITEMS:
        _account(projection, item)
    return projection
def _payload(*, freshness="fresh", availability="available"):
    # Synthetic contract envelope. No served Gateway data is embedded here.
    fact = _candidate(); snapshot = {"contract":"helianthus.semantic.kernel/v1","snapshot_id":"snapshot:one","asset_id":"pv-asset-01","revisions":REVISIONS,"evaluated_at":{},"evaluate_monotonic":{},"sources":[],"bindings":[],"identity_links":[],"facts":[fact],"services":[],"capabilities":[],"fences":[],"cursors":[]}
    evaluation = {"contract":"helianthus.semantic.evaluation/v1","snapshot_id":"snapshot:one","revisions":REVISIONS,"context":{},"facts":[{"candidate_id":"candidate:one","candidate_revision":"1","freshness":freshness,"effective_availability":availability}],"evaluation_digest":DIGEST}
    projection = {"contract":"helianthus.semantic.projection/v1","manifest":{"target_id":"target:gateway-semantic-pv","target_version":"1.0.0","kernel_version":"helianthus.semantic.kernel/v1","pack_versions":[{"id":"helianthus.pack.pv","version":"1.0.0"}],"mapping_revision":"1"},"snapshot_id":"snapshot:one","revisions":REVISIONS,**_items()}
    _account(projection, ENERGY_ITEM, _key(), "transformed", ("policy",), "counter_continuity_unavailable")
    return {"data":{"semantic_pv_current":{"snapshot":snapshot,"evaluation":evaluation,"selections":[],"projection":projection}}}

def _quantity(payload):
    current = payload["data"]["semantic_pv_current"]
    return current["snapshot"]["facts"][0]["candidates"][0]["value"]["quantity"]


def test_parser_maps_generated_energy_without_legacy_continuity() -> None:
    snapshot = pv_m2m.parse_m2m_response(_payload(), expected_asset_ref="pv-asset-01")
    fact = snapshot.facts[0]
    assert fact.key == ("pv.energy.active_export_total", "scope", "total", "system")
    assert fact.unit == "Wh" and fact.value == Decimal("9.007199254740993E+16")
    assert (fact.coefficient, fact.scale, fact.origin_ref) == (
        "324259173170675748", 3, "origin:one",
    )
    assert not hasattr(fact, "continuity")


@pytest.mark.parametrize(
    ("coefficient", "exponent", "expected"),
    [
        ("0", 0, "0E+3"),
        ("3242591731706757524444444044444444404", -12, "900719925474099312345.678901234567890"),
        ("12", 2, "0.333333333333"),
    ],
)
def test_energy_wh_conversion_is_context_independent(coefficient, exponent, expected) -> None:
    payload = _payload()
    source = {"coefficient": coefficient, "exponent10": exponent}
    _quantity(payload)["number"] = source.copy()
    with localcontext(prec=2) as context:
        context.traps[Inexact] = True
        context.traps[Rounded] = True
        fact = pv_m2m.parse_m2m_response(payload, expected_asset_ref="pv-asset-01").facts[0]
    assert fact.value == Decimal(expected)
    assert (fact.coefficient, fact.scale) == (coefficient, exponent)
    assert _quantity(payload)["number"] == source


def _temperature_payload(unit="unit.kelvin"):
    payload = _payload()
    current = payload["data"]["semantic_pv_current"]
    key = _key("pv.temperature.inverter", "pv.dimension.inverter", "inverter")
    fact = current["snapshot"]["facts"][0]
    candidate = fact["candidates"][0]
    fact["key"] = key
    candidate["key"] = deepcopy(key)
    candidate["freshness_policy"]["policy_id"] = "pv.telemetry.fast.v1"
    _account(current["projection"], ENERGY_ITEM)
    _account(current["projection"], PREFIX + "inverter.temperature.cabinet", key, "transformed", ("provenance",))
    _quantity(payload).update(
        unit=unit,
        number={"coefficient": "28915123456789012345", "exponent10": -17},
    )
    return payload


def test_parser_converts_kelvin_point_to_existing_celsius_display() -> None:
    with localcontext(prec=2) as context:
        context.traps[Inexact] = True
        context.traps[Rounded] = True
        fact = pv_m2m.parse_m2m_response(
            _temperature_payload(), expected_asset_ref="pv-asset-01",
        ).facts[0]
    assert fact.key == ("pv.temperature", "sensor_id", "inverter", "inverter")
    assert fact.unit == "Cel" and fact.value == Decimal("16.00123456789012345")
    assert (fact.coefficient, fact.scale, fact.origin_ref) == (
        "28915123456789012345", -17, "origin:one",
    )


@pytest.mark.parametrize("payload, unit", [
    (_payload(), "unit.kilowatt_hour"), (_payload(), "unit.watt_hour"),
    (_temperature_payload(), "unit.celsius"),
])
def test_noncanonical_wire_unit_makes_the_reading_unavailable(payload, unit, caplog) -> None:
    payload = deepcopy(payload)
    _quantity(payload)["unit"] = unit
    fact = pv_m2m.parse_m2m_response(payload, expected_asset_ref="pv-asset-01").facts[0]
    assert (fact.value, fact.availability) == (None, "UNAVAILABLE")
    assert "invalid snapshot fact 0 unit" in caplog.text


def test_non_energy_publishes_when_energy_is_validly_withheld() -> None:
    payload = _payload(); current = payload["data"]["semantic_pv_current"]
    fact = current["snapshot"]["facts"][0]; key = _key("pv.ac.frequency", "pv.dimension.inverter", "inverter")
    fact["key"] = key; candidate = fact["candidates"][0]; candidate["key"] = deepcopy(key)
    candidate["value"] = {"kind":"quantity","quantity":{"number":{"coefficient":"50","exponent10":0},"unit":"unit.hertz"}}
    candidate["freshness_policy"] = {"policy_id":"pv.telemetry.fast.v1","version":"1.0.0","fresh_for_ns":"1","retain_for_ns":"2","max_wall_uncertainty_ns":"0"}
    _account(current["projection"], ENERGY_ITEM)
    _account(current["projection"], FREQUENCY_ITEM, key)
    snapshot = pv_m2m.parse_m2m_response(payload, expected_asset_ref="pv-asset-01")
    assert [fact.fact_id for fact in snapshot.facts] == ["pv.ac.frequency"]
def test_parser_preserves_stale_value() -> None:
    snapshot = pv_m2m.parse_m2m_response(_payload(freshness="stale"), expected_asset_ref="pv-asset-01")
    assert snapshot.facts[0].freshness == "STALE" and snapshot.facts[0].availability == "AVAILABLE"
def test_parser_rejects_the_reply_with_selections_of_the_removed_runtime() -> None:
    payload = _payload()
    payload["data"]["semantic_pv_current"]["selections"] = [{}]
    with pytest.raises(pv_m2m.PVM2MProtocolError, match="selection"):
        pv_m2m.parse_m2m_response(payload, expected_asset_ref="pv-asset-01")
@pytest.mark.parametrize("mutate, match", [
    (lambda projection: (projection["requested"].pop(), projection["dispositions"].pop()), "projection request"),
    (lambda projection: (projection["requested"][0].update(item_id="other"), projection["dispositions"][0].update(item_id="other")), "projection request"),
    (lambda projection: projection["dispositions"][0].update(outcome="unknown"), "projection outcome"),
    (lambda projection: projection["dispositions"][0].update(source_keys=[_key()]), "projection outcome"),
    (lambda projection: projection["dispositions"][4].update(source_keys=[]), "projection outcome"),
])
def test_parser_accepts_only_the_fourteen_items_and_three_outcomes(mutate, match) -> None:
    payload = _payload()
    mutate(payload["data"]["semantic_pv_current"]["projection"])
    with pytest.raises(pv_m2m.PVM2MProtocolError, match=match):
        pv_m2m.parse_m2m_response(payload, expected_asset_ref="pv-asset-01")
def _state_payload(reason):
    payload = _payload()
    current = payload["data"]["semantic_pv_current"]
    fact = current["snapshot"]["facts"][0]
    key = _key("pv.status.operating", "pv.dimension.inverter", "inverter")
    candidate = fact["candidates"][0]
    fact["key"] = key
    candidate["key"] = deepcopy(key)
    candidate["value"] = {"kind":"symbol","symbol":{"namespace":"pv.status.operating","token":"idle","known":True}}
    candidate["freshness_policy"]["policy_id"] = "pv.status.v1"
    _account(current["projection"], ENERGY_ITEM)
    _account(current["projection"], PREFIX + "inverter.operating_state", reason=reason)
    return payload
def test_a_state_that_the_target_withholds_is_not_published() -> None:
    snapshot = pv_m2m.parse_m2m_response(_state_payload("mapping.symbol_unavailable"), expected_asset_ref="pv-asset-01")
    assert snapshot.facts == ()
def test_a_state_withheld_for_another_reason_needs_its_accounting() -> None:
    with pytest.raises(pv_m2m.PVM2MProtocolError, match="accounting"):
        pv_m2m.parse_m2m_response(_state_payload("mapping.native_fact_missing"), expected_asset_ref="pv-asset-01")
def test_parser_rejects_inner_fact_asset_mismatch() -> None:
    payload = _payload(); payload["data"]["semantic_pv_current"]["snapshot"]["facts"][0]["asset_id"] = "pv-asset-other"
    with pytest.raises(pv_m2m.PVM2MProtocolError, match="asset"):
        pv_m2m.parse_m2m_response(payload, expected_asset_ref="pv-asset-01")
def _graph(payload, *records):
    """Add the reply's own graph records: (resource id, kind, state, slot)."""
    evidence = [{"owner":"helianthus.pack.pv","kind":"synthetic.slot","digest":DIGEST,"contract":"test/v1","access":"public","redaction":"none"}]
    payload["data"]["semantic_pv_current"]["snapshot"]["resources"] = [
        {"resource_id":resource_id,"kind":kind,"anchor":{"class":"component" if kind == "resource.phase" else "equipment","basis":"operator_slot","slot":slot,"evidence":evidence},
         "state":state,"origin":{"origin_id":"origin:one","kind":"operator","evidence":evidence},"revision":"1"}
        for resource_id, kind, state, slot in records]
    return payload
def test_energy_subject_must_be_a_current_pv_system_of_the_reply() -> None:
    accepted = _graph(_payload(), ("system", "resource.pv_system", "current", "slot"), ("inverter-1", "resource.inverter", "current", "slot"))
    snapshot = pv_m2m.parse_m2m_response(accepted, expected_asset_ref="pv-asset-01")
    assert snapshot.facts[0].resource_id == "system" and snapshot.equipment_id == "inverter-1"
    for records in ((), (("other", "resource.pv_system", "current", "slot"),), (("system", "resource.inverter", "current", "slot"),), (("system", "resource.pv_system", "retired", "slot"),)):
        with pytest.raises(pv_m2m.PVM2MProtocolError, match="dimension"):
            pv_m2m.parse_m2m_response(_graph(_payload(), *records), expected_asset_ref="pv-asset-01")
@pytest.mark.parametrize("mutate", [
    lambda payload: payload["data"]["semantic_pv_current"]["projection"].update({"requested":[]}),
    lambda payload: payload["data"]["semantic_pv_current"]["projection"]["dispositions"][4].update({"source_keys":[_key("pv.ac.frequency", "pv.dimension.inverter", "inverter")]}),
])
def test_parser_rejects_unbound_energy_projection_loss(mutate) -> None:
    payload = _payload(); mutate(payload)
    with pytest.raises(pv_m2m.PVM2MProtocolError, match="projection"):
        pv_m2m.parse_m2m_response(payload, expected_asset_ref="pv-asset-01")
@pytest.mark.parametrize("mutate", [
    lambda rows: rows.__setitem__(1, deepcopy(rows[0])),
    lambda rows: rows[1].update(item_id="other"),
])
def test_parser_rejects_duplicate_or_missing_projection_disposition(mutate) -> None:
    payload = _payload(); mutate(payload["data"]["semantic_pv_current"]["projection"]["dispositions"])
    with pytest.raises(pv_m2m.PVM2MProtocolError, match="disposition"):
        pv_m2m.parse_m2m_response(payload, expected_asset_ref="pv-asset-01")
def _row(fact_id="pv.ac.power.active", kind="scope", value="total", resource="inverter-1", unique_id="entry-1|inverter-1|saved"):
    return {"fact_id":fact_id, "dimension":{"kind":kind,"value":value}, "resource_id":resource, "equipment_id":"inverter-1", "unique_id":unique_id}
def _load(*rows, version=1, entry_id="entry-1"):
    return pv_m2m.load_pv_descriptor_store({"schema_version":version,"asset_ref":"pv-asset-01","descriptors":list(rows)}, entry_id=entry_id, asset_ref="pv-asset-01")
def test_descriptor_store_round_trip_retains_the_published_identity() -> None:
    descriptors = _load(_row())
    assert descriptors[0] == pv_m2m.PVM2MDescriptor("pv.ac.power.active", ("scope", "total"), "inverter-1", "inverter-1", "entry-1|inverter-1|saved")
    assert pv_m2m.serialize_pv_descriptor_store("pv-asset-01", descriptors)["descriptors"] == [_row()]
@pytest.mark.parametrize("version, row", [
    (0, _row()), (2, _row()), (True, _row()),
    (1, _row(unique_id="other|inverter-1|saved")), (1, _row(unique_id="entry-1-pv-saved")),
    (1, {"fact_id":"pv.ac.power.active", "dimension":{"scope":"total"}, "unique_id":"entry-1-pv-saved"}),
    (0, {"fact_id":"pv.ac.power.active", "dimension_key":"scope", "dimension_value":"total", "unique_id":"entry-1-pv-saved"}),
])
def test_descriptor_store_accepts_only_the_current_form_of_its_own_entry(version, row) -> None:
    with pytest.raises(pv_m2m.PVM2MProtocolError):
        _load(row, version=version)
@pytest.mark.parametrize("path", [("requested", 0, "item_id"), ("dispositions", 0, "kind")])
def test_parser_rejects_unhashable_projection_pair_members(path) -> None:
    payload = _payload(); payload["data"]["semantic_pv_current"]["projection"][path[0]][path[1]][path[2]] = []
    with pytest.raises(pv_m2m.PVM2MProtocolError): pv_m2m.parse_m2m_response(payload, expected_asset_ref="pv-asset-01")
@pytest.mark.parametrize("field", ["freshness", "effective_availability"])
def test_parser_rejects_non_scalar_evaluation_state(field) -> None:
    payload = _payload(); payload["data"]["semantic_pv_current"]["evaluation"]["facts"][0][field] = []
    with pytest.raises(pv_m2m.PVM2MProtocolError): pv_m2m.parse_m2m_response(payload, expected_asset_ref="pv-asset-01")
@pytest.mark.parametrize("field, value", [("availability", []), ("freshness", {}), ("availability", "invalid")])
def test_parser_rejects_invalid_candidate_quality_lifecycle(field, value) -> None:
    payload = _payload(); payload["data"]["semantic_pv_current"]["snapshot"]["facts"][0]["candidates"][0]["quality"][field] = value
    with pytest.raises(pv_m2m.PVM2MProtocolError): pv_m2m.parse_m2m_response(payload, expected_asset_ref="pv-asset-01")
def test_parser_accepts_observed_candidate_assertion() -> None:
    payload = _payload(); payload["data"]["semantic_pv_current"]["snapshot"]["facts"][0]["candidates"][0]["quality"]["assertion"] = "observed"
    assert pv_m2m.parse_m2m_response(payload, expected_asset_ref="pv-asset-01")
@pytest.mark.parametrize("assertion", [None, "", [], {}, "inferred", "unknown"])
def test_parser_rejects_invalid_candidate_assertion(assertion) -> None:
    payload = _payload(); payload["data"]["semantic_pv_current"]["snapshot"]["facts"][0]["candidates"][0]["quality"]["assertion"] = assertion
    with pytest.raises(pv_m2m.PVM2MProtocolError): pv_m2m.parse_m2m_response(payload, expected_asset_ref="pv-asset-01")
def test_parser_rejects_duplicate_semantic_key_before_publication() -> None:
    payload = _payload(); current = payload["data"]["semantic_pv_current"]
    duplicate = deepcopy(current["snapshot"]["facts"][0]); candidate = duplicate["candidates"][0]
    candidate["candidate_id"], candidate["revision"] = "candidate:two", "2"
    candidate["quality"]["availability"] = "degraded"
    duplicate["revision"] = "2"; current["snapshot"]["facts"].append(duplicate)
    current["evaluation"]["facts"].append({"candidate_id":"candidate:two","candidate_revision":"2","freshness":"fresh","effective_availability":"degraded"})
    with pytest.raises(pv_m2m.PVM2MProtocolError, match="duplicate semantic fact key"):
        pv_m2m.parse_m2m_response(payload, expected_asset_ref="pv-asset-01")
@pytest.mark.parametrize("version", [[], {}])
def test_descriptor_store_rejects_non_scalar_schema_version(version) -> None:
    with pytest.raises(pv_m2m.PVM2MProtocolError): pv_m2m.load_pv_descriptor_store({"schema_version":version,"asset_ref":"pv-asset-01","descriptors":[]}, entry_id="entry-1", asset_ref="pv-asset-01")
@pytest.mark.parametrize("revision", [None, "", [], {}, "x" * 33])
def test_parser_rejects_malformed_fact_envelope_revision(revision) -> None:
    payload = _payload(); fact = payload["data"]["semantic_pv_current"]["snapshot"]["facts"][0]
    if revision is None: del fact["revision"]
    else: fact["revision"] = revision
    with pytest.raises(pv_m2m.PVM2MProtocolError): pv_m2m.parse_m2m_response(payload, expected_asset_ref="pv-asset-01")
@pytest.mark.parametrize("row", [
    _row("pv.unknown"), _row("pv.ac.frequency", "phase", "L1"), _row("pv.ac.current", "phase", "L4"),
    _row("pv.ac.frequency", "scope", "wrong"), _row("pv.temperature", "sensor_id", "host:443"),
])
def test_descriptor_store_rejects_unknown_or_incompatible_identity(row) -> None:
    with pytest.raises(pv_m2m.PVM2MProtocolError, match="unsupported descriptor identity"): _load(row)
def test_every_supported_descriptor_identity_retains_saved_unique_id() -> None:
    rows = [
        _row(fact_id, kind, value, unique_id=f"entry-1|{fact_id}|{value}")
        for fact_id, (kind, values) in pv_m2m._DESCRIPTOR_DIMENSIONS.items() for value in values
    ]
    assert len(rows) == 11
    assert [item.unique_id for item in _load(*rows)] == [row["unique_id"] for row in rows]
@pytest.mark.parametrize("mutate", [
    lambda value: value["data"]["semantic_pv_current"].update({"legacy":True}),
    lambda value: value["data"]["semantic_pv_current"]["snapshot"].update({"asset_id":"other"}),
    lambda value: value["data"]["semantic_pv_current"]["evaluation"].update({"evaluation_digest":"bad"}),
    lambda value: value["data"]["semantic_pv_current"]["projection"]["dispositions"][4].update({"reason":"other"}),
])
def test_parser_rejects_contract_drift(mutate) -> None:
    value = _payload(); mutate(value)
    with pytest.raises(pv_m2m.PVM2MProtocolError): pv_m2m.parse_m2m_response(value, expected_asset_ref="pv-asset-01")
def test_closed_error_is_terminal() -> None:
    with pytest.raises(pv_m2m.PVM2MRemoteError): pv_m2m.parse_m2m_response({"data":None,"errors":[{"message":"M2M request failed","path":["semantic_pv_current"],"extensions":{"code":"SOURCE_UNAVAILABLE"}}]}, expected_asset_ref="pv-asset-01")
class _Content:
    def __init__(self, raw): self.raw, self.offset = raw, 0
    async def read(self, size):
        result = self.raw[self.offset:self.offset+size]; self.offset += len(result); return result
class _Response:
    status = 200
    def __init__(self, payload): self.content = _Content(json.dumps(payload).encode())
    async def __aenter__(self): return self
    async def __aexit__(self, *_args): pass
class _Session:
    def __init__(self): self.kwargs = None
    def post(self, _url, **kwargs): self.kwargs = kwargs; return _Response(_payload())
    async def close(self): pass
def test_client_uses_exact_fixed_gateway_operation() -> None:
    session = _Session(); client = pv_m2m.PVM2MClient(session=session, endpoint="https://pv.example.test/graphql/m2m/v1", asset_ref="pv-asset-01")
    asyncio.run(client.async_current_snapshot())
    assert session.kwargs["json"] == {"operationName":"SemanticPVCurrent","query":pv_m2m.SEMANTIC_PV_CURRENT_QUERY,"variables":{"request":{"contract_id":"PUBLIC_GRAPHQL_SEMANTIC_PV_V1","asset_ref":"pv-asset-01"}}}


# Recorded reply: helianthus-gateway pull request 2003,
# TestRecordedCurrentsAreTheDriverHostReplies.
SERVED = Path(__file__).parent / "fixtures" / "gateway_m2m_pv_si.json"


def _served() -> tuple[dict, str]:
    payload = json.loads(SERVED.read_text(encoding="utf-8"))
    return payload, payload["data"]["semantic_pv_current"]["snapshot"]["asset_id"]


def test_the_served_reply_keeps_the_existing_display_values_and_units() -> None:
    payload, asset = _served()
    snapshot = pv_m2m.parse_m2m_response(payload, expected_asset_ref=asset)
    assert {fact.key[:3]: (fact.value, fact.unit) for fact in snapshot.facts} == {
        ("pv.ac.power.active", "scope", "total"): (Decimal("4321.5"), "W"),
        ("pv.ac.frequency", "scope", "total"): (Decimal(50), "Hz"),
        ("pv.operating.state", "scope", "total"): ("generating", "1"),
        ("pv.temperature", "sensor_id", "inverter"): (Decimal(0), "Cel"),
        **{("pv.ac.current", "phase", phase): (Decimal(0), "A") for phase in ("L1", "L2", "L3")},
        **{("pv.ac.voltage.line_to_neutral", "phase", phase): (Decimal(0), "V") for phase in ("L1", "L2", "L3")},
        ("pv.energy.active_export_total", "scope", "total"): (Decimal(0), "Wh"),
    }
    assert all((fact.availability, fact.freshness) == ("AVAILABLE", "FRESH") for fact in snapshot.facts)


def test_the_served_reply_gives_one_equipment_and_distinct_stable_identities() -> None:
    payload, asset = _served()
    snapshots = [pv_m2m.parse_m2m_response(deepcopy(payload), expected_asset_ref=asset) for _ in range(2)]
    first, again = ([pv_m2m.build_pv_unique_id("entry-1", fact) for fact in item.facts] for item in snapshots)
    assert first == again and len(set(first)) == 11
    inverter, = {fact.resource_id for fact in snapshots[0].facts if fact.fact_id == "pv.ac.power.active"}
    assert snapshots[0].equipment_id == inverter


@pytest.mark.parametrize("field", ["entry", "resource", "element", "dimension id", "dimension value"])
def test_each_identity_field_changes_the_unique_id(field) -> None:
    fact = pv_m2m.parse_m2m_response(_payload(), expected_asset_ref="pv-asset-01").facts[0]
    element, dimension, text = fact.semantic_key
    entry = "entry-2" if field == "entry" else "entry-1"
    changed = {
        "resource": replace(fact, resource_id="resource:other"),
        "element": replace(fact, semantic_key=("pv.ac.frequency", dimension, text)),
        "dimension id": replace(fact, semantic_key=(element, "pv.dimension.inverter", text)),
        "dimension value": replace(fact, semantic_key=(element, dimension, "other")),
    }.get(field, fact)
    assert pv_m2m.build_pv_unique_id(entry, changed) != pv_m2m.build_pv_unique_id("entry-1", fact)
