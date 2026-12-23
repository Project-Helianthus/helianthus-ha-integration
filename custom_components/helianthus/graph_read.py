"""Decode the detached SemReg graph records used for HA resource identity."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field as dataclass_field, replace
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from .resource_identity import element_key, resource_entity_unique_id
from .semantic_snapshot import RECORDS, SemanticSnapshotError, decode_record, fact_key


class GraphReadError(ValueError):
    """The graph response violates the named wire or reference contract."""


# The gateway contract accepts at most this many rows in one graph page.
PAGE_SIZE = 4096
# The contract's traversal depth for a lens that declares no depth of its own.
MAX_TRAVERSAL_DEPTH = 32

RESOURCE_QUERY = """query SemanticResources($cut_id: String, $page_size: Int!, $page_token: String, $kind: String, $plane: String) {
  semantic_resources(cut_id: $cut_id, page_size: $page_size, page_token: $page_token, kind: $kind, plane: $plane)
}"""
TRAVERSAL_QUERY = """query SemanticTraversal($entry: semantic_graph_entry_input!, $direction: String!, $depth: Int!, $cut_id: String, $page_size: Int!, $page_token: String, $lens: String, $planes: [String!], $definitions: [semantic_graph_element_ref_input!]) {
  semantic_traversal(entry: $entry, direction: $direction, depth: $depth, cut_id: $cut_id, page_size: $page_size, page_token: $page_token, lens: $lens, planes: $planes, definitions: $definitions)
}"""
LENS_QUERY = """query SemanticLens($entry: semantic_graph_entry_input!, $direction: String!, $depth: Int!, $cut_id: String, $page_size: Int!, $page_token: String, $lens: String!) {
  semantic_lens(entry: $entry, direction: $direction, depth: $depth, cut_id: $cut_id, page_size: $page_size, page_token: $page_token, lens: $lens)
}"""
CATALOG_QUERY = """query SemanticElementCatalog { semantic_element_catalog }"""


@dataclass(frozen=True)
class ResourceEntry:
    resource_id: str
    kind: str
    asset_id: str
    planes: tuple[str, ...]


@dataclass(frozen=True)
class ResourcePage:
    cut_id: str
    catalog: str
    completeness: str
    members: tuple[tuple[str, str], ...]
    excluded: tuple[str, ...]
    not_included: tuple[tuple[str, str], ...]
    resources: tuple[ResourceEntry, ...]
    next_page: str | None


@dataclass(frozen=True)
class Resource:
    resource_id: str
    kind: str
    anchor_class: str
    anchor_parent: str | None
    state: str
    slot: str | None = None


@dataclass(frozen=True)
class LensResource:
    resource: Resource
    asset_id: str
    depth: int
    planes: tuple[str, ...]


@dataclass(frozen=True)
class ReachedResource:
    entry: ResourceEntry
    depth: int


@dataclass(frozen=True)
class ElementRef:
    element_id: str
    version: str
    owner_kind: str
    owner_id: str
    owner_version: str | None = None


@dataclass(frozen=True)
class Relation:
    asset_id: str
    definition: ElementRef
    from_resource: str
    to_resource: str
    state: str
    coherence: str
    in_plane: bool | None = None
    core_type: str | None = None
    orientation: str | None = None


@dataclass(frozen=True)
class FactIdentity:
    asset_id: str
    subject: str
    element_id: str
    dimensions: tuple[Mapping[str, Any], ...]
    # The lens carries one candidate, fresh, available and without conflict.
    readable: bool = False
    pack_version: str = ""


@dataclass(frozen=True)
class GraphCut:
    cut_id: str
    completeness: str
    members: tuple[tuple[str, str], ...]
    excluded: tuple[str, ...]
    not_included: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class GraphEntry:
    kind: str
    resource: str | None = None
    lens: str | None = None


@dataclass(frozen=True)
class RelationAbsence:
    definition: ElementRef
    resource: str
    side: str
    state: str


@dataclass(frozen=True)
class CutFinding:
    kind: str
    assets: tuple[str, ...]
    resources: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class FrontierStop:
    resource_id: str
    reason: str
    not_followed: int


@dataclass(frozen=True)
class LensResult:
    """One lens page, or every page of one lens read after combination."""

    lens: str
    catalog: str
    cut: GraphCut
    entry: GraphEntry
    entry_status: str | None
    resources: tuple[LensResource, ...]
    relations: tuple[Relation, ...]
    absences: tuple[RelationAbsence, ...]
    facts: tuple[FactIdentity, ...]
    services: tuple[Mapping[str, Any], ...]
    capabilities: tuple[Mapping[str, Any], ...]
    findings: tuple[CutFinding, ...]
    frontier: tuple[FrontierStop, ...]
    next_page: str | None


@dataclass(frozen=True)
class TraversalPage:
    """One traversal page, or every page of one traversal after combination."""

    catalog: str
    cut: GraphCut
    entry: GraphEntry
    entry_status: str | None
    resources: tuple[ReachedResource, ...]
    relations: tuple[Relation, ...]
    frontier: tuple[FrontierStop, ...]
    next_page: str | None


@dataclass(frozen=True)
class CatalogFact:
    definition: ElementRef
    disposition: str
    value_kind: str
    symbols: tuple[str, ...] | None
    subject_dimension: ElementRef | None
    planes: tuple[str, ...] = ()


@dataclass(frozen=True)
class CatalogUnit:
    state: str
    definition: ElementRef | None = None


@dataclass(frozen=True)
class CatalogBound:
    state: str
    value: Decimal | None = None
    inclusive: bool | None = None


@dataclass(frozen=True)
class CatalogSymbol:
    namespace: str
    token: str


@dataclass(frozen=True)
class CatalogVocabulary:
    state: str
    values: tuple[CatalogSymbol, ...] = ()


@dataclass(frozen=True)
class CatalogFieldDeclaration:
    definition: ElementRef
    value_kind: str
    unit: CatalogUnit
    minimum: CatalogBound
    maximum: CatalogBound
    symbols: CatalogVocabulary


@dataclass(frozen=True)
class CatalogOperation:
    definition: ElementRef
    argument: ElementRef
    # The wire value of the argument that ends the setting.
    release: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class CatalogMetadata:
    digest: str
    lens_depths: Mapping[str, int]
    resource_kinds: Mapping[str, str]
    facts: Mapping[ElementRef, CatalogFact]
    operation_arguments: frozenset[ElementRef]
    field_metadata: Mapping[ElementRef, CatalogFieldDeclaration]
    # Capability -> the operation that it allows.
    operations: Mapping[ElementRef, CatalogOperation] = dataclass_field(default_factory=dict)

    def fact(self, pack_id: str, pack_version: str, element_id: str) -> CatalogFact | None:
        """Resolve a FactKey, which carries no definition version, only when unique."""
        matches = [fact for ref, fact in self.facts.items()
                   if (ref.owner_kind, ref.owner_id, ref.owner_version, ref.element_id)
                   == ("pack", pack_id, pack_version, element_id)]
        return matches[0] if len(matches) == 1 else None


_PLANES = {"physical", "energy", "hydraulic", "control", "diagnostic", "provenance"}
_RELATION_STATES = {"candidate", "qualified", "rejected", "conflict"}
_COHERENCE = {"coherent", "stale", "dangling", "outside_cut", "excluded", "conflict"}
_CORE_TYPES = {"contains", "groups", "supplies", "measures", "controls", "hosts", "relays"}
_ANCHOR_CLASSES = {"equipment", "component", "function", "episode"}
_ANCHOR_BASES = {"native_identity", "native_slot", "operator_slot"}
_OPAQUE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}")
_DEFINITION_ID = re.compile(r"[a-z][a-z0-9]*(?:[._-][a-z0-9]+)+")
_ENTRY_KINDS = {"resource", "lens_roots", "sites"}
_ENTRY_STATUS = {"no_site", "no_lens_root"}
_FRONTIER_REASONS = {"depth_limit", "fanout_limit"}
_FINDING_KINDS = {"duplicate_identity", "same_unit", "contradicted_absence", "anchor_parent_unresolved", "ungraphed"}
_ABSENCE_SIDES = {"from", "to"}
_RELATION_BASES = {"native_observation", "configuration", "gate_rule"}
_NOT_INCLUDED = {"source_unavailable", "publication_withheld", "excluded", "ungraphed"}


def _record(raw: object, required: set[str], context: str, optional: set[str] | frozenset[str] = frozenset()) -> dict:
    if not isinstance(raw, dict):
        raise GraphReadError(f"{context}: expected object")
    if set(raw) - required - optional:
        raise GraphReadError(f"{context}: unknown member")
    if required - raw.keys():
        raise GraphReadError(f"{context}: missing member")
    return raw


def _enum(raw: object, values: set[str], context: str) -> str:
    if not isinstance(raw, str) or raw not in values:
        raise GraphReadError(f"{context}: invalid enum")
    return raw



def _identifier(kind: str, raw: Any) -> Any:
    if kind in {"AssetID", "ResourceID", "SnapshotID"}:
        if not isinstance(raw, str) or not _OPAQUE_ID.fullmatch(raw):
            raise GraphReadError(f"{kind}: invalid identifier")
    elif kind == "DefinitionID":
        if not isinstance(raw, str) or len(raw) > 160 or not _DEFINITION_ID.fullmatch(raw):
            raise GraphReadError(f"{kind}: invalid identifier")
    return raw


def _kernel_shape(kind: str, raw: Any) -> Any:
    """Close the canonical JSON record before reusing the GraphQL value decoder."""
    kind = kind.removeprefix("*")
    if kind.startswith("[]"):
        if not isinstance(raw, list):
            raise GraphReadError(f"{kind}: expected array")
        return [_kernel_shape(kind[2:], child) for child in raw]
    if kind not in RECORDS:
        return _identifier(kind, raw)
    fields = RECORDS[kind]
    record = _record(raw, {k for k, _, optional in fields if not optional}, kind,
                     {k for k, _, optional in fields if optional})
    if any(value is None for value in record.values()):
        raise GraphReadError(f"{kind}: unexpected null")
    return {key: _kernel_shape(child, record[key]) if key in record else None for key, child, _ in fields}


def _kernel(kind: str, raw: Any) -> Any:
    try:
        return decode_record(kind, _kernel_shape(kind, raw))
    except SemanticSnapshotError as exc:
        raise GraphReadError(f"{kind}: {exc}") from exc


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    record: dict[str, Any] = {}
    for key, value in pairs:
        if key in record:
            raise GraphReadError("graph JSON: duplicate member")
        record[key] = value
    return record


def _reject_json_constant(_: str) -> None:
    raise GraphReadError("graph JSON: invalid constant")


def graph_field(data: object, field: str) -> dict:
    """Read the selected GraphQL String field as a closed-parser JSON object."""
    response = _record(data, {field}, "graph response")
    if not isinstance(response[field], str):
        raise GraphReadError("graph response: expected JSON string")
    try:
        decoded = json.loads(response[field], object_pairs_hook=_unique_pairs, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise GraphReadError("graph response: invalid JSON") from exc
    if not isinstance(decoded, dict):
        raise GraphReadError("graph response: expected JSON object")
    return decoded


def _evidence(raw: object) -> None:
    evidence = _kernel("[]EvidenceRef", raw)
    if not 1 <= len(evidence) <= 32 or len({tuple(item.items()) for item in evidence}) != len(evidence):
        raise GraphReadError("resource: invalid evidence set")


def _anchor(raw: object) -> tuple[str, str | None, str | None]:
    row = _record(raw, {"class", "basis", "evidence"}, "resource anchor", {"scheme", "key", "slot", "parent"})
    anchor_class = _enum(row["class"], _ANCHOR_CLASSES, "resource anchor class")
    basis = _enum(row["basis"], _ANCHOR_BASES, "resource anchor basis")
    identity_members = {"scheme", "key"} & row.keys()
    expected = {"scheme", "key"} if basis == "native_identity" else set()
    if identity_members != expected:
        raise GraphReadError("resource anchor: invalid identity arm")
    if identity_members:
        _kernel("DefinitionID", row["scheme"])
        _kernel("Digest", row["key"])
    slot = None
    if "slot" in row:
        slot = _kernel("string", row["slot"])
        if (not 1 <= len(slot.encode("utf-8", "surrogatepass")) <= 128 or unicodedata.normalize("NFC", slot) != slot
                or any(unicodedata.category(char) in {"Cc", "Cs"} for char in slot)):
            raise GraphReadError("resource anchor: invalid slot")
    parent = _kernel("ResourceID", row["parent"]) if "parent" in row else None
    _evidence(row["evidence"])
    return anchor_class, parent, slot


def decode_resource(raw: object) -> Resource:
    """Decode a stored SemReg resource as seen in a kernel snapshot or lens."""
    row = _record(raw, {"resource_id", "kind", "anchor", "state", "origin", "revision"}, "resource", {"supersedes"})
    anchor_class, parent, slot = _anchor(row["anchor"])
    if "supersedes" in row:
        prior = _record(row["supersedes"], {"previous", "evidence"}, "anchor supersession")
        _anchor(prior["previous"])
        _evidence(prior["evidence"])
    _kernel("OriginRef", row["origin"])
    if _kernel("Uint64", row["revision"]) == "0":
        raise GraphReadError("resource: invalid revision")
    return Resource(_kernel("ResourceID", row["resource_id"]), _kernel("DefinitionID", row["kind"]),
                    anchor_class, parent, _enum(row["state"], {"current", "retired", "withdrawn"}, "resource state"), slot)


def decode_lens_resource(raw: object) -> LensResource:
    row = _record(raw, {"resource", "asset_id", "depth"}, "lens resource", {"planes"})
    depth = _kernel("int32", row["depth"])
    if depth < 0:
        raise GraphReadError("lens resource: invalid depth")
    return LensResource(decode_resource(row["resource"]), _kernel("AssetID", row["asset_id"]), depth,
                        _planes(row.get("planes", [])))



def _planes(raw: object) -> tuple[str, ...]:
    planes = tuple(_enum(value, _PLANES, "graph plane") for value in _kernel("[]string", raw))
    if len(set(planes)) != len(planes):
        raise GraphReadError("graph resource: duplicate plane")
    return planes


def _array(raw: object, context: str) -> list:
    if not isinstance(raw, list):
        raise GraphReadError(f"{context}: expected array")
    return raw


def _resource_entry(raw: object) -> ResourceEntry:
    row = _record(raw, {"resource_id", "kind", "asset_id"}, "resource entry", {"planes"})
    return ResourceEntry(_kernel("ResourceID", row["resource_id"]), _kernel("DefinitionID", row["kind"]),
                         _kernel("AssetID", row["asset_id"]), _planes(row.get("planes", [])))


def _members(raw: object, value: str, value_kind: str) -> tuple[tuple[str, str], ...]:
    entries = []
    for item in _array(raw, "graph cut members"):
        row = _record(item, {"asset_id", value}, "graph cut member")
        target = (_enum(row[value], _NOT_INCLUDED, "asset omission") if value == "reason"
                  else _kernel(value_kind, row[value]))
        entries.append((_kernel("AssetID", row["asset_id"]), target))
    if len(dict(entries)) != len(entries):
        raise GraphReadError("graph cut members: duplicate asset")
    return tuple(entries)


def decode_resource_page(raw: object) -> ResourcePage:
    row = _record(raw, {"cut_id", "completeness", "members", "catalog", "resources"}, "resource page",
                  {"excluded", "not_included", "next_page"})
    members = _members(row["members"], "snapshot_id", "SnapshotID")
    resources = tuple(_resource_entry(item) for item in _array(row["resources"], "resources"))
    home_assets = dict(members)
    if any(entry.asset_id not in home_assets for entry in resources):
        raise GraphReadError("resource page: home asset absent from cut")
    if len({resource.resource_id for resource in resources}) != len(resources):
        raise GraphReadError("resource page: duplicate resource ID")
    return ResourcePage(
        _kernel("Digest", row["cut_id"]), _kernel("Digest", row["catalog"]),
        _enum(row["completeness"], {"complete", "partial"}, "cut completeness"), members,
        _kernel("[]AssetID", row.get("excluded", [])), _members(row.get("not_included", []), "reason", "string"),
        resources, _next_page(row),
    )


def combine_resource_pages(pages: Sequence[ResourcePage]) -> tuple[ResourceEntry, ...]:
    """Collect all pages of one served cut and fail closed on duplicate IDs."""
    if not pages or pages[-1].next_page is not None or any(page.next_page is None for page in pages[:-1]):
        raise GraphReadError("resource pages: incomplete listing")
    coordinates = {(p.cut_id, p.catalog, p.completeness, p.members, p.excluded, p.not_included) for p in pages}
    if len(coordinates) != 1:
        raise GraphReadError("resource pages: graph cut changed")
    tokens = {page.next_page for page in pages[:-1]}
    if len(tokens) != len(pages) - 1:
        raise GraphReadError("resource pages: repeated page token")
    resources = tuple(resource for page in pages for resource in page.resources)
    if len({resource.resource_id for resource in resources}) != len(resources):
        raise GraphReadError("resource pages: duplicate resource ID")
    return resources


def _element(raw: object) -> ElementRef:
    row = _record(raw, {"id", "version", "owner"}, "element definition")
    owner = _record(row["owner"], {"kind"}, "element owner", {"pack", "contract", "repository"})
    ownership = _enum(owner["kind"], {"pack", "core", "native"}, "element owner kind")
    arm = {"pack": "pack", "core": "contract", "native": "repository"}[ownership]
    if owner.keys() != {"kind", arm}:
        raise GraphReadError("element owner: invalid owner arm")
    if ownership == "pack":
        pack = _kernel("PackRef", owner[arm])
        owner_id, owner_version = pack["id"], pack["version"]
    else:
        owner_id, owner_version = _kernel("string", owner[arm]), None
    if ownership == "core" and owner_id != "helianthus.semantic.kernel/v1":
        raise GraphReadError("element owner: invalid kernel contract")
    if ownership == "native" and not owner_id:
        raise GraphReadError("element owner: empty native repository")
    return ElementRef(_kernel("DefinitionID", row["id"]), _kernel("SemanticVersion", row["version"]),
                      ownership, owner_id, owner_version)


def _relation(row: dict, *, in_plane=None, core_type=None, orientation=None) -> Relation:
    return Relation(_kernel("AssetID", row["asset_id"]), _element(row["definition"]),
                    _kernel("ResourceID", row["from"]), _kernel("ResourceID", row["to"]),
                    _enum(row["state"], _RELATION_STATES, "relation state"),
                    _enum(row["coherence"], _COHERENCE, "relation coherence"),
                    in_plane, core_type, orientation)


_RELATION_FIELDS = {"asset_id", "definition", "from", "to", "state", "coherence"}


def decode_traversal_relation(raw: object) -> Relation:
    return _relation(_record(raw, _RELATION_FIELDS, "traversal relation"))


def decode_lens_relation(raw: object) -> Relation:
    row = _record(raw, _RELATION_FIELDS | {"in_plane"}, "lens relation", {"core_type", "orientation"})
    core_type = _enum(row["core_type"], _CORE_TYPES, "core relation type") if "core_type" in row else None
    orientation = _enum(row["orientation"], {"as_core", "inverse"}, "relation orientation") if "orientation" in row else None
    relation = _relation(row, in_plane=_kernel("bool", row["in_plane"]), core_type=core_type, orientation=orientation)
    if relation.in_plane and (relation.state != "qualified" or relation.coherence != "coherent"):
        raise GraphReadError("lens relation: unqualified in-plane edge")
    return relation



def _lens_subject(raw: object, key: Mapping[str, Any]) -> str:
    subject = _kernel("ResourceID", raw)
    if not any(d["value"]["kind"] == "text" and d["value"]["text"] == subject for d in key["dimensions"]):
        raise GraphReadError("lens fact: subject missing from its typed dimensions")
    return subject


def decode_lens_fact_identity(raw: object) -> FactIdentity:
    """Keep the canonical fact key and use the explicit lens subject."""
    row = _record(raw, {"asset_id", "definition", "key", "subject", "candidates", "conflicts",
                        "revision", "evaluation", "aggregation", "direction"}, "lens fact", {"sign_reference"})
    definition = _kernel("DefinitionRef", row["definition"])
    key = _kernel("FactKey", row["key"])
    if (definition["id"], definition["pack"]["id"], definition["pack"]["version"]) != (
        key["fact_id"], key["pack_id"], key["pack_version"]
    ):
        raise GraphReadError("lens fact: definition/key mismatch")
    _enum(row["aggregation"], {"member", "aggregate", "not_applicable"}, "lens fact aggregation")
    _enum(row["direction"], {"non_negative", "signed", "not_applicable"}, "lens fact direction")
    _kernel("Uint64", row["revision"])
    if "sign_reference" in row:
        sign = _record(row["sign_reference"], set(), "sign reference", {"native_convention", "relation"})
        if "native_convention" in sign:
            _kernel("bool", sign["native_convention"])
        if "relation" in sign:
            _element(sign["relation"])
    candidates = _kernel("[]FactCandidate", row["candidates"])
    evaluation = _kernel("[]EvaluatedFact", row["evaluation"])
    conflicts = _kernel("[]Conflict", row["conflicts"])
    by_id = {candidate["candidate_id"]: candidate["revision"] for candidate in candidates}
    evaluated = {item["candidate_id"]: item["candidate_revision"] for item in evaluation}
    if len(by_id) != len(candidates) or len(evaluated) != len(evaluation) or by_id != evaluated:
        raise GraphReadError("lens fact: candidate/evaluation mismatch")
    if any(fact_key(candidate["key"]) != fact_key(key) for candidate in candidates):
        raise GraphReadError("lens fact: candidate key mismatch")
    readable = not conflicts and [
        (item["freshness"], item["effective_availability"]) for item in evaluation] == [("fresh", "available")]
    return FactIdentity(_kernel("AssetID", row["asset_id"]), _lens_subject(row["subject"], key),
                        definition["id"], key["dimensions"], readable, key["pack_version"])


def _lens_facts(raw: object, withheld: dict[str, str] | None) -> tuple[FactIdentity, ...]:
    """Decode the facts; with ``withheld``, report one whose reading does not decode.

    Such a fact keeps its identity without a readable value. It is left out
    only when its identity does not decode either.
    """
    facts = []
    for item in _array(raw, "lens facts"):
        try:
            facts.append(decode_lens_fact_identity(item))
        except GraphReadError as exc:
            if withheld is None:
                raise
            key = item.get("key") if isinstance(item, dict) else None
            element = key.get("fact_id") if isinstance(key, dict) else None
            named = isinstance(element, str) and _DEFINITION_ID.fullmatch(element)
            withheld.setdefault(element if named else "unknown", str(exc))
            if named:
                facts.extend(_unread_identity(item))
    return tuple(facts)


def _unread_identity(item: dict) -> list[FactIdentity]:
    try:
        return [decode_lens_fact_identity({**item, "candidates": [], "evaluation": [], "conflicts": []})]
    except GraphReadError:
        return []


def _check_facts(facts: Sequence[FactIdentity], resource_ids: Sequence[str], context: str) -> None:
    """Refuse a fact without its subject resource and a fact that is served twice."""
    if not {fact.subject for fact in facts} <= set(resource_ids):
        raise GraphReadError(f"{context}: fact subject absent from resources")
    keys = {(fact.asset_id, fact.pack_version, element_key(fact.element_id, fact.dimensions)) for fact in facts}
    if len(keys) != len(facts):
        raise GraphReadError(f"{context}: duplicate fact")


def _service(raw: object) -> Mapping[str, Any]:
    """Decode a service and the resource that a lens names for it."""
    row = dict(raw) if isinstance(raw, dict) else raw
    resource = _kernel("ResourceID", row.pop("resource")) if isinstance(row, dict) and "resource" in row else None
    return MappingProxyType({**_kernel("ServiceInstance", row), "resource": resource})


def bind_fact_identity(
    entry_id: str, fact: FactIdentity, resources: Sequence[LensResource],
) -> tuple[str, str]:
    """Bind the fact to its served subject and the component's anchored equipment."""
    by_id = {item.resource.resource_id: item.resource for item in resources}
    if len(by_id) != len(resources):
        raise GraphReadError("lens resources: duplicate resource ID")
    subject = by_id.get(fact.subject)
    if subject is None or subject.state != "current":
        raise GraphReadError("lens fact: subject absent from current resources")
    device = subject
    visited: set[str] = set()
    while device.anchor_class == "component":
        if device.resource_id in visited:
            raise GraphReadError("lens resources: cyclic component anchors")
        visited.add(device.resource_id)
        parent = by_id.get(device.anchor_parent)
        if parent is None or parent.state != "current":
            raise GraphReadError("lens resources: component equipment missing")
        device = parent
    if visited and device.anchor_class != "equipment":
        raise GraphReadError("lens resources: component anchor does not reach equipment")
    return device.resource_id, resource_entity_unique_id(
        entry_id, fact.subject, fact.element_id, fact.dimensions,
    )



def _cut_ref(raw: object) -> GraphCut:
    row = _record(raw, {"cut_id", "completeness", "members"}, "lens cut", {"not_included"})
    return GraphCut(
        _kernel("Digest", row["cut_id"]), _enum(row["completeness"], {"complete", "partial"}, "cut completeness"),
        _members(row["members"], "snapshot_id", "SnapshotID"), (),
        _members(row.get("not_included", []), "reason", "string"),
    )


def _entry_point(raw: object) -> GraphEntry:
    row = _record(raw, {"kind"}, "graph entry", {"resource", "lens"})
    kind = _enum(row["kind"], _ENTRY_KINDS, "graph entry kind")
    if ("resource" in row) != (kind == "resource") or ("lens" in row and kind != "lens_roots"):
        raise GraphReadError("graph entry: invalid entry arm")
    return GraphEntry(
        kind, _kernel("ResourceID", row["resource"]) if "resource" in row else None,
        _kernel("DefinitionID", row["lens"]) if "lens" in row else None,
    )


def _entry_status(row: dict) -> str | None:
    return _enum(row["entry_status"], _ENTRY_STATUS, "graph entry status") if "entry_status" in row else None


def _count(raw: object, context: str) -> int:
    count = _kernel("int32", raw)
    if count < 0:
        raise GraphReadError(f"{context}: negative count")
    return count


def _frontier(raw: object) -> tuple[FrontierStop, ...]:
    stops = []
    for item in _array(raw, "graph frontier"):
        row = _record(item, {"resource_id", "reason", "not_followed"}, "graph frontier")
        stops.append(FrontierStop(
            _kernel("ResourceID", row["resource_id"]), _enum(row["reason"], _FRONTIER_REASONS, "graph frontier reason"),
            _count(row["not_followed"], "graph frontier"),
        ))
    return tuple(stops)


def _absence(raw: object) -> RelationAbsence:
    row = _record(raw, {"definition", "resource", "side", "state", "basis_class", "basis", "origin", "revision"},
                  "relation absence")
    _enum(row["basis_class"], _RELATION_BASES, "relation absence basis")
    _evidence(row["basis"])
    _kernel("OriginRef", row["origin"])
    _kernel("Uint64", row["revision"])
    return RelationAbsence(_element(row["definition"]), _kernel("ResourceID", row["resource"]),
                           _enum(row["side"], _ABSENCE_SIDES, "relation absence side"),
                           _enum(row["state"], _RELATION_STATES, "relation absence state"))


def _finding(raw: object) -> CutFinding:
    row = _record(raw, {"kind"}, "cut finding", {"assets", "resources", "relation", "absence"})
    resources = []
    for item in _array(row.get("resources", []), "cut finding resources"):
        ref = _record(item, {"asset_id", "resource_id"}, "cut finding resource")
        resources.append((_kernel("AssetID", ref["asset_id"]), _kernel("ResourceID", ref["resource_id"])))
    if "relation" in row:
        edge = _record(row["relation"], {"asset_id", "definition", "from", "to"}, "cut finding relation")
        _kernel("AssetID", edge["asset_id"])
        _element(edge["definition"])
        _kernel("ResourceID", edge["from"])
        _kernel("ResourceID", edge["to"])
    if "absence" in row:
        absence = _record(row["absence"], {"asset_id", "definition", "resource", "side"}, "cut finding absence")
        _kernel("AssetID", absence["asset_id"])
        _element(absence["definition"])
        _kernel("ResourceID", absence["resource"])
        _enum(absence["side"], _ABSENCE_SIDES, "cut finding absence side")
    return CutFinding(_enum(row["kind"], _FINDING_KINDS, "cut finding kind"),
                      _kernel("[]AssetID", row.get("assets", [])), tuple(resources))


def _unique_resources(resource_ids: Sequence[str], context: str) -> None:
    if len(set(resource_ids)) != len(resource_ids):
        raise GraphReadError(f"{context}: duplicate resource ID")


def _home_assets(assets: Sequence[str], cut: GraphCut, context: str) -> None:
    if not set(assets) <= set(dict(cut.members)):
        raise GraphReadError(f"{context}: home asset absent from cut")


def decode_lens_result(raw: object, withheld: dict[str, str] | None = None) -> LensResult:
    """Decode one lens page. A lens without a root resource is a valid empty result."""
    row = _record(raw, {"contract", "lens", "catalog", "cut", "entry", "resources"}, "lens result",
                  {"entry_status", "relations", "absences", "facts", "services", "capabilities",
                   "findings", "frontier", "next_page"})
    if row["contract"] != "helianthus.semantic.lens-result/v1":
        raise GraphReadError("lens result: unsupported contract")
    cut = _cut_ref(row["cut"])
    resources = tuple(decode_lens_resource(item) for item in _array(row["resources"], "lens resources"))
    resource_ids = [item.resource.resource_id for item in resources]
    _unique_resources(resource_ids, "lens result")
    relations = tuple(decode_lens_relation(item) for item in _array(row.get("relations", []), "lens relations"))
    facts = _lens_facts(row.get("facts", []), withheld)
    _check_facts(facts, resource_ids, "lens result")
    _home_assets([item.asset_id for item in (*resources, *relations, *facts)], cut, "lens result")
    return LensResult(
        _kernel("DefinitionID", row["lens"]), _kernel("Digest", row["catalog"]), cut, _entry_point(row["entry"]),
        _entry_status(row), resources, relations,
        tuple(_absence(item) for item in _array(row.get("absences", []), "lens absences")), facts,
        tuple(_service(item) for item in _array(row.get("services", []), "lens services")),
        _kernel("[]CapabilityInstance", row.get("capabilities", [])),
        tuple(_finding(item) for item in _array(row.get("findings", []), "lens findings")),
        _frontier(row.get("frontier", [])), _next_page(row),
    )


def _next_page(row: dict) -> str | None:
    """Return the page token; the encoder writes an empty one on the last page."""
    return (_kernel("string", row["next_page"]) or None) if "next_page" in row else None


def _reached(raw: object) -> ReachedResource:
    row = _record(raw, {"resource_id", "kind", "asset_id", "depth"}, "traversal resource", {"planes"})
    depth = _count(row.pop("depth"), "traversal resource")
    return ReachedResource(_resource_entry(row), depth)


def decode_traversal_page(raw: object) -> TraversalPage:
    row = _record(raw, {"cut_id", "completeness", "members", "catalog", "entry", "resources"}, "traversal page",
                  {"excluded", "not_included", "entry_status", "relations", "frontier", "next_page"})
    cut = GraphCut(
        _kernel("Digest", row["cut_id"]), _enum(row["completeness"], {"complete", "partial"}, "cut completeness"),
        _members(row["members"], "snapshot_id", "SnapshotID"), _kernel("[]AssetID", row.get("excluded", [])),
        _members(row.get("not_included", []), "reason", "string"),
    )
    resources = tuple(_reached(dict(item) if isinstance(item, dict) else item)
                      for item in _array(row["resources"], "traversal resources"))
    _unique_resources([item.entry.resource_id for item in resources], "traversal page")
    relations = tuple(decode_traversal_relation(item)
                      for item in _array(row.get("relations", []), "traversal relations"))
    _home_assets([*(item.entry.asset_id for item in resources), *(item.asset_id for item in relations)],
                 cut, "traversal page")
    return TraversalPage(_kernel("Digest", row["catalog"]), cut, _entry_point(row["entry"]), _entry_status(row),
                         resources, relations, _frontier(row.get("frontier", [])), _next_page(row))


def _check_page_run(pages: Sequence[Any], coordinates: set[tuple], context: str) -> None:
    if not pages or pages[-1].next_page is not None or any(page.next_page is None for page in pages[:-1]):
        raise GraphReadError(f"{context}: incomplete read")
    if len(coordinates) != 1:
        raise GraphReadError(f"{context}: graph cut changed")


def _joined(pages: Sequence[Any], member: str) -> tuple:
    return tuple(item for page in pages for item in getattr(page, member))


def combine_lens_pages(pages: Sequence[LensResult]) -> LensResult:
    """Join every page of one lens read and check references across the pages."""
    _check_page_run(pages, {(p.lens, p.catalog, p.cut, p.entry, p.entry_status) for p in pages}, "lens pages")
    result = replace(pages[-1], **{member: _joined(pages, member) for member in (
        "resources", "relations", "absences", "facts", "services", "capabilities", "findings", "frontier")})
    resource_ids = [item.resource.resource_id for item in result.resources]
    _unique_resources(resource_ids, "lens pages")
    _check_facts(result.facts, resource_ids, "lens pages")
    return result


def combine_traversal_pages(pages: Sequence[TraversalPage]) -> TraversalPage:
    _check_page_run(pages, {(p.catalog, p.cut, p.entry, p.entry_status) for p in pages}, "traversal pages")
    result = replace(pages[-1], **{member: _joined(pages, member) for member in ("resources", "relations", "frontier")})
    _unique_resources([item.entry.resource_id for item in result.resources], "traversal pages")
    return result


_Check = Callable[[object], object]


def _scalar(kind: str) -> _Check:
    return lambda raw: _kernel(kind, raw)


def _null_or(check: _Check) -> _Check:
    return lambda raw: None if raw is None else check(raw)


def _list_of(check: _Check) -> _Check:
    """Accept an array; the encoder writes null for an empty one."""
    return _null_or(lambda raw: [check(item) for item in _array(raw, "catalog list")])


def _members_of(context: str, **checks: _Check) -> _Check:
    """Accept an object with exactly these members, each of its own type."""
    def check(raw: object) -> dict:
        row = _record(raw, set(checks), context)
        for name, member in checks.items():
            member(row[name])
        return row
    return check


def _optional_id(raw: object) -> object:
    """Accept a definition ID; the encoder writes an empty text for an absent one."""
    return raw if raw == "" else _kernel("DefinitionID", raw)


# The complete catalog document. A member that the integration does not use is
# checked too, because the catalog action returns the served record.
_text, _texts, _flag = _scalar("string"), _list_of(_scalar("string")), _scalar("bool")
_definition_ids, _elements, _optional_element = _list_of(_scalar("DefinitionID")), _list_of(_element), _null_or(_element)
_catalog_admission = _members_of("catalog admission", Arm=_text, Evidence=_texts, ResearchReport=_text)
_catalog_plane = _members_of("catalog plane", ID=_text, Question=_text, Admission=_catalog_admission)
_catalog_lens = _members_of(
    "catalog lens", ID=_scalar("DefinitionID"), Question=_text, Planes=_null_or(_planes),
    RootKinds=_definition_ids, Relations=_elements, MaxDepth=_scalar("int32"))
_catalog_element = _members_of(
    "catalog entry", Ref=_element, ElementKind=_text, Disposition=_text, Planes=_null_or(_planes),
    Reason=_optional_id, Tracking=_text, Admission=_catalog_admission,
    ResourceKind=_null_or(_members_of("catalog resource kind", AnchorClass=_text, InstallationRoot=_flag)),
    Relation=_null_or(_members_of(
        "catalog relation", CoreType=_text, Orientation=_text, FromKinds=_definition_ids, ToKinds=_definition_ids,
        Cardinality=_text, OverTime=_flag, Medium=_text, BasisClasses=_texts,
        EndpointDimensions=_null_or(_members_of("catalog relation endpoints", From=_element, To=_element)))),
    Dimension=_null_or(_members_of(
        "catalog dimension", Role=_text, ResourceKind=_optional_id, AnchorClasses=_texts, ValueKind=_text,
        Unit=_optional_id, Symbols=_texts)),
    Service=_null_or(_members_of(
        "catalog service", FactKeyDimension=_element, SubjectKind=_optional_id, SubjectClasses=_texts)),
    Fact=_null_or(_members_of(
        "catalog fact", ValueKind=_text, Aggregation=_text, Direction=_text, Qualifiers=_elements, Symbols=_texts,
        Subject=_members_of("catalog fact subject", Status=_text, Dimension=_optional_element, Kind=_optional_id,
                            QualifierDimension=_optional_element),
        SignReference=_null_or(_members_of(
            "catalog sign reference", NativeConvention=_flag, Relation=_optional_element)))),
    Capability=_null_or(_members_of("catalog capability", Service=_element, Operation=_optional_element)),
    Operation=_null_or(_members_of(
        "catalog operation", Argument=_element, Capability=_element, EffectRule=_element, Parameters=_elements,
        Release=_null_or(_members_of("catalog operation release", Argument=_scalar("Value"))))),
    EffectRule=_null_or(_members_of("catalog effect rule", Operation=_element, Fact=_element)),
    KernelState=_null_or(_members_of("catalog kernel state", KernelType=_text, Values=_texts)),
    Presentation=_null_or(_members_of("catalog presentation", Target=_text)),
    Event=_null_or(_members_of(
        "catalog event", Service=_element, Trigger=_element, Condition=_text, Symbols=_texts, Payload=_elements,
        Origin=_text)),
)
_CATALOG_VALUE_KINDS = {"boolean", "quantity", "records", "symbol", "symbols", "text", "time"}
_CATALOG_ELEMENT_KINDS = {"resource_kind", "relation", "dimension", "service", "fact", "capability",
                          "operation", "effect_rule", "evidence_state", "lifecycle_state", "presentation", "event"}


def _catalog_fact(definition, row: dict) -> CatalogFact:
    attrs = _record(row["Fact"], {"ValueKind", "Subject", "Aggregation", "Direction",
                                  "SignReference", "Qualifiers", "Symbols"}, "catalog fact")
    kind = _enum(attrs["ValueKind"], _CATALOG_VALUE_KINDS, "catalog fact value kind")
    symbols = None if attrs["Symbols"] is None else _kernel("[]string", attrs["Symbols"])
    if symbols is not None and (kind not in {"symbol", "symbols"} or not all(symbols)
                                or len(symbols) != len(set(symbols))):
        raise GraphReadError("catalog fact: invalid symbols")
    subject = _record(attrs["Subject"], {"Status", "Dimension", "Kind", "QualifierDimension"}, "catalog fact subject")
    dimension = None if subject["Dimension"] is None else _element(subject["Dimension"])
    status = _enum(subject["Status"], {"resolved", "unresolved"}, "catalog subject status")
    if (status == "resolved") != (dimension is not None):
        raise GraphReadError("catalog fact: invalid subject dimension")
    disposition = _enum(row["Disposition"], {"member", "unsupported", "unknown"}, "catalog disposition")
    return CatalogFact(definition, disposition, kind, symbols, dimension, tuple(row["Planes"] or ()))


def _catalog_operation(
    definition: ElementRef, raw: object,
) -> tuple[ElementRef, CatalogOperation, tuple[ElementRef, ...]]:
    """Return the capability, the operation that it allows and every argument of the operation."""
    operation = _record(raw, {"Argument", "Capability", "EffectRule", "Parameters", "Release"}, "catalog operation")
    params = [] if operation["Parameters"] is None else _array(operation["Parameters"], "catalog operation parameters")
    arguments = tuple(_element(argument) for argument in (operation["Argument"], *params))
    release = None if operation["Release"] is None else dict(operation["Release"]["Argument"])
    return _element(operation["Capability"]), CatalogOperation(definition, arguments[0], release), arguments


def _pack_definition(raw: object) -> ElementRef:
    ref = _kernel("DefinitionRef", raw)
    return ElementRef(ref["id"], ref["version"], "pack", ref["pack"]["id"], ref["pack"]["version"])


def _declaration_arm(raw, *, states, declared, context) -> tuple[str, dict]:
    row = _record(raw, {"state"}, context, declared)
    state = _enum(row["state"], states, context)
    expected = {"state"} | declared if state == "declared" else {"state"}
    return state, _record(row, expected, context)


def _field_unit(raw: object, quantity: bool) -> CatalogUnit:
    state, row = _declaration_arm(raw, states={"declared", "unknown"} if quantity else {"not_applicable"},
                                  declared={"ref"}, context="catalog field unit")
    return CatalogUnit(state, _pack_definition(row["ref"]) if state == "declared" else None)


def _field_bound(raw: object, quantity: bool) -> CatalogBound:
    states = {"declared", "unknown", "unbounded"} if quantity else {"not_applicable"}
    state, row = _declaration_arm(raw, states=states, declared={"value", "inclusive"}, context="catalog field bound")
    if state == "declared":
        return CatalogBound(state, _kernel("Decimal", row["value"]), _kernel("bool", row["inclusive"]))
    return CatalogBound(state)


def _field_symbol(raw: object) -> CatalogSymbol:
    row = _record(raw, {"namespace", "token"}, "catalog field symbol")
    namespace = _kernel("DefinitionID", row["namespace"])
    token = _kernel("string", row["token"])
    if (namespace.startswith("native.") or not 1 <= len(token.encode("utf-8", "surrogatepass")) <= 256
            or unicodedata.normalize("NFC", token) != token
            or any(unicodedata.category(char) in {"Cc", "Cs"} for char in token)):
        raise GraphReadError("catalog field symbol: invalid declared symbol")
    return CatalogSymbol(namespace, token)


def _field_vocabulary(raw: object, symbol_kind: bool) -> CatalogVocabulary:
    state, row = _declaration_arm(raw, states={"declared", "unknown"} if symbol_kind else {"not_applicable"},
                                  declared={"values"}, context="catalog field vocabulary")
    if state != "declared":
        return CatalogVocabulary(state)
    symbols = tuple(_field_symbol(item) for item in _array(row["values"], "catalog field symbols"))
    order = [(symbol.namespace, symbol.token) for symbol in symbols]
    if order != sorted(set(order)):
        raise GraphReadError("catalog field symbols: duplicate or out of order")
    return CatalogVocabulary(state, symbols)


def _field_declaration(raw: object) -> CatalogFieldDeclaration:
    row = _record(raw, {"definition", "value_kind", "unit", "minimum", "maximum", "symbols"}, "catalog field metadata")
    kind = _enum(row["value_kind"], _CATALOG_VALUE_KINDS, "catalog field value kind")
    quantity = kind == "quantity"
    return CatalogFieldDeclaration(
        _pack_definition(row["definition"]), kind, _field_unit(row["unit"], quantity),
        _field_bound(row["minimum"], quantity), _field_bound(row["maximum"], quantity),
        _field_vocabulary(row["symbols"], kind in {"symbol", "symbols"}),
    )


def _check_field_agreement(field: CatalogFieldDeclaration, fact: CatalogFact) -> None:
    if field.value_kind != fact.value_kind:
        raise GraphReadError("catalog field metadata: incompatible fact kind")
    if fact.symbols is not None and field.symbols.state == "declared":
        namespace = field.definition.element_id
        repeated = {CatalogSymbol(namespace, token.removeprefix(namespace + ".")) for token in fact.symbols}
        if set(field.symbols.values) != repeated:
            raise GraphReadError("catalog field metadata: conflicting fact symbols")


def _catalog_fields(raw, facts, arguments) -> Mapping[ElementRef, CatalogFieldDeclaration]:
    declarations = {}
    order = []
    for item in _array(raw, "catalog field metadata"):
        field = _field_declaration(item)
        ref = field.definition
        if ref not in facts and ref not in arguments:
            raise GraphReadError("catalog field metadata: unreferenced definition")
        if ref in facts:
            _check_field_agreement(field, facts[ref])
        order.append((ref.owner_id, ref.owner_version, ref.element_id, ref.version))
        declarations[ref] = field
    if order != sorted(set(order)):
        raise GraphReadError("catalog field metadata: duplicate or out of order")
    return MappingProxyType(declarations)


def decode_catalog_metadata(raw: object) -> CatalogMetadata:
    """Index exact fact, operation and field declaration references from one read."""
    # A gateway whose catalog predates field declarations omits the member: every
    # unit, bound and vocabulary is then undeclared, which is not a decode error.
    row = _record(raw, {"digest", "status", "entries", "planes", "lenses"}, "element catalog", {"field_metadata"})
    digest = _kernel("Digest", row["digest"])
    _enum(row["status"], {"accepted", "draft"}, "catalog status")
    for plane in _array(row["planes"], "catalog planes"):
        _catalog_plane(plane)
    lens_depths = {}
    for raw_lens in _array(row["lenses"], "catalog lenses"):
        lens = _catalog_lens(raw_lens)
        lens_id = _kernel("DefinitionID", lens["ID"])
        if lens_id in lens_depths:
            raise GraphReadError("catalog: duplicate lens")
        lens_depths[lens_id] = _count(lens["MaxDepth"], "catalog lens depth")
    facts = {}
    resource_kinds = {}
    refs = set()
    arguments = set()
    operations = {}
    for raw_entry in _array(row["entries"], "catalog entries"):
        entry = _catalog_element(raw_entry)
        definition = _element(entry["Ref"])
        if definition in refs:
            raise GraphReadError("catalog: duplicate element definition")
        refs.add(definition)
        kind = _enum(entry["ElementKind"], _CATALOG_ELEMENT_KINDS, "catalog element kind")
        if kind == "fact":
            facts[definition] = _catalog_fact(definition, entry)
        elif kind == "operation":
            capability, operations[capability], operation_arguments = _catalog_operation(definition, entry["Operation"])
            arguments.update(operation_arguments)
        elif kind == "resource_kind":
            attributes = _record(entry["ResourceKind"], {"AnchorClass", "InstallationRoot"}, "catalog resource kind")
            resource_kinds[definition.element_id] = _enum(
                attributes["AnchorClass"], _ANCHOR_CLASSES, "catalog resource kind class")
    if not arguments <= refs:
        raise GraphReadError("catalog: undefined operation argument")
    declarations = _catalog_fields(row.get("field_metadata", []), facts, arguments)
    return CatalogMetadata(digest, MappingProxyType(lens_depths), MappingProxyType(resource_kinds), MappingProxyType(facts),
                           frozenset(arguments), declarations, MappingProxyType(operations))


async def _read_pages(client: Any, query: str, field: str, variables: dict[str, Any], decode: Any) -> list[Any]:
    """Read every page of one graph read at the cut that served the first page."""
    pages: list[Any] = []
    tokens: set[str] = set()
    request = {**variables, "page_size": PAGE_SIZE}
    while True:
        page = decode(graph_field(await client.execute(query, dict(request)), field))
        pages.append(page)
        if page.next_page is None:
            return pages
        if page.next_page in tokens:
            raise GraphReadError(f"{field}: repeated page token")
        tokens.add(page.next_page)
        cut_id = page.cut_id if isinstance(page, ResourcePage) else page.cut.cut_id
        request.update(cut_id=cut_id, page_token=page.next_page)


async def fetch_resources(client: Any, **filters: Any) -> ResourcePage:
    """List the resources of one cut, joined into a single page."""
    pages = await _read_pages(client, RESOURCE_QUERY, "semantic_resources", filters, decode_resource_page)
    return replace(pages[-1], resources=combine_resource_pages(pages))


async def fetch_lens(client: Any, lens: str, entry: Mapping[str, str], direction: str, depth: int,
                     withheld: dict[str, str] | None = None, **cut: Any) -> LensResult:
    variables = {"lens": lens, "entry": dict(entry), "direction": direction, "depth": depth, **cut}
    return combine_lens_pages(await _read_pages(
        client, LENS_QUERY, "semantic_lens", variables, lambda raw: decode_lens_result(raw, withheld)))


async def fetch_traversal(client: Any, entry: Mapping[str, str], direction: str, depth: int,
                          **selection: Any) -> TraversalPage:
    variables = {"entry": dict(entry), "direction": direction, "depth": depth, **selection}
    return combine_traversal_pages(await _read_pages(
        client, TRAVERSAL_QUERY, "semantic_traversal", variables, decode_traversal_page))


async def fetch_catalog(client: Any) -> CatalogMetadata:
    return decode_catalog_metadata(graph_field(await client.execute(CATALOG_QUERY), "semantic_element_catalog"))


async def fetch_rooted_lens(client: Any, catalog: CatalogMetadata, lens: str, cut_id: str,
                            withheld: dict[str, str] | None = None) -> LensResult:
    """Read a whole lens from its own roots, as deep as the catalog declares."""
    if lens not in catalog.lens_depths:
        raise GraphReadError(f"catalog: {lens} is not a served lens")
    return await fetch_lens(client, lens, {"kind": "lens_roots", "lens": lens}, "both",
                            catalog.lens_depths[lens] or MAX_TRAVERSAL_DEPTH, withheld, cut_id=cut_id)
