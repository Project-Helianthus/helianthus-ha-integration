"""SemReg Storage consumer for the fixed public GraphQL projection."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal, InvalidOperation
import json
import logging
import re
import ssl
from typing import Any
from urllib.parse import quote, urlsplit

from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import (
    CONF_STORAGE_M2M_ASSET_REF,
    CONF_STORAGE_M2M_CA_CERT_FILE,
    CONF_STORAGE_M2M_CLIENT_CERT_FILE,
    CONF_STORAGE_M2M_CLIENT_KEY_FILE,
    CONF_STORAGE_M2M_DESCRIPTORS,
    CONF_STORAGE_M2M_ENABLED,
    CONF_STORAGE_M2M_ENDPOINT,
    DEFAULT_STORAGE_M2M_ENABLED,
)
from .graph_read import GraphReadError, decode_resource
from .resource_identity import resource_entity_unique_id
from .unit_conversion import UnitConversion, to_display

_LOGGER = logging.getLogger(__name__)
PUBLIC_GRAPHQL_SEMANTIC_STORAGE_V1 = "PUBLIC_GRAPHQL_SEMANTIC_STORAGE_V1"
SEMANTIC_STORAGE_CURRENT_QUERY = """query SemanticStorageCurrent($request: m2m_current_snapshot_request!) {
  semantic_storage_current(request: $request) { snapshot evaluation selections projection }
}"""
M2M_MAX_FACTS = 256
M2M_MAX_RESPONSE_BYTES = 1_048_576
M2M_MAX_JSON_DEPTH = 64
M2M_ASSET_ID_MAX_LENGTH = 256
_DESCRIPTOR_SCHEMA_VERSION = 1
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_INTEGER_RE = re.compile(r"^-?(0|[1-9][0-9]*)$")
_UINT64_RE = re.compile(r"^(0|[1-9][0-9]*)$")
_DEFINITION_ID_RE = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)+$")
_ASSET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]*$")

# The seven facts that this consumer shows.  The dimension is the served
# battery-pack resource ID, never a vendor, transport, or register
# identity.
_FACTS = {
    "storage.state.soc": ("quantity", "unit.ratio", "%", "exact", None),
    "storage.pack.voltage": ("quantity", "unit.volt", "V", "exact", None),
    "storage.pack.current": ("quantity", "unit.ampere", "A", "transformed", "provenance"),
    "storage.temperature.pack": ("quantity", "unit.kelvin", "Cel", "exact", None),
    "storage.capacity.charge": ("quantity", "unit.ampere_hour", "Ah", "transformed", "policy"),
    "storage.capacity.discharge": ("quantity", "unit.ampere_hour", "Ah", "transformed", "policy"),
    "storage.status.operating": ("symbol", "", "1", "transformed", "symbol"),
}
_DISPLAY_CONVERSIONS = {
    "storage.state.soc": UnitConversion.RATIO_TO_PERCENT,
    "storage.temperature.pack": UnitConversion.KELVIN_POINT_TO_CELSIUS,
}
_WITHHELD_OPERATING_REASON = "unsupported_or_withheld"
_PACK_DIMENSION = "storage.dimension.pack"
# The other elements of the reply describe the pack or one of its cells.
_SUBJECT_KINDS = {
    _PACK_DIMENSION: ("resource.battery_pack", "equipment"),
    "storage.dimension.cell": ("resource.battery_cell", "component"),
}

class StorageM2MError(Exception): pass
class StorageM2MProtocolError(StorageM2MError): pass
class StorageM2MTransportError(StorageM2MError): pass
class StorageM2MRemoteError(StorageM2MError):
    def __init__(self, code: str) -> None:
        super().__init__(code); self.code = code
def _validate_descriptor_identity(fact_id: str, dimension: tuple[str, str]) -> None:
    if fact_id not in _FACTS or dimension[0] != "pack":
        raise StorageM2MProtocolError("unsupported descriptor identity")
    _asset_ref(dimension[1], "descriptor pack")

@dataclass(frozen=True)
class StorageM2MConfig:
    endpoint: str; asset_ref: str; ca_cert_file: str; client_cert_file: str = ""; client_key_file: str = ""
@dataclass(frozen=True)
class StorageM2MDescriptor:
    fact_id: str; dimension: tuple[str, str]; unique_id: str
    @property
    def key(self) -> tuple[str, str, str]: return (self.fact_id, *self.dimension)
@dataclass(frozen=True)
class StorageM2MFact:
    fact_id: str; dimension: tuple[str, str]; value: Decimal | str | None
    coefficient: str | None; scale: int | None; unit: str; quality: str
    availability: str; freshness: str; freshness_policy: str; origin_ref: str
    @property
    def key(self) -> tuple[str, str, str]: return (self.fact_id, *self.dimension)
@dataclass(frozen=True)
class StorageM2MSnapshot:
    asset_ref: str; snapshot_id: str; revisions: tuple[str, ...]; evaluation_digest: str; facts: tuple[StorageM2MFact, ...]
@dataclass(frozen=True)
class StorageM2MCoordinatorData:
    descriptors: tuple[StorageM2MDescriptor, ...]; facts: Mapping[tuple[str, str, str], StorageM2MFact]
    source_available: bool; error: str | None

def _map(value: object, required: set[str], context: str, optional: set[str] | None = None) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or not required <= set(value) or not set(value) <= required | (optional or set()):
        raise StorageM2MProtocolError(f"{context} fields are not closed")
    return value
def _text(value: object, context: str, maximum: int = 512) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum: raise StorageM2MProtocolError(f"invalid {context}")
    return value
def _asset_ref(value: object, context: str) -> str:
    value = _text(value, context, M2M_ASSET_ID_MAX_LENGTH)
    if _ASSET_ID_RE.fullmatch(value) is None:
        raise StorageM2MProtocolError(f"invalid {context}")
    return value
def _digest(value: object, context: str) -> str:
    value = _text(value, context, 71)
    if _DIGEST_RE.fullmatch(value) is None: raise StorageM2MProtocolError(f"invalid {context}")
    return value
def _driver_generation(value: object, context: str) -> str:
    value = _text(value, context, 20)
    if _UINT64_RE.fullmatch(value) is None or value == "0" or int(value) > 18_446_744_073_709_551_615:
        raise StorageM2MProtocolError(f"invalid {context}")
    return value
def _loss_source_items(value: object, context: str) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) != 1:
        raise StorageM2MProtocolError(f"invalid {context}")
    items = tuple(_text(item, context, 160) for item in value)
    if any(len(item) < 3 or _DEFINITION_ID_RE.fullmatch(item) is None for item in items) or len(set(items)) != len(items):
        raise StorageM2MProtocolError(f"invalid {context}")
    return items
def _revisions(value: object, context: str) -> tuple[str, ...]:
    item = _map(value, {"semantic", "identity", "facts", "services", "capabilities"}, context, {"structure"})
    return tuple(_text(item[k], f"{context} {k}", 32) for k in ("semantic", "identity", "facts", "services", "capabilities", "structure") if k in item)
def _subjects(value: object) -> dict[str, frozenset[str]]:
    """Return the current packs and cells among the reply's own graph records."""
    if not isinstance(value, list):
        raise StorageM2MProtocolError("invalid snapshot resources")
    try:
        resources = [decode_resource(raw) for raw in value]
    except GraphReadError as exc:
        raise StorageM2MProtocolError("invalid snapshot resource") from exc
    if len({item.resource_id for item in resources}) != len(resources):
        raise StorageM2MProtocolError("duplicate snapshot resource")
    return {
        dimension: frozenset(item.resource_id for item in resources if (item.kind, item.anchor_class) == kind and item.state == "current")
        for dimension, kind in _SUBJECT_KINDS.items()
    }
def _key(value: object, context: str) -> tuple[str, str, str]:
    item = _map(value, {"pack_id", "pack_version", "fact_id", "dimensions"}, context)
    if item["pack_id"] != "helianthus.pack.storage" or item["pack_version"] != "1.1.0" or not isinstance(item["dimensions"], list) or len(item["dimensions"]) != 1: raise StorageM2MProtocolError(f"invalid {context}")
    dimension = _map(item["dimensions"][0], {"id", "value"}, context)
    typed = _map(dimension["value"], {"kind", "text"}, context)
    if dimension["id"] not in _SUBJECT_KINDS or typed["kind"] != "text": raise StorageM2MProtocolError(f"invalid {context}")
    return _text(item["fact_id"], context, 96), _text(dimension["id"], context, 96), _asset_ref(typed["text"], context)
def _value(value: object, kind: str, unit: str, context: str) -> tuple[Decimal | str, str | None, int | None]:
    item = _map(value, {"kind"}, context, {"quantity", "symbol"})
    if item["kind"] != kind: raise StorageM2MProtocolError(f"invalid {context} kind")
    if kind == "symbol":
        symbol = _map(item.get("symbol"), {"namespace", "token", "known"}, context)
        token = _text(symbol["token"], f"{context} symbol token", 64)
        if symbol["namespace"] != "storage.status.operating" or symbol["known"] is not True or token not in {"active", "standby"}: raise StorageM2MProtocolError(f"invalid {context} symbol")
        return token, None, None
    quantity = _map(item.get("quantity"), {"number", "unit"}, context)
    number = _map(quantity["number"], {"coefficient", "exponent10"}, context)
    coefficient, exponent = number["coefficient"], number["exponent10"]
    if quantity["unit"] != unit:
        raise StorageM2MProtocolError(f"invalid {context} unit")
    if not isinstance(coefficient, str) or coefficient == "-0" or _INTEGER_RE.fullmatch(coefficient) is None or isinstance(exponent, bool) or not isinstance(exponent, int) or not -18 <= exponent <= 18: raise StorageM2MProtocolError(f"invalid {context} value")
    try: return Decimal(f"{coefficient}e{exponent}"), coefficient, exponent
    except InvalidOperation as exc: raise StorageM2MProtocolError(f"invalid {context} value") from exc


def _candidate_value(
    value: object, kind: str, unit: str, fact_id: str, context: str,
) -> tuple[Decimal | str | None, str | None, int | None]:
    try:
        if value is None:
            raise StorageM2MProtocolError(f"missing {context} value")
        parsed, coefficient, scale = _value(value, kind, unit, context)
    except StorageM2MProtocolError as exc:
        _LOGGER.warning("Storage reading unavailable for %s: %s", fact_id, exc)
        return None, None, None
    conversion = _DISPLAY_CONVERSIONS.get(fact_id)
    if conversion is not None and isinstance(parsed, Decimal):
        parsed = to_display(parsed, conversion)
    return parsed, coefficient, scale


def _origin(value: object, context: str) -> str:
    item = _map(value, {"origin_id", "kind", "evidence"}, context, {"source_id", "source_epoch_id", "binding_id"})
    if item["kind"] != "native_observation" or not isinstance(item["evidence"], list) or not item["evidence"]: raise StorageM2MProtocolError(f"invalid {context}")
    for evidence in item["evidence"]: _digest(_map(evidence, {"owner", "kind", "digest", "contract", "access", "redaction"}, context)["digest"], context)
    return _text(item["origin_id"], context, 255)

def _candidate(raw: object, index: int, expected_asset_ref: str, subjects: Mapping[str, frozenset[str]], identities: frozenset[tuple[str, str, str, str]]) -> tuple[StorageM2MFact | None, str, tuple[str, str, str], str]:
    context = f"snapshot fact {index}"; envelope = _map(raw, {"asset_id", "key", "candidates", "conflicts", "revision"}, context)
    if envelope["asset_id"] != expected_asset_ref: raise StorageM2MProtocolError(f"invalid {context} asset")
    _text(envelope["revision"], f"{context} revision", 32)
    semantic_key = _key(envelope["key"], context)
    mapping = _FACTS.get(semantic_key[0])
    if semantic_key[2] not in subjects[semantic_key[1]] or (mapping is not None and semantic_key[1] != _PACK_DIMENSION):
        raise StorageM2MProtocolError(f"invalid {context} dimension")
    if not isinstance(envelope["candidates"], list) or len(envelope["candidates"]) != 1 or envelope["conflicts"] != []: raise StorageM2MProtocolError(f"invalid {context}")
    candidate = _map(
        envelope["candidates"][0],
        {"candidate_id", "key", "quality", "times", "freshness_policy", "origin", "evidence", "revision"},
        context,
        {"value", "binding_id", "source_epoch_id", "driver_generation", "causal", "derivation"},
    )
    candidate_id = _text(candidate["candidate_id"], context, 255)
    if _key(candidate["key"], context) != semantic_key or not isinstance(candidate["evidence"], list) or not candidate["evidence"]: raise StorageM2MProtocolError(f"invalid {context}")
    origin_data = _map(candidate["origin"], {"origin_id", "kind", "evidence"}, f"{context} provenance", {"source_id", "source_epoch_id", "binding_id"})
    origin = _origin(origin_data, f"{context} provenance")
    joins = (origin_data.get("source_id"), origin_data.get("source_epoch_id"), origin_data.get("binding_id"))
    generations = {item[3] for item in identities if item[:3] == joins}
    if not generations or candidate.get("binding_id") != joins[2] or candidate.get("source_epoch_id") != joins[1]:
        raise StorageM2MProtocolError(f"invalid {context} provenance")
    if _driver_generation(candidate.get("driver_generation"), f"{context} driver generation") not in generations:
        raise StorageM2MProtocolError(f"invalid {context} driver generation")
    revision = _text(candidate["revision"], f"{context} revision", 32)
    if mapping is None: return None, candidate_id, semantic_key, revision
    fact_id, (kind, semantic_unit, unit, _outcome, _loss) = semantic_key[0], mapping
    quality = _map(candidate["quality"], {"assertion", "qualification", "promotion", "validity", "availability", "freshness", "reasons"}, context)
    if _text(quality["assertion"], f"{context} quality assertion", 32) != "observed": raise StorageM2MProtocolError(f"invalid {context} quality assertion")
    candidate_availability = _text(quality["availability"], f"{context} quality availability", 32)
    candidate_freshness = _text(quality["freshness"], f"{context} quality freshness", 32)
    if candidate_availability not in {"available", "degraded", "unavailable", "withdrawn"} or candidate_freshness not in {"fresh", "stale", "expired", "unknown"}: raise StorageM2MProtocolError(f"invalid {context} quality lifecycle")
    freshness_policy = _map(candidate["freshness_policy"], {"policy_id", "version", "fresh_for_ns", "retain_for_ns", "max_wall_uncertainty_ns"}, context)
    if freshness_policy["policy_id"] != "policy:gateway-storage-native-receipt" or freshness_policy["version"] != "1.0.0" or not isinstance(quality["reasons"], list): raise StorageM2MProtocolError(f"invalid {context} policy")
    if quality["qualification"] != "qualified" or quality["promotion"] != "promoted" or quality["validity"] != "good": return None, candidate_id, semantic_key, revision
    parsed, coefficient, scale = _candidate_value(
        candidate.get("value"), kind, semantic_unit, fact_id, context
    )
    return StorageM2MFact(fact_id, ("pack", semantic_key[2]), parsed, coefficient, scale, unit, "GOOD", "PENDING", "PENDING", "policy:gateway-storage-native-receipt", origin), candidate_id, semantic_key, revision

def _error(payload: Mapping[str, Any]) -> None:
    item = _map(payload, {"data", "errors"}, "error envelope")
    if item["data"] is not None or not isinstance(item["errors"], list) or len(item["errors"]) != 1: raise StorageM2MProtocolError("invalid error envelope")
    error = _map(item["errors"][0], {"message", "path", "extensions"}, "error")
    code = _map(error["extensions"], {"code"}, "error")["code"]
    if error["message"] != "M2M request failed" or error["path"] != ["semantic_storage_current"] or not isinstance(code, str): raise StorageM2MProtocolError("invalid error envelope")
    raise StorageM2MRemoteError(code)


def _bindings(sources: list[object], bindings: list[object], expected_asset_ref: str) -> dict[str, tuple[tuple[str, str], str, bool]]:
    """Join each binding to its source and record whether both are current."""
    known_sources: dict[tuple[str, str], bool] = {}
    for raw in sources:
        source = _map(raw, {"source_id", "source_epoch_id", "protocol_id", "profile_id", "profile_version", "registry_evidence", "started_at", "state", "revision"}, "storage source")
        source_key = (_text(source["source_id"], "storage source id", 256), _text(source["source_epoch_id"], "storage source epoch", 256))
        if source_key in known_sources:
            raise StorageM2MProtocolError("invalid storage identity")
        _text(source["protocol_id"], "storage protocol", 256)
        _text(source["profile_id"], "storage profile", 256)
        _text(source["profile_version"], "storage profile version", 64)
        _text(source["revision"], "storage source revision", 32)
        known_sources[source_key] = source["state"] == "current"
    known_bindings: dict[str, tuple[tuple[str, str], str, bool]] = {}
    for raw in bindings:
        binding = _map(raw, {"binding_id", "asset_id", "source_id", "source_epoch_id", "driver_generation", "native_resource", "state", "revision"}, "storage binding")
        binding_id = _text(binding["binding_id"], "storage binding id", 256)
        driver_generation = _driver_generation(binding["driver_generation"], "storage binding driver generation")
        source_key = (_text(binding["source_id"], "storage binding source", 256), _text(binding["source_epoch_id"], "storage binding epoch", 256))
        if binding["asset_id"] != expected_asset_ref or source_key not in known_sources or binding_id in known_bindings:
            raise StorageM2MProtocolError("invalid storage identity")
        _text(binding["revision"], "storage binding revision", 32)
        known_bindings[binding_id] = (source_key, driver_generation, binding["state"] == "current" and known_sources[source_key])
    return known_bindings


def _identity(snapshot: Mapping[str, Any], expected_asset_ref: str, packs: frozenset[str]) -> frozenset[tuple[str, str, str, str]]:
    """Return the current, qualified source bindings of the configured asset."""
    sources, bindings, links = snapshot["sources"], snapshot["bindings"], snapshot["identity_links"]
    if not isinstance(sources, list) or not isinstance(bindings, list) or not isinstance(links, list):
        raise StorageM2MProtocolError("invalid storage identity")
    known_bindings = _bindings(sources, bindings, expected_asset_ref)
    qualified: set[tuple[str, str, str, str]] = set()
    for raw in links:
        link = _map(raw, {"asset_id", "binding_id", "state", "basis", "revision"}, "storage identity link", {"resource", "key"})
        binding_id = _text(link["binding_id"], "storage identity binding", 256)
        if link["asset_id"] != expected_asset_ref or binding_id not in known_bindings:
            raise StorageM2MProtocolError("invalid storage identity")
        _text(link["revision"], "storage identity revision", 32)
        if not isinstance(link["basis"], list) or not link["basis"]:
            raise StorageM2MProtocolError("invalid storage identity basis")
        _origin({"origin_id": "identity", "kind": "native_observation", "evidence": link["basis"]}, "storage identity basis")
        source_key, driver_generation, current = known_bindings[binding_id]
        if current and link["state"] == "qualified" and link.get("resource", next(iter(packs), None)) in packs:
            qualified.add((*source_key, binding_id, driver_generation))
    if not qualified:
        raise StorageM2MProtocolError("invalid storage identity")
    return frozenset(qualified)
def _projection(value: object, snapshot_id: str, revisions: tuple[str, ...], keys: set[tuple[str, str, str]], published: set[tuple[str, str, str]]) -> None:
    item = _map(value, {"contract", "manifest", "snapshot_id", "revisions", "requested", "dispositions"}, "projection")
    if item["contract"] != "helianthus.semantic.projection/v1" or item["snapshot_id"] != snapshot_id or _revisions(item["revisions"], "projection revisions") != revisions: raise StorageM2MProtocolError("invalid projection binding")
    manifest = _map(item["manifest"], {"target_id", "target_version", "kernel_version", "pack_versions", "mapping_revision"}, "projection manifest")
    if manifest["target_id"] != "target:gateway-semantic-storage" or manifest["target_version"] != "1.0.0" or manifest["kernel_version"] != "helianthus.semantic.kernel/v1" or manifest["mapping_revision"] != "1" or manifest["pack_versions"] != [{"id": "helianthus.pack.storage", "version": "1.1.0"}]: raise StorageM2MProtocolError("invalid projection manifest")
    if not isinstance(item["requested"], list) or not isinstance(item["dispositions"], list) or len(item["requested"]) != len(item["dispositions"]): raise StorageM2MProtocolError("invalid projection accounting")
    requested = set()
    for raw in item["requested"]:
        request = _map(raw, {"item_id", "kind"}, "projection request")
        pair = (_text(request["kind"], "projection request kind", 96), _text(request["item_id"], "projection request item", 96))
        if pair in requested: raise StorageM2MProtocolError("duplicate projection request")
        requested.add(pair)
    dispositions = set(); accounted = set()
    withheld = set()
    for raw in item["dispositions"]:
        disposition = _map(raw, {"kind", "item_id", "outcome", "source_keys", "loss"}, "projection disposition", {"reason"})
        pair = (_text(disposition["kind"], "projection disposition kind", 96), _text(disposition["item_id"], "projection disposition item", 96))
        if pair in dispositions: raise StorageM2MProtocolError("duplicate projection disposition")
        if pair not in requested: raise StorageM2MProtocolError("unrequested projection disposition")
        dispositions.add(pair)
        fact_id = pair[1]
        if pair[0] != "fact":
            raise StorageM2MProtocolError("invalid storage projection disposition")
        outcome, source_keys, losses = disposition["outcome"], disposition["source_keys"], disposition["loss"]
        if not isinstance(losses, list) or len(losses) > M2M_MAX_FACTS: raise StorageM2MProtocolError("invalid projection loss")
        if outcome == "withheld":
            if fact_id != "storage.status.operating" or disposition.get("reason") != _WITHHELD_OPERATING_REASON or source_keys != [] or len(losses) != 1:
                raise StorageM2MProtocolError("invalid operating withdrawal")
            detail = _map(losses[0], {"kind", "source_items", "description"}, "operating withdrawal loss", {"reversible"})
            if detail["kind"] != "symbol":
                raise StorageM2MProtocolError("invalid operating withdrawal loss")
            _loss_source_items(detail["source_items"], "operating withdrawal source items")
            withheld.add(fact_id)
            continue
        if not isinstance(source_keys, list) or not source_keys:
            raise StorageM2MProtocolError("invalid projection source")
        sources = {_key(source, "projection source") for source in source_keys}
        if len(sources) != len(source_keys) or not sources <= keys or any(key[0] != fact_id for key in sources):
            raise StorageM2MProtocolError("invalid projection source")
        if outcome == "exact":
            if losses != []:
                raise StorageM2MProtocolError("unexpected projection loss")
        elif outcome == "transformed" and fact_id in _FACTS and _FACTS[fact_id][3] == "transformed":
            if len(losses) != 1:
                raise StorageM2MProtocolError("missing projection loss")
            loss = _map(losses[0], {"kind", "source_items", "description"}, "projection loss", {"reversible"})
            if loss["kind"] != _FACTS[fact_id][4]:
                raise StorageM2MProtocolError("invalid projection loss")
            _loss_source_items(loss["source_items"], "projection loss source items")
        else:
            raise StorageM2MProtocolError("invalid projection outcome")
        accounted.update(sources)
    if dispositions != requested: raise StorageM2MProtocolError("incomplete projection disposition")
    if {fact_id for _, fact_id in requested} != {key[0] for key in keys} | withheld:
        raise StorageM2MProtocolError("unexpected storage projection request")
    if not published <= accounted: raise StorageM2MProtocolError("missing projection accounting for published fact")

def parse_m2m_response(payload: object, *, expected_asset_ref: str) -> StorageM2MSnapshot:
    expected_asset_ref = _asset_ref(expected_asset_ref, "asset reference")
    if not isinstance(payload, Mapping): raise StorageM2MProtocolError("response envelope must be an object")
    if "errors" in payload: _error(payload)
    current = _map(_map(_map(payload, {"data"}, "success envelope")["data"], {"semantic_storage_current"}, "success data")["semantic_storage_current"], {"snapshot", "evaluation", "selections", "projection"}, "semantic Storage current")
    snapshot = _map(current["snapshot"], {"contract", "snapshot_id", "asset_id", "revisions", "evaluated_at", "evaluate_monotonic", "sources", "bindings", "identity_links", "facts", "services", "capabilities", "fences", "cursors", "resources"}, "snapshot", {"retained_observations", "relations", "relation_absences"})
    if snapshot["contract"] != "helianthus.semantic.kernel/v1" or snapshot["asset_id"] != expected_asset_ref or not isinstance(snapshot["facts"], list) or len(snapshot["facts"]) > M2M_MAX_FACTS: raise StorageM2MProtocolError("invalid snapshot")
    snapshot_id, revisions = _text(snapshot["snapshot_id"], "snapshot id", 255), _revisions(snapshot["revisions"], "snapshot revisions")
    subjects = _subjects(snapshot["resources"])
    identities = _identity(snapshot, expected_asset_ref, subjects[_PACK_DIMENSION])
    candidates = [_candidate(raw, index, expected_asset_ref, subjects, identities) for index, raw in enumerate(snapshot["facts"])]
    if len({key for _, _, key, _ in candidates}) != len(candidates): raise StorageM2MProtocolError("duplicate semantic fact key")
    bindings = {candidate_id: (key, revision) for _, candidate_id, key, revision in candidates}
    ids = set(bindings)
    if len(ids) != len(candidates): raise StorageM2MProtocolError("duplicate candidate")
    evaluation = _map(current["evaluation"], {"contract", "snapshot_id", "revisions", "context", "facts", "evaluation_digest"}, "evaluation", {"retained_observations"})
    if evaluation["contract"] != "helianthus.semantic.evaluation/v1" or evaluation["snapshot_id"] != snapshot_id or _revisions(evaluation["revisions"], "evaluation revisions") != revisions or not isinstance(evaluation["facts"], list) or len(evaluation["facts"]) != len(candidates): raise StorageM2MProtocolError("invalid evaluation")
    digest = _digest(evaluation["evaluation_digest"], "evaluation digest"); states: dict[str, tuple[str, str]] = {}
    for raw in evaluation["facts"]:
        item = _map(raw, {"candidate_id", "candidate_revision", "freshness", "effective_availability"}, "evaluated fact")
        cid = _text(item["candidate_id"], "evaluated candidate", 255)
        freshness, availability = _text(item["freshness"], "evaluated freshness", 32), _text(item["effective_availability"], "evaluated availability", 32)
        if cid in states or cid not in ids or item["candidate_revision"] != bindings[cid][1] or freshness not in {"fresh", "stale", "expired"} or availability not in {"available", "degraded", "unavailable", "withdrawn"}: raise StorageM2MProtocolError("invalid evaluated fact")
        states[cid] = (freshness, availability)
    if set(states) != ids or current["selections"] != []: raise StorageM2MProtocolError("unexpected storage selection")
    facts: list[StorageM2MFact] = []; published = set()
    for fact, cid, semantic_key, _ in (row for row in candidates if row[2][0] in _FACTS):
        if fact is None:
            raise StorageM2MProtocolError("unsupported storage fact")
        freshness, availability = states[cid]
        if availability in {"degraded", "withdrawn"}: continue
        published.add(semantic_key)
        facts.append(
            replace(
                fact,
                availability=(
                    "AVAILABLE"
                    if availability == "available" and fact.value is not None
                    else "UNAVAILABLE"
                ),
                freshness=freshness.upper(),
            )
        )
    if len({fact.key for fact in facts}) != len(facts): raise StorageM2MProtocolError("duplicate mapped fact")
    _projection(current["projection"], snapshot_id, revisions, {key for _, _, key, _ in candidates}, published)
    return StorageM2MSnapshot(expected_asset_ref, snapshot_id, revisions, digest, tuple(facts))

def _reject_duplicate_pairs(pairs: Sequence[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result: raise StorageM2MProtocolError("duplicate response object key")
        result[key] = value
    return result
def _validate_json_depth(raw: bytes) -> None:
    depth = 0; quoted = False; escaped = False
    for byte in raw:
        if quoted:
            if escaped: escaped = False
            elif byte == 92: escaped = True
            elif byte == 34: quoted = False
        elif byte == 34: quoted = True
        elif byte in (91, 123):
            depth += 1
            if depth > M2M_MAX_JSON_DEPTH: raise StorageM2MProtocolError("response exceeds bounded JSON depth")
        elif byte in (93, 125) and depth: depth -= 1

class StorageM2MClient:
    def __init__(self, *, session: object, endpoint: str, asset_ref: str) -> None:
        _validate_endpoint(endpoint); self._session, self._endpoint, self._asset_ref = session, endpoint, _asset_ref(asset_ref, "asset reference")
    async def async_current_snapshot(self) -> StorageM2MSnapshot:
        body = {"operationName": "SemanticStorageCurrent", "query": SEMANTIC_STORAGE_CURRENT_QUERY, "variables": {"request": {"contract_id": PUBLIC_GRAPHQL_SEMANTIC_STORAGE_V1, "asset_ref": self._asset_ref}}}
        try:
            async with self._session.post(self._endpoint, json=body, headers={"Accept": "application/json", "Content-Type": "application/json"}, allow_redirects=False) as response:
                if response.status != 200: raise StorageM2MTransportError(f"unexpected HTTP status {response.status}")
                raw = await _read_bounded_response(response.content)
        except StorageM2MError: raise
        except Exception as exc: raise StorageM2MTransportError("HTTPS request failed") from exc
        if len(raw) > M2M_MAX_RESPONSE_BYTES: raise StorageM2MProtocolError("response exceeds bounded size")
        _validate_json_depth(raw)
        try: payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_pairs)
        except StorageM2MError: raise
        except (UnicodeError, json.JSONDecodeError, RecursionError) as exc: raise StorageM2MProtocolError("response is not valid JSON") from exc
        return parse_m2m_response(payload, expected_asset_ref=self._asset_ref)
    async def async_close(self) -> None: await self._session.close()
async def _read_bounded_response(content: object) -> bytes:
    chunks: list[bytes] = []; total = 0
    while total <= M2M_MAX_RESPONSE_BYTES:
        chunk = await content.read(min(65_536, M2M_MAX_RESPONSE_BYTES + 1 - total))
        if not isinstance(chunk, bytes): raise StorageM2MProtocolError("response body is not bytes")
        if not chunk: break
        chunks.append(chunk); total += len(chunk)
    return b"".join(chunks)
def _validate_endpoint(endpoint: str) -> None:
    parsed = urlsplit(endpoint) if isinstance(endpoint, str) else None
    if parsed is None or parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path != "/graphql/m2m/v1": raise ValueError("Storage semantic endpoint must be the dedicated HTTPS route")

def storage_m2m_config_from_options(options: Mapping[str, object]) -> StorageM2MConfig | None:
    names = (CONF_STORAGE_M2M_ENDPOINT, CONF_STORAGE_M2M_ASSET_REF, CONF_STORAGE_M2M_CA_CERT_FILE, CONF_STORAGE_M2M_CLIENT_CERT_FILE, CONF_STORAGE_M2M_CLIENT_KEY_FILE); values = []
    for name in names:
        value = options.get(name, "")
        if not isinstance(value, str) or len(value) > 4096 or any(char in value for char in ("\x00", "\r", "\n")) or "-----BEGIN" in value.upper(): raise ValueError(f"invalid {name}")
        values.append(value if name == CONF_STORAGE_M2M_ASSET_REF else value.strip())
    if options.get(CONF_STORAGE_M2M_ENABLED, DEFAULT_STORAGE_M2M_ENABLED) is not True:
        if values[0]: _validate_endpoint(values[0])
        return None
    if any(not value for value in values[:3]): raise ValueError("enabled Storage semantic configuration is incomplete")
    if bool(values[3]) != bool(values[4]): raise ValueError("client certificate and key must be configured together")
    _validate_endpoint(values[0]); _asset_ref(values[1], "asset reference")
    return StorageM2MConfig(*values)
def validate_storage_m2m_options(options: Mapping[str, object]) -> bool:
    try: storage_m2m_config_from_options(options)
    except (StorageM2MProtocolError, ValueError): return False
    return True
def storage_m2m_option_signature(options: Mapping[str, object]) -> tuple[object, ...]:
    return tuple(options.get(key) for key in ("scan_interval", CONF_STORAGE_M2M_ENABLED, CONF_STORAGE_M2M_ENDPOINT, CONF_STORAGE_M2M_ASSET_REF, CONF_STORAGE_M2M_CA_CERT_FILE, CONF_STORAGE_M2M_CLIENT_CERT_FILE, CONF_STORAGE_M2M_CLIENT_KEY_FILE))
def build_storage_unique_id(entry_id: str, fact_id: str, dimension: tuple[str, str]) -> str:
    _validate_descriptor_identity(fact_id, dimension)
    return resource_entity_unique_id(entry_id, dimension[1], fact_id, ({"id": "storage.dimension.pack", "value": {"kind": "text", "text": dimension[1]}},))
def load_storage_descriptor_store(raw: object, *, entry_id: str, asset_ref: str) -> tuple[StorageM2MDescriptor, ...]:
    asset_ref = _asset_ref(asset_ref, "asset reference")
    if raw is None: return ()
    store = _map(raw, {"schema_version", "asset_ref", "descriptors"}, "descriptor store")
    if store["asset_ref"] != asset_ref: return ()
    if isinstance(store["schema_version"], bool) or store["schema_version"] != _DESCRIPTOR_SCHEMA_VERSION or not isinstance(store["descriptors"], list) or len(store["descriptors"]) > M2M_MAX_FACTS: raise StorageM2MProtocolError("unsupported descriptor store")
    result = []
    for raw_descriptor in store["descriptors"]:
        item = _map(raw_descriptor, {"fact_id", "dimension", "unique_id"}, "descriptor")
        raw_dimension = _map(item["dimension"], {"kind", "value"}, "descriptor dimension")
        dimension = (_text(raw_dimension["kind"], "descriptor"), _text(raw_dimension["value"], "descriptor"))
        descriptor = StorageM2MDescriptor(_text(item["fact_id"], "descriptor"), dimension, _text(item["unique_id"], "descriptor", 4096))
        _validate_descriptor_identity(descriptor.fact_id, descriptor.dimension)
        if not descriptor.unique_id.startswith(quote(entry_id, safe="") + "|"): raise StorageM2MProtocolError("descriptor unique id belongs to another entry")
        result.append(descriptor)
    if len({item.key for item in result}) != len(result) or len({item.unique_id for item in result}) != len(result): raise StorageM2MProtocolError("duplicate descriptor")
    return tuple(result)
def serialize_storage_descriptor_store(asset_ref: str, descriptors: Sequence[StorageM2MDescriptor]) -> dict[str, object]:
    asset_ref = _asset_ref(asset_ref, "asset reference")
    if len(descriptors) > M2M_MAX_FACTS or len({item.key for item in descriptors}) != len(descriptors) or len({item.unique_id for item in descriptors}) != len(descriptors): raise StorageM2MProtocolError("invalid descriptor store")
    for descriptor in descriptors: _validate_descriptor_identity(descriptor.fact_id, descriptor.dimension)
    return {"schema_version": _DESCRIPTOR_SCHEMA_VERSION, "asset_ref": asset_ref, "descriptors": [{"fact_id": item.fact_id, "dimension": {"kind": item.dimension[0], "value": item.dimension[1]}, "unique_id": item.unique_id} for item in descriptors]}
async def async_persist_storage_descriptor_store(hass: object, entry: object, *, asset_ref: str, descriptors: Sequence[StorageM2MDescriptor]) -> None:
    options = dict(getattr(entry, "options", {}) or {}); store = serialize_storage_descriptor_store(asset_ref, descriptors)
    if options.get(CONF_STORAGE_M2M_DESCRIPTORS) != store:
        options[CONF_STORAGE_M2M_DESCRIPTORS] = store; hass.config_entries.async_update_entry(entry, options=options)

class HelianthusStorageM2MCoordinator(DataUpdateCoordinator[StorageM2MCoordinatorData]):
    def __init__(self, *, hass: object, client: StorageM2MClient | object | None, scan_interval: int, entry_id: str, asset_ref: str, descriptors: Sequence[StorageM2MDescriptor], persist_descriptors: Callable[[tuple[StorageM2MDescriptor, ...]], Awaitable[None]]) -> None:
        super().__init__(hass, _LOGGER, name=f"Helianthus semantic Storage {entry_id}", update_interval=timedelta(seconds=max(1, int(scan_interval))))
        self._client, self._entry_id, self.asset_ref, self._persist = client, entry_id, _asset_ref(asset_ref, "asset reference"), persist_descriptors; self.data = StorageM2MCoordinatorData(tuple(descriptors), {}, False, "not_refreshed")
    async def _async_update_data(self) -> StorageM2MCoordinatorData:
        previous = self.data
        if self._client is None: return StorageM2MCoordinatorData(previous.descriptors, previous.facts, False, "configuration_failure")
        try: snapshot = await self._client.async_current_snapshot()
        except StorageM2MTransportError: return StorageM2MCoordinatorData(previous.descriptors, previous.facts, False, "transport_failure")
        except StorageM2MRemoteError as exc: return StorageM2MCoordinatorData(previous.descriptors, previous.facts, False, exc.code.lower())
        except StorageM2MProtocolError: return StorageM2MCoordinatorData(previous.descriptors, previous.facts, False, "contract_failure")
        descriptors = list(previous.descriptors); known = {item.key for item in descriptors}
        for fact in snapshot.facts:
            if fact.key not in known and len(descriptors) < M2M_MAX_FACTS:
                descriptor = StorageM2MDescriptor(fact.fact_id, fact.dimension, build_storage_unique_id(self._entry_id, fact.fact_id, fact.dimension)); descriptors.append(descriptor); known.add(descriptor.key)
        descriptors_tuple = tuple(descriptors)
        if descriptors_tuple != previous.descriptors: await self._persist(descriptors_tuple)
        self.data = StorageM2MCoordinatorData(descriptors_tuple, {fact.key: fact for fact in snapshot.facts}, True, None); return self.data
    def mark_unavailable(self, reason: str) -> None: self.async_set_updated_data(StorageM2MCoordinatorData(self.data.descriptors, self.data.facts, False, reason))
@dataclass
class StorageM2MBoundary:
    coordinator: HelianthusStorageM2MCoordinator | object; client: StorageM2MClient | object | None
    async def async_close(self) -> None:
        self.coordinator.mark_unavailable("unloaded")
        if self.client is not None: await self.client.async_close()
async def async_first_refresh_with_cleanup(coordinator: object, client: StorageM2MClient | object | None) -> None:
    try: await coordinator.async_config_entry_first_refresh()
    except BaseException:
        if client is not None:
            try: await client.async_close()
            except Exception: _LOGGER.warning("Semantic Storage HTTPS client cleanup failed")
        raise
async def async_setup_storage_m2m_boundary(hass: object, entry: object, *, scan_interval: int) -> StorageM2MBoundary | None:
    config = storage_m2m_config_from_options(entry.options)
    if config is None: return None
    try: descriptors = load_storage_descriptor_store(entry.options.get(CONF_STORAGE_M2M_DESCRIPTORS), entry_id=entry.entry_id, asset_ref=config.asset_ref)
    except StorageM2MProtocolError: descriptors = ()
    client: StorageM2MClient | None = None
    try:
        import aiohttp
        tls = await async_build_storage_ssl_context(hass, config); client = StorageM2MClient(session=aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls, limit=1), cookie_jar=aiohttp.DummyCookieJar(), timeout=aiohttp.ClientTimeout(total=15, connect=10)), endpoint=config.endpoint, asset_ref=config.asset_ref)
    except Exception: _LOGGER.warning("Semantic Storage HTTPS client setup failed for %s", entry.entry_id)
    async def persist(updated: tuple[StorageM2MDescriptor, ...]) -> None: await async_persist_storage_descriptor_store(hass, entry, asset_ref=config.asset_ref, descriptors=updated)
    coordinator = HelianthusStorageM2MCoordinator(hass=hass, client=client, scan_interval=scan_interval, entry_id=entry.entry_id, asset_ref=config.asset_ref, descriptors=descriptors, persist_descriptors=persist)
    await async_first_refresh_with_cleanup(coordinator, client); return StorageM2MBoundary(coordinator, client)
def _build_storage_ssl_context(config: StorageM2MConfig) -> ssl.SSLContext:
    tls = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=config.ca_cert_file)
    tls.check_hostname = True
    tls.verify_mode = ssl.CERT_REQUIRED
    if config.client_cert_file or config.client_key_file:
        if not config.client_cert_file or not config.client_key_file:
            raise ValueError("client certificate and key must be configured together")
        tls.load_cert_chain(certfile=config.client_cert_file, keyfile=config.client_key_file)
    return tls
async def async_build_storage_ssl_context(hass: object, config: StorageM2MConfig) -> ssl.SSLContext: return await hass.async_add_executor_job(_build_storage_ssl_context, config)
