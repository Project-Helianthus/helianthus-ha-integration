"""Public SemReg record shapes for the shared graph identity reader."""

import asyncio
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import json

import pytest

from custom_components.helianthus.graph_read import (
    PAGE_SIZE,
    GraphReadError,
    bind_fact_identity,
    combine_lens_pages,
    combine_resource_pages,
    decode_catalog_metadata,
    decode_lens_fact_identity,
    decode_lens_relation,
    decode_lens_resource,
    decode_lens_result,
    decode_resource,
    decode_resource_page,
    decode_traversal_page,
    decode_traversal_relation,
    fetch_lens,
    fetch_resources,
    fetch_rooted_lens,
    fetch_traversal,
    graph_field,
)

from semantic_graph_fixtures import LENS, recorded_reply, served_read


DIGEST = "sha256:" + "1" * 64
EVIDENCE = {"owner": "helianthus.pack.pv", "kind": "operator.test", "digest": DIGEST,
            "contract": "helianthus.semantic.kernel/v1", "access": "authorized", "redaction": "metadata_only"}
PACK = {"id": "helianthus.pack.pv", "version": "1.0.0"}


def resource(resource_id="resource:inverter", parent=None):
    anchor = {"class": "equipment", "basis": "operator_slot", "slot": "1", "evidence": [EVIDENCE]}
    if parent is not None:
        anchor.update({"class": "component", "basis": "native_slot", "parent": parent})
    return {"resource_id": resource_id, "kind": "resource.inverter" if parent is None else "resource.phase",
            "state": "current", "anchor": anchor, "revision": "1",
            "origin": {"origin_id": "origin:example", "kind": "operator", "evidence": [EVIDENCE]}}


def lens_resource(row, *, home="asset:home"):
    return decode_lens_resource({"resource": row, "asset_id": home, "depth": 0, "planes": ["physical"]})


def fact(subject="resource:L1"):
    return {"asset_id": "asset:observer", "definition": {"id": "pv.ac.current", "pack": PACK, "version": "1.0.0"},
            "key": {"pack_id": PACK["id"], "pack_version": PACK["version"], "fact_id": "pv.ac.current",
                    "dimensions": [
                        {"id": "pv.dimension.phase", "value": {"kind": "text", "text": subject}},
                        {"id": "pv.dimension.limit", "value": {"kind": "quantity", "quantity": {
                            "number": {"coefficient": "125", "exponent10": -2}, "unit": "unit.ampere"}}},
                        {"id": "pv.dimension.enabled", "value": {"kind": "boolean", "boolean": False}},
                    ]},
            "subject": subject, "candidates": [], "conflicts": [], "revision": "1", "evaluation": [],
            "aggregation": "member", "direction": "signed"}


def relation(**changes):
    return {"asset_id": "asset:home", "definition": {
        "id": "pv.relation.inverter_phase", "version": "1.0.0", "owner": {"kind": "pack", "pack": PACK}},
        "from": "resource:inverter", "to": "resource:L1", "coherence": "coherent", "state": "qualified",
        **changes}


def test_canonical_graph_string_has_closed_record_and_duplicate_checks():
    original = resource()
    parsed = graph_field({"semantic_lens": json.dumps(original)}, "semantic_lens")
    assert decode_resource(parsed).resource_id == "resource:inverter"
    with pytest.raises(GraphReadError, match="duplicate member"):
        graph_field({"semantic_lens": '{"nested":{"origin":1,"origin":2}}'}, "semantic_lens")
    with pytest.raises(GraphReadError, match="expected JSON string"):
        graph_field({"semantic_lens": original}, "semantic_lens")
    with pytest.raises(GraphReadError, match="unknown member"):
        decode_resource({**original, "private_hint": "unsupported"})
    with pytest.raises(GraphReadError, match="unknown member"):
        decode_resource({**original, "origin": {**original["origin"], "extra": True}})


def test_lens_and_traversal_edges_keep_their_actual_shape():
    assert decode_traversal_relation(relation()).in_plane is None
    wire = relation(in_plane=True, core_type="contains", orientation="as_core")
    edge = decode_lens_relation(wire)
    assert edge.from_resource == "resource:inverter" and edge.to_resource == "resource:L1"
    assert edge.orientation == "as_core"
    assert edge.definition.owner_id == PACK["id"]
    blocked = relation(in_plane=False, state="candidate", coherence="dangling", to="resource:not-in-page")
    assert decode_lens_relation(blocked).to_resource == "resource:not-in-page"
    with pytest.raises(GraphReadError, match="unknown member"):
        decode_traversal_relation(wire)
    with pytest.raises(GraphReadError, match="unqualified in-plane"):
        decode_lens_relation({**blocked, "in_plane": True})
    with pytest.raises(GraphReadError, match="invalid owner arm"):
        row = relation()
        row["definition"]["owner"]["repository"] = "invalid"
        decode_traversal_relation(row)


def test_lens_subject_and_typed_qualifiers_survive_pack_version_and_anchor_supersession():
    first = fact()
    subject = resource("resource:L1", "resource:inverter")
    pool = [lens_resource(subject), lens_resource(resource())]
    identity = decode_lens_fact_identity(first)
    assert identity.asset_id == "asset:observer"
    assert identity.dimensions[1]["value"]["quantity"]["number"] == Decimal("1.25")
    assert identity.dimensions[2]["value"]["boolean"] is False
    device, unique = bind_fact_identity("entry", identity, pool)
    assert device == "resource:inverter"
    assert "resource%3AL1" in unique and "asset%3Aobserver" not in unique
    # A new observed source or pack revision leaves the resource and the typed qualifiers intact.
    updated = deepcopy(first)
    updated["definition"]["pack"]["version"] = updated["key"]["pack_version"] = "1.1.0"
    updated["asset_id"] = "asset:another-observer"
    next_resource = deepcopy(subject)
    next_resource["supersedes"] = {"previous": subject["anchor"], "evidence": [EVIDENCE]}
    next_resource["anchor"] = {**subject["anchor"], "basis": "native_identity", "scheme": "test.id", "key": DIGEST}
    next_resource["revision"] = "2"
    assert bind_fact_identity("entry", decode_lens_fact_identity(updated),
                              [lens_resource(next_resource), lens_resource(resource())]) == (device, unique)
    other = deepcopy(updated)
    other["key"]["dimensions"][2]["value"]["boolean"] = True
    assert bind_fact_identity("entry", decode_lens_fact_identity(other), pool) != (device, unique)
    assert bind_fact_identity("entry", decode_lens_fact_identity(fact("resource:L2")),
                              [*pool, lens_resource(resource("resource:L2", "resource:inverter"))])[1] != unique


def test_rejects_unknown_kind_duplicate_dimension_and_mismatched_definition():
    invalid = fact()
    invalid["key"]["dimensions"][0]["value"] = {"kind": "text", "text": "resource:L1", "made_up": False}
    with pytest.raises(GraphReadError, match="unknown member"):
        decode_lens_fact_identity(invalid)
    invalid = fact()
    invalid["key"]["dimensions"].append(invalid["key"]["dimensions"][0])
    with pytest.raises(GraphReadError, match="duplicate dimension"):
        decode_lens_fact_identity(invalid)
    invalid = fact()
    invalid["definition"]["id"] = "pv.ac.voltage"
    with pytest.raises(GraphReadError, match="definition/key mismatch"):
        decode_lens_fact_identity(invalid)
    invalid = fact()
    invalid["subject"] = "resource:another-phase"
    with pytest.raises(GraphReadError, match="subject missing from its typed dimensions"):
        decode_lens_fact_identity(invalid)


def test_never_substitutes_asset_for_missing_subject_or_guess_parent_equipment():
    current = decode_lens_fact_identity(fact())
    inverter = lens_resource(resource())
    phase = lens_resource(resource("resource:L1", "resource:inverter"))
    with pytest.raises(GraphReadError, match="subject absent"):
        bind_fact_identity("entry", current, [inverter])
    with pytest.raises(GraphReadError, match="equipment missing"):
        bind_fact_identity("entry", current, [phase])
    with pytest.raises(GraphReadError, match="cyclic component anchors"):
        bind_fact_identity("entry", current, [phase, lens_resource(resource("resource:inverter", "resource:L1"))])
    with pytest.raises(GraphReadError, match="duplicate resource ID"):
        bind_fact_identity("entry", current, [inverter, phase, phase])



def test_resource_pages_require_same_served_cut_and_home_asset():
    home = {"asset_id": "asset:home", "snapshot_id": DIGEST}
    entry = {"resource_id": "resource:inverter", "asset_id": home["asset_id"], "kind": "resource.inverter"}
    page = {"cut_id": DIGEST, "catalog": DIGEST, "completeness": "partial", "members": [home],
            "resources": [entry], "not_included": [{"asset_id": "asset:missing", "reason": "source_unavailable"}]}
    first = decode_resource_page({**page, "next_page": "pt1.opaque"})
    second = decode_resource_page({**page, "resources": [{**entry, "resource_id": "resource:other"}]})
    assert [resource.resource_id for resource in combine_resource_pages([first, second])] == [
        "resource:inverter", "resource:other"]
    assert first.not_included == (("asset:missing", "source_unavailable"),)
    assert combine_resource_pages([decode_resource_page({**page, "resources": []})]) == ()
    with pytest.raises(GraphReadError, match="incomplete listing"):
        combine_resource_pages([first])
    with pytest.raises(GraphReadError, match="graph cut changed"):
        combine_resource_pages([first, decode_resource_page({**page, "cut_id": "sha256:" + "2" * 64})])
    with pytest.raises(GraphReadError, match="duplicate resource ID"):
        combine_resource_pages([first, decode_resource_page(page)])
    with pytest.raises(GraphReadError, match="home asset absent"):
        decode_resource_page({**page, "members": []})
    with pytest.raises(GraphReadError, match="invalid identifier"):
        decode_resource_page({**page, "resources": [{**entry, "resource_id": "not a resource token"}]})


SERVED = {"semantic_resources": decode_resource_page, "semantic_traversal": decode_traversal_page,
          "semantic_lens": decode_lens_result, "semantic_element_catalog": decode_catalog_metadata}


def test_the_served_replies_decode_to_their_records():
    listing = decode_resource_page(served_read("semantic_resources"))
    assert [(row.resource_id, row.asset_id, row.planes) for row in listing.resources] == [
        ("resource:equipment:a", "asset:a", ("physical",)), ("resource:equipment:b", "asset:b", ("physical",))]
    assert (listing.completeness, listing.not_included) == (
        "partial", (("asset:omitted", "source_unavailable"),))
    lens = decode_lens_result(served_read("semantic_lens"))
    assert [(row.resource.resource_id, row.depth) for row in lens.resources] == [
        ("resource:equipment:a", 0), ("resource:equipment:b", 0)]
    assert lens.lens == LENS and lens.next_page is None
    walk = decode_traversal_page(served_read("semantic_traversal"))
    assert [(row.entry.resource_id, row.depth) for row in walk.resources] == [
        ("resource:site", 0), ("resource:grid", 1)]
    edge, = walk.relations
    assert (edge.from_resource, edge.to_resource) == ("resource:site", "resource:grid")
    assert decode_catalog_metadata(served_read("semantic_element_catalog")).lens_depths == {LENS: 8}


def test_the_complete_served_catalog_decodes_every_entry_plane_and_lens():
    reply = graph_field({"semantic_element_catalog": recorded_reply("semantic_element_catalog")},
                        "semantic_element_catalog")
    assert (len(reply["entries"]), len(reply["planes"]), len(reply["lenses"])) == (2086, 6, 10)
    catalog = decode_catalog_metadata(reply)
    assert catalog.digest == reply["digest"]
    assert catalog.lens_depths == {lens["ID"]: lens["MaxDepth"] for lens in reply["lenses"]}
    facts = [entry for entry in reply["entries"] if entry["ElementKind"] == "fact"]
    assert len(catalog.facts) == len(facts) == 1277
    assert len(catalog.field_metadata) == len(reply["field_metadata"]) == 1277
    soc = catalog.fact("helianthus.pack.storage", "1.1.0", "storage.state.soc")
    declared = catalog.field_metadata[soc.definition]
    assert declared.unit.definition.element_id == "unit.ratio"
    assert (declared.minimum.value, declared.maximum.value) == (0, 1)


@pytest.mark.parametrize("name, lens_id, elements", [
    ("semantic_lens_composition", LENS, ["storage.status.operating", "storage.temperature.pack"]),
    ("semantic_lens_energy", "lens.energy_flow", [
        "storage.capacity.charge", "storage.capacity.discharge", "storage.pack.current", "storage.pack.voltage",
        "storage.state.soc"]),
])
def test_a_served_lens_with_facts_and_a_service_decodes(name, lens_id, elements):
    lens = combine_lens_pages([decode_lens_result(
        graph_field({"semantic_lens": recorded_reply(name)}, "semantic_lens"))])
    pack, = lens.resources
    assert (lens.lens, pack.resource.kind) == (lens_id, "resource.battery_pack")
    assert [fact.element_id for fact in lens.facts] == elements
    assert all(fact.readable and fact.subject == pack.resource.resource_id for fact in lens.facts)
    service, = lens.services
    assert service["resource"] == pack.resource.resource_id


@pytest.mark.parametrize("resource_id", [None, 1, "not a resource token"])
def test_a_served_service_with_a_malformed_resource_is_a_decode_error(resource_id):
    reply = json.loads(recorded_reply("semantic_lens_composition"))
    reply["services"][0]["resource"] = resource_id
    with pytest.raises(GraphReadError, match="ResourceID"):
        decode_lens_result(reply)


def test_a_repeated_fact_is_a_decode_error_on_one_page_and_across_pages():
    """Fields varied: the page of the copy, its qualifier order, and its observing asset."""
    first = {**fact("resource:equipment:a"), "asset_id": "asset:a"}
    copy = deepcopy(first)
    copy["key"]["dimensions"].reverse()
    lens = served_read("semantic_lens")
    for withheld in (None, {}):
        with pytest.raises(GraphReadError, match="duplicate fact"):
            decode_lens_result({**lens, "facts": [first, copy]}, withheld)
    page = decode_lens_result({**lens, "facts": [first], "next_page": "page-1"})
    last = decode_lens_result({**lens, "resources": lens["resources"][:1], "facts": [copy]})
    page = replace(page, resources=page.resources[1:])
    with pytest.raises(GraphReadError, match="duplicate fact"):
        combine_lens_pages([page, last])
    observed = {**first, "asset_id": "asset:b"}
    assert len(decode_lens_result({**lens, "facts": [first, observed]}).facts) == 2


@pytest.mark.parametrize("field", list(SERVED))
def test_an_unknown_or_missing_member_of_a_served_reply_is_a_decode_error(field):
    reply = served_read(field)
    with pytest.raises(GraphReadError, match="unknown member"):
        SERVED[field]({**reply, "future_member": 1})
    for member in {"catalog", "digest"} & reply.keys():
        with pytest.raises(GraphReadError, match="missing member"):
            SERVED[field]({key: value for key, value in reply.items() if key != member})


@pytest.mark.parametrize("field, collection", [
    ("semantic_resources", "resources"), ("semantic_lens", "resources"),
    ("semantic_traversal", "resources"), ("semantic_element_catalog", "lenses")])
def test_a_duplicate_record_of_a_served_reply_is_a_decode_error(field, collection):
    reply = served_read(field)
    reply[collection].append(deepcopy(reply[collection][0]))
    with pytest.raises(GraphReadError):
        SERVED[field](reply)


def test_a_broken_reference_is_a_decode_error():
    """Fields varied: the home asset of a resource and a relation, the subject of a fact."""
    for collection in ("resources", "relations"):
        reply = served_read("semantic_traversal")
        reply[collection][0]["asset_id"] = "asset:elsewhere"
        with pytest.raises(GraphReadError):
            decode_traversal_page(reply)
    lens = served_read("semantic_lens")
    lens["facts"] = [{**fact("resource:equipment:a"), "asset_id": "asset:a"}]
    assert combine_lens_pages([decode_lens_result(lens)]).facts[0].subject == "resource:equipment:a"
    lens["facts"] = [{**fact("resource:elsewhere"), "asset_id": "asset:a"}]
    with pytest.raises(GraphReadError, match="fact subject absent"):
        combine_lens_pages([decode_lens_result(lens)])


def test_a_lens_without_roots_is_a_valid_empty_result():
    reply = {**served_read("semantic_lens"), "resources": [], "entry_status": "no_lens_root"}
    result = decode_lens_result(reply)
    assert (result.resources, result.entry_status) == ((), "no_lens_root")


class PagedClient:
    """Serve one reply split into a page per resource."""

    def __init__(self, field, collection="resources", repeat=False):
        self.field, self.collection, self.repeat = field, collection, repeat
        self.requests = []

    async def execute(self, _query, variables):
        self.requests.append(variables)
        reply = served_read(self.field)
        rows = reply[self.collection]
        index = int(variables.get("page_token", "page-0").removeprefix("page-"))
        reply[self.collection] = rows[index:index + 1]
        if index + 1 < len(rows):
            reply["next_page"] = "page-1"
        elif self.repeat:
            reply["next_page"] = "page-1"
        return {self.field: json.dumps(reply)}


ROOTS = {"kind": "lens_roots", "lens": LENS}


@pytest.mark.parametrize("field, read, expected", [
    ("semantic_resources", lambda client: fetch_resources(client), ["resource:equipment:a", "resource:equipment:b"]),
    ("semantic_lens", lambda client: fetch_lens(client, LENS, ROOTS, "both", 2),
     ["resource:equipment:a", "resource:equipment:b"]),
])
def test_every_page_is_read_at_the_cut_of_the_first_page(field, read, expected):
    client = PagedClient(field)
    result = asyncio.run(read(client))
    found = [getattr(row, "resource", row).resource_id for row in result.resources]
    assert found == expected
    first, second = client.requests
    assert first["page_size"] == second["page_size"] == PAGE_SIZE
    assert "page_token" not in first and "cut_id" not in first
    assert second["page_token"] == "page-1"
    cut = served_read(field)
    assert second["cut_id"] == cut.get("cut", cut)["cut_id"]


def test_a_repeated_page_token_ends_the_read():
    with pytest.raises(GraphReadError):
        asyncio.run(fetch_resources(PagedClient("semantic_resources", repeat=True)))


@pytest.mark.parametrize("member", ["cut_id", "completeness"])
def test_pages_of_different_cuts_are_not_joined(member):
    first, second = served_read("semantic_lens"), served_read("semantic_lens")
    first["resources"], second["resources"] = first["resources"][:1], second["resources"][1:]
    first["next_page"] = "page-1"
    second["cut"][member] = {"cut_id": DIGEST, "completeness": "complete"}[member]
    if member == "completeness":
        del second["cut"]["not_included"]
    with pytest.raises(GraphReadError):
        combine_lens_pages([decode_lens_result(first), decode_lens_result(second)])


def test_a_traversal_sends_its_selection_and_a_rooted_lens_the_catalog_depth():
    class Client:
        async def execute(self, _query, variables):
            self.variables = variables
            return {self.field: json.dumps(served_read(self.field))}

    client = Client()
    client.field = "semantic_traversal"
    entry = {"kind": "resource", "resource": "resource:site"}
    asyncio.run(fetch_traversal(client, entry, "outgoing", 1, planes=["energy"]))
    assert client.variables == {"entry": entry, "direction": "outgoing", "depth": 1,
                                "planes": ["energy"], "page_size": PAGE_SIZE}
    client.field = "semantic_lens"
    catalog = decode_catalog_metadata(served_read("semantic_element_catalog"))
    asyncio.run(fetch_rooted_lens(client, catalog, LENS, "cut:one"))
    assert client.variables == {"lens": LENS, "entry": ROOTS, "direction": "both", "depth": 8,
                                "cut_id": "cut:one", "page_size": PAGE_SIZE}
    with pytest.raises(GraphReadError, match="not a served lens"):
        asyncio.run(fetch_rooted_lens(client, catalog, "lens.other", "cut:one"))


_CATALOG_PLANE = {"ID": "energy", "Question": "Where does energy flow?",
                  "Admission": {"Arm": "accepted_pack", "Evidence": ["fixture"], "ResearchReport": ""}}


@pytest.mark.parametrize("part, path, wrong", [
    ("lenses", ("RootKinds",), False), ("lenses", ("RootKinds",), [False]), ("lenses", ("Question",), 1),
    ("lenses", ("Planes",), "physical"), ("lenses", ("Relations",), [{}]), ("lenses", ("MaxDepth",), True),
    ("planes", ("Question",), None), ("planes", ("Admission", "Evidence"), [1]), ("planes", ("ID",), 1),
    ("entries", ("Tracking",), None), ("entries", ("Reason",), False), ("entries", ("Planes",), {}),
    ("entries", ("Admission", "Arm"), []), ("entries", ("ElementKind",), 1), ("entries", ("Event",), False),
    ("entries", ("Fact", "Aggregation"), 1), ("entries", ("Fact", "Qualifiers"), [1]),
    ("entries", ("Fact", "SignReference"), {"NativeConvention": 1, "Relation": None}),
    ("entries", ("Fact", "Subject", "Kind"), 1),
])
def test_a_wrong_type_anywhere_in_the_catalog_is_a_decode_error(part, path, wrong):
    """Fields varied: members of a lens, a plane and an element, at every depth."""
    from test_ha_class_map import catalog_entry

    reply = {**served_read("semantic_element_catalog"), "planes": [deepcopy(_CATALOG_PLANE)],
             "entries": [catalog_entry("pv.energy.generated")]}
    assert decode_catalog_metadata(deepcopy(reply)).lens_depths == {LENS: 8}
    target = reply[part][0] = deepcopy(reply[part][0])
    for member in path[:-1]:
        target = target[member]
    target[path[-1]] = wrong
    with pytest.raises(GraphReadError):
        decode_catalog_metadata(reply)


def test_only_a_read_that_collects_withheld_facts_accepts_a_malformed_one():
    lens = served_read("semantic_lens")
    good = {**fact("resource:equipment:a"), "asset_id": "asset:a"}
    bad = deepcopy(good)
    del bad["key"]["dimensions"][1]["value"]["quantity"]["unit"]
    lens["facts"] = [good, bad]
    with pytest.raises(GraphReadError, match="missing member"):
        decode_lens_result(lens)
    withheld = {}
    assert len(decode_lens_result(lens, withheld).facts) == 1
    assert list(withheld) == ["pv.ac.current"]
    # A reading that does not decode keeps the identity of its fact.
    bad = {**deepcopy(good), "evaluation": [{"freshness": 1}]}
    lens["facts"] = [bad]
    kept, = decode_lens_result(lens, {}).facts
    assert (kept.element_id, kept.subject, kept.readable) == ("pv.ac.current", "resource:equipment:a", False)
