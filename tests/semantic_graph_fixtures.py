"""Synthetic graph reads that place shared snapshot records on resources."""

from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path

from custom_components.helianthus.graph_read import (
    CATALOG_QUERY, LENS_QUERY, RESOURCE_QUERY,
)

LENS = "lens.equipment_composition"
COMPONENTS = {
    "input": "resource.dc_input", "phase": "resource.phase", "cell": "resource.battery_cell",
    "interface": "resource.storage_interface", "connector": "resource.connector", "evse": "resource.evse",
}
OTHERS = {
    "inverter": "resource.inverter", "system": "resource.pv_system", "pack": "resource.battery_pack",
    "grid_connection": "resource.grid_connection", "meter": "resource.meter", "site": "resource.site",
    "circuit": "resource.electrical_circuit", "session": "resource.charging_session",
}
EQUIPMENT = {"resource.inverter", "resource.battery_pack", "resource.meter", "resource.equipment"}
LENSES = ({"ID": LENS, "Question": "Which equipment contains which?", "Planes": ["physical"],
           "RootKinds": ["resource.equipment"], "Relations": [], "MaxDepth": 8},)
# This lens reaches every listed resource and carries every fact of the records.
FACT_LENS = "lens.energy_flow"
ALL_LENSES = (*LENSES, {**LENSES[0], "ID": FACT_LENS, "Planes": ["energy"], "MaxDepth": 0})
PACK = {"id": "helianthus.pack.infrastructure", "version": "1.0.0"}


def digest(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode()).hexdigest()


def served_read(field: str) -> dict:
    """Return the gateway's served reply to one graph field, with its placeholders filled in."""
    path = Path(__file__).parent / "fixtures" / "gateway_semantic_graph_reads.json"
    row, = [read for read in json.loads(path.read_text(encoding="utf-8"))["reads"] if read["field"] == field]

    def fill(value):
        if isinstance(value, dict):
            return {key: fill(member) for key, member in value.items()}
        if isinstance(value, list):
            return [fill(member) for member in value]
        if value in ("$catalog_entries", "$catalog_planes"):
            return []
        if value == "$catalog_lenses":
            return list(LENSES)
        if isinstance(value, str) and value.startswith("$"):
            return "snapshot:" + value[1:] if value.startswith("$snapshot") else digest(value)
        return value

    return fill(row["data"])


def recorded_reply(name: str) -> str:
    """Return one canonical record text that the gateway's GraphQL resolvers served.

    ``semantic_element_catalog`` is the complete catalog without its
    admission evidence. The two lenses were
    read over the snapshot of ``gateway_m2m_storage_si.json``:
    ``semantic_lens_composition`` from its own roots and
    ``semantic_lens_energy`` from the battery pack.
    """
    raw = Path(__file__).parent / "fixtures" / f"gateway_{name}.json"
    if raw.exists():
        return raw.read_text(encoding="utf-8")
    return gzip.decompress(raw.with_suffix(".json.gz").read_bytes()).decode("utf-8")


def equipment_of(asset_id: str) -> str:
    return "resource:equipment:" + asset_id.removeprefix("asset:")


def _evidence() -> dict:
    return {"owner": "helianthus.example", "kind": "evidence.synthetic", "digest": digest("evidence"),
            "contract": "helianthus.example.evidence/v1", "access": "public", "redaction": "none"}


def _resource(resource_id: str, kind: str, anchor_class: str, parent: str | None = None) -> dict:
    anchor = {"class": anchor_class, "basis": "operator_slot", "slot": resource_id, "evidence": [_evidence()]}
    if parent is not None:
        anchor["parent"] = parent
    return {"resource_id": resource_id, "kind": kind, "anchor": anchor, "state": "current", "revision": "1",
            "origin": {"origin_id": "origin:synthetic", "kind": "operator", "evidence": [_evidence()]}}


def _contains(asset_id: str, parent: str, child: str) -> dict:
    return {"asset_id": asset_id, "from": parent, "to": child, "state": "qualified", "coherence": "coherent",
            "in_plane": True, "core_type": "contains", "orientation": "as_core",
            "definition": {"id": "infrastructure.relation.synthetic", "version": "1.0.0",
                           "owner": {"kind": "pack", "pack": PACK}}}


def _subjects(records: list[dict]) -> dict[str, tuple[str, str]]:
    """Return every dimension text with the resource kind of its dimension and its asset."""
    found: dict[str, tuple[str, str]] = {}
    for record in records:
        for fact in () if record.get("snapshot") is None else record["snapshot"]["facts"]:
            for dimension in fact["key"]["dimensions"]:
                name, text = dimension["id"].rsplit(".", 1)[-1], dimension["value"]["text"]
                if text and name in COMPONENTS | OTHERS:
                    found.setdefault(text, ((COMPONENTS | OTHERS)[name], record["asset_id"]))
    return found


def _canonical(value):
    """Leave out the null members, as the canonical encoder does."""
    if isinstance(value, dict):
        return {key: _canonical(member) for key, member in value.items() if member is not None}
    return [_canonical(member) for member in value] if isinstance(value, list) else value


def _lens_facts(record: dict, listed: dict) -> list[dict]:
    """Return the facts of one record as a lens carries them, each on its listed subject."""
    if record.get("snapshot") is None:
        return []
    evaluated = {row["candidate_id"]: row for row in record["evaluation"]["facts"]}
    facts = []
    for fact in record["snapshot"]["facts"]:
        key = fact["key"]
        subject = next((d["value"]["text"] for d in key["dimensions"] if d["value"]["text"] in listed), None)
        if subject is not None:
            pack = {"id": key["pack_id"], "version": key["pack_version"]}
            facts.append(_canonical({
                "asset_id": record["asset_id"], "key": key, "subject": subject, "revision": fact["revision"],
                "definition": {"id": key["fact_id"], "version": "1.0.0", "pack": pack},
                "candidates": fact["candidates"], "conflicts": fact["conflicts"],
                "evaluation": [evaluated[row["candidate_id"]] for row in fact["candidates"]],
                "aggregation": "not_applicable", "direction": "not_applicable"}))
    return facts


class Graph:
    """The four graph documents of one cut over the given snapshot records.

    ``lens_facts`` changes the facts of the fact lens before they are served.
    ``owners`` places a resource as a component of the named equipment, and
    ``functions`` places the named resources as functions. ``unplaced`` names
    listed resources that the composition lens does not reach.
    """

    def __init__(self, records: list[dict], *, not_included=(), field_metadata=None, entries=(), parents=None,
                 lenses=ALL_LENSES, lens_facts=lambda facts: facts, owners=None, functions=(), unplaced=()):
        self.records, self.not_included = records, not_included
        self.field_metadata, self.entries, self.parents = field_metadata, entries, parents or {}
        self.lenses, self.lens_facts = lenses, lens_facts
        self.owners, self.functions = owners or {}, functions
        self.unplaced = unplaced

    @property
    def catalog(self) -> str:
        return digest("catalog" + json.dumps([self.field_metadata, self.entries], sort_keys=True))

    @property
    def cut(self) -> dict:
        ids = [record["asset_id"] for record in self.records]
        snapshots = {record["asset_id"]: (record.get("snapshot") or {}).get("snapshot_id") for record in self.records}
        cut = {"cut_id": digest("cut" + json.dumps(ids)), "completeness": "partial" if self.not_included else "complete",
               "members": [{"asset_id": asset_id, "snapshot_id": snapshots[asset_id] or "snapshot:" + asset_id} for asset_id in ids]}
        if self.not_included:
            cut["not_included"] = [{"asset_id": a, "reason": r} for a, r in self.not_included]
        return cut

    def resources(self) -> dict:
        rows = [{"resource_id": text, "kind": kind, "asset_id": asset_id}
                for text, (kind, asset_id) in _subjects(self.records).items()]
        return {**self.cut, "catalog": self.catalog, "resources": rows}

    def fact_lens(self) -> dict:
        listed = _subjects(self.records)
        rows = [{"resource": _resource(text, kind, "function"), "asset_id": asset_id, "depth": 0}
                for text, (kind, asset_id) in listed.items()]
        facts = [fact for record in self.records for fact in _lens_facts(record, listed)]
        return {"contract": "helianthus.semantic.lens-result/v1", "lens": FACT_LENS, "catalog": self.catalog,
                "cut": self.cut, "entry": {"kind": "lens_roots", "lens": FACT_LENS},
                "resources": rows, "facts": self.lens_facts(facts)}

    def lens(self) -> dict:
        resources, relations = {}, []

        def place(resource_id, kind, asset_id, anchor_class, parent=None):
            resources[resource_id] = {"resource": _resource(resource_id, kind, anchor_class, parent),
                                      "asset_id": asset_id, "depth": 0}

        for text, (kind, asset_id) in _subjects(self.records).items():
            if kind in COMPONENTS.values() or text in self.owners:
                parent = self.owners.get(text) or equipment_of(asset_id)
                place(parent, "resource.equipment", asset_id, "equipment")
                place(text, kind, asset_id, "component", parent)
                relations.append(_contains(asset_id, parent, text))
            elif kind in EQUIPMENT:
                place(text, kind, asset_id, "equipment")
            elif text in self.functions:
                place(text, kind, asset_id, "function")
        for child, (parent, kind, asset_id) in self.parents.items():
            place(parent, kind, asset_id, "equipment")
            relations.append(_contains(asset_id, parent, child))
        for resource_id in self.unplaced:
            resources.pop(resource_id, None)
        relations = [edge for edge in relations if not {edge["from"], edge["to"]} & set(self.unplaced)]
        result = {"contract": "helianthus.semantic.lens-result/v1", "lens": LENS, "catalog": self.catalog,
                  "cut": self.cut, "entry": {"kind": "lens_roots", "lens": LENS},
                  "resources": list(resources.values())}
        if not resources:
            result["entry_status"] = "no_lens_root"
        return {**result, "relations": relations} if relations else result

    def element_catalog(self) -> dict:
        row = {"digest": self.catalog, "status": "accepted", "planes": [], "lenses": list(self.lenses), "entries": list(self.entries)}
        return row if self.field_metadata is None else {**row, "field_metadata": list(self.field_metadata)}

    def answer(self, query: str, variables: dict | None = None) -> dict | None:
        """Return the reply to one graph document, or None for another document."""
        if query == RESOURCE_QUERY:
            return {"semantic_resources": json.dumps(self.resources())}
        if query == LENS_QUERY:
            fact_lens = (variables or {}).get("lens") == FACT_LENS
            return {"semantic_lens": json.dumps(self.fact_lens() if fact_lens else self.lens())}
        if query == CATALOG_QUERY:
            return {"semantic_element_catalog": json.dumps(self.element_catalog())}
        return None
