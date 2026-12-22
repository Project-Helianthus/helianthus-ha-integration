"""Synthetic graph reads that place shared snapshot records on resources."""

from __future__ import annotations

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


class Graph:
    """The four graph documents of one cut over the given snapshot records."""

    def __init__(self, records: list[dict], *, not_included=(), field_metadata=None, entries=(), parents=None,
                 lenses=LENSES):
        self.records, self.not_included = records, not_included
        self.field_metadata, self.entries, self.parents = field_metadata, entries, parents or {}
        self.lenses = lenses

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

    def lens(self) -> dict:
        resources, relations = {}, []

        def place(resource_id, kind, asset_id, anchor_class, parent=None):
            resources[resource_id] = {"resource": _resource(resource_id, kind, anchor_class, parent),
                                      "asset_id": asset_id, "depth": 0}

        for text, (kind, asset_id) in _subjects(self.records).items():
            if kind in COMPONENTS.values():
                parent = equipment_of(asset_id)
                place(parent, "resource.equipment", asset_id, "equipment")
                place(text, kind, asset_id, "component", parent)
                relations.append(_contains(asset_id, parent, text))
            elif kind in EQUIPMENT:
                place(text, kind, asset_id, "equipment")
        for child, (parent, kind, asset_id) in self.parents.items():
            place(parent, kind, asset_id, "equipment")
            relations.append(_contains(asset_id, parent, child))
        result = {"contract": "helianthus.semantic.lens-result/v1", "lens": LENS, "catalog": self.catalog,
                  "cut": self.cut, "entry": {"kind": "lens_roots", "lens": LENS},
                  "resources": list(resources.values())}
        if not resources:
            result["entry_status"] = "no_lens_root"
        return {**result, "relations": relations} if relations else result

    def element_catalog(self) -> dict:
        row = {"digest": self.catalog, "status": "accepted", "planes": [], "lenses": list(self.lenses), "entries": list(self.entries)}
        return row if self.field_metadata is None else {**row, "field_metadata": list(self.field_metadata)}

    def answer(self, query: str) -> dict | None:
        """Return the reply to one graph document, or None for another document."""
        if query == RESOURCE_QUERY:
            return {"semantic_resources": json.dumps(self.resources())}
        if query == LENS_QUERY:
            return {"semantic_lens": json.dumps(self.lens())}
        if query == CATALOG_QUERY:
            return {"semantic_element_catalog": json.dumps(self.element_catalog())}
        return None
