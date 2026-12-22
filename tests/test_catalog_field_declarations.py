"""Exercise the closed catalog declaration contract with small synthetic results."""

from copy import deepcopy
from decimal import Decimal, localcontext

import pytest

from custom_components.helianthus.graph_read import (
    CatalogBound,
    CatalogSymbol,
    ElementRef,
    GraphReadError,
    decode_catalog_metadata,
)
from custom_components.helianthus.semantic_migration_plan import build_migration_plan
from test_ha_class_map import DIGEST, PACK, catalog, catalog_entry, ref
from test_semantic_migration_plan import fixture


_EVSE = {"id": "helianthus.pack.evse", "version": "1.0.0"}
_DURATION = "evse.coordination.curve.duration"


def _reference(field, *, pack=PACK, version="1.0.0"):
    return {"pack": pack, "id": field, "version": version}


def _declared_quantity(field, unit, *, pack=PACK, inclusive=True, version="1.0.0"):
    return {
        "definition": _reference(field, pack=pack, version=version), "value_kind": "quantity",
        "unit": {"state": "declared", "ref": _reference(unit, pack=pack)},
        "minimum": {"state": "declared", "inclusive": inclusive,
                    "value": {"coefficient": "0", "exponent10": 0}},
        "maximum": {"state": "unbounded"}, "symbols": {"state": "not_applicable"},
    }


def _vocabulary(namespace, tokens):
    return {"state": "declared", "values": [{"namespace": namespace, "token": token} for token in tokens]}


def test_exact_decimals_and_distinct_zero_endpoints_keep_their_states():
    energy = catalog_entry("pv.energy.generated")
    duration = catalog_entry(_DURATION)
    duration["Ref"]["owner"]["pack"] = _EVSE
    declarations = [_declared_quantity(_DURATION, "unit.second", pack=_EVSE, inclusive=False),
                    _declared_quantity("pv.energy.generated", "unit.joule")]
    declarations[1]["maximum"] = {"state": "declared", "inclusive": True,
                                  "value": {"coefficient": "36", "exponent10": 17}}
    with localcontext() as context:
        context.prec = 1
        decoded = catalog(energy, duration, field_metadata=declarations)
    energy_ref = ElementRef("pv.energy.generated", "1.0.0", "pack", PACK["id"], PACK["version"])
    duration_ref = ElementRef(_DURATION, "1.0.0", "pack", _EVSE["id"], _EVSE["version"])
    pv, evse = decoded.field_metadata[energy_ref], decoded.field_metadata[duration_ref]
    assert pv.minimum == CatalogBound("declared", Decimal("0"), True)
    assert evse.minimum == CatalogBound("declared", Decimal("0"), False)
    assert pv.maximum == CatalogBound("declared", Decimal("3600000000000000000"), True)
    assert evse.maximum == CatalogBound("unbounded")
    assert evse.symbols.state == "not_applicable"
    assert evse.unit.definition == ElementRef("unit.second", "1.0.0", "pack", _EVSE["id"], _EVSE["version"])


def test_known_graph_vocabulary_does_not_replace_an_unknown_declaration():
    namespace = "pv.status.operating"
    entry = catalog_entry(namespace, value_kind="symbol", symbols=[namespace + ".idle", namespace + ".standby"])
    declaration = {
        "definition": _reference(namespace), "value_kind": "symbol", "unit": {"state": "not_applicable"},
        "minimum": {"state": "not_applicable"}, "maximum": {"state": "not_applicable"},
        "symbols": {"state": "unknown"},
    }
    unknown = catalog(entry, field_metadata=[declaration])
    fact = unknown.fact(PACK["id"], PACK["version"], namespace)
    assert fact.symbols == (namespace + ".idle", namespace + ".standby")
    assert unknown.field_metadata[fact.definition].symbols.state == "unknown"
    assert unknown.field_metadata[fact.definition].symbols.values == ()
    declaration["symbols"] = _vocabulary(namespace, ["idle", "standby"])
    known = catalog(entry, field_metadata=[declaration])
    assert known.field_metadata[fact.definition].symbols.values == (
        CatalogSymbol(namespace, "idle"), CatalogSymbol(namespace, "standby"),
    )
    declaration["symbols"] = _vocabulary(namespace, ["generating", "idle"])
    with pytest.raises(GraphReadError, match="conflicting fact symbols"):
        catalog(entry, field_metadata=[declaration])


def test_operations_join_exact_parameter_references_with_distinct_bound_states():
    primary, parameter = "pv.limit.active_power", "pv.limit.active_power_ratio"
    operation = catalog_entry("pv.operation.set_active_power_limit", operation={
        "Argument": ref(primary), "Capability": ref("pv.capability.set_active_power_limit"),
        "EffectRule": ref("pv.effect.set_active_power_limit"), "Parameters": [ref(parameter)], "Release": None,
    })
    declaration = _declared_quantity(parameter, "unit.ratio")
    declaration["minimum"] = {"state": "unknown"}
    decoded = catalog(catalog_entry(primary), catalog_entry(parameter), operation, field_metadata=[declaration])
    param = decoded.fact(PACK["id"], PACK["version"], parameter).definition
    assert param in decoded.operation_arguments
    assert decoded.field_metadata[param].minimum == CatalogBound("unknown")
    assert decoded.field_metadata[param].maximum == CatalogBound("unbounded")
    assert decoded.field_metadata[param].unit.definition.element_id == "unit.ratio"


def test_versioned_declarations_remain_exact_and_old_fact_key_is_ambiguous():
    data = fixture()
    field = data["requests"][0]["key"]["fact_id"]
    dimension = ref("pv.dimension.phase")
    first = catalog_entry(field)
    first["Fact"]["Subject"]["Dimension"] = dimension
    second = deepcopy(first)
    second["Ref"]["version"] = "1.1.0"
    declarations = [_declared_quantity(field, "unit.volt"), _declared_quantity(field, "unit.volt", version="1.1.0")]
    declarations[1]["minimum"] = {"state": "unknown"}
    decoded = catalog(first, second, field_metadata=declarations)
    assert {item.definition.version: item.minimum.state for item in decoded.field_metadata.values()} == {
        "1.0.0": "declared", "1.1.0": "unknown",
    }
    assert decoded.fact(PACK["id"], PACK["version"], field) is None
    assert not build_migration_plan(**data, catalog=decoded)["proposed"]


@pytest.mark.parametrize(("member", "value", "error"), [
    ("minimum", {"state": "declared", "value": {"coefficient": "0", "exponent10": 0}}, "missing member"),
    ("minimum", {"state": "declared", "value": {"coefficient": "0", "exponent10": 0}, "inclusive": 0}, "invalid boolean"),
    ("minimum", {"state": "declared", "value": {"coefficient": "10", "exponent10": 0}, "inclusive": True}, "invalid decimal"),
    ("maximum", {"state": "unbounded", "inclusive": False}, "unknown member"),
    ("maximum", {"state": "not_applicable"}, "invalid enum"),
    ("unit", {"state": "unknown", "ref": _reference("unit.joule")}, "unknown member"),
    ("symbols", {"state": "unknown"}, "invalid enum"),
    ("definition", _reference("pv.energy.generated", version="1.0.1"), "unreferenced definition"),
    ("value_kind", "extent", "invalid enum"),
])
def test_invalid_declaration_members_fail_closed(member, value, error):
    energy = catalog_entry("pv.energy.generated")
    declaration = _declared_quantity("pv.energy.generated", "unit.joule")
    declaration[member] = value
    with pytest.raises(GraphReadError, match=error):
        catalog(energy, field_metadata=[declaration])


def test_duplicate_or_unsorted_metadata_is_an_error_and_absent_metadata_declares_nothing():
    first, second = "pv.ac.current", "pv.ac.voltage"
    entries = [catalog_entry(first), catalog_entry(second)]
    declarations = [_declared_quantity(first, "unit.ampere"), _declared_quantity(second, "unit.volt")]
    for invalid in (declarations[::-1], [declarations[0], declarations[0]]):
        with pytest.raises(GraphReadError, match="field metadata: duplicate or out of order"):
            catalog(*entries, field_metadata=invalid)
    undeclared = decode_catalog_metadata(
        {"digest": DIGEST, "status": "accepted", "entries": entries, "lenses": [], "planes": []})
    assert len(undeclared.facts) == 2 and not undeclared.field_metadata


@pytest.mark.parametrize("tokens", [("standby", "idle"), ("idle", "idle")])
def test_declared_symbols_must_be_sorted_unique_pairs(tokens):
    fact = "pv.status.operating"
    entry = catalog_entry(fact, value_kind="symbol")
    declaration = {
        "definition": _reference(fact), "value_kind": "symbol", "unit": {"state": "not_applicable"},
        "minimum": {"state": "not_applicable"}, "maximum": {"state": "not_applicable"},
        "symbols": _vocabulary(fact, tokens),
    }
    with pytest.raises(GraphReadError, match="symbols: duplicate or out of order"):
        catalog(entry, field_metadata=[declaration])
