"""Offline resource identity contracts for the HA consumer."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext

import pytest

from custom_components.helianthus.resource_identity import (
    resource_device_identifier,
    resource_entity_unique_id,
)


def text_qualifier(qualifier_id, text):
    return {"id": qualifier_id, "value": {"kind": "text", "text": text}}


def test_identity_escapes_all_opaque_parts():
    qualifier = text_qualifier("dimension|phase", "phase|%ć")
    assert resource_entity_unique_id("entry|%ć", "resource|inverter", "fact%power", [qualifier]) == (
        "entry%7C%25%C4%87|resource%7Cinverter|fact%25power|dimension%7Cphase|"
        "%7B%22kind%22%3A%22text%22%2C%22text%22%3A%22phase%7C%25%C4%87%22%7D"
    )
    assert resource_device_identifier("entry|%ć", "resource|inverter") == (
        "helianthus", "resource|entry%7C%25%C4%87|resource%7Cinverter"
    )
    assert resource_entity_unique_id("a|b", "c", "power") != resource_entity_unique_id("a", "b|c", "power")
    assert resource_device_identifier("a|b", "c") != resource_device_identifier("a", "b|c")
    assert resource_entity_unique_id("e", "r|", "power") != resource_entity_unique_id("e", "r%7C", "power")


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ({"kind": "text", "text": ""}, {"kind": "text", "text": "0"}),
        ({"kind": "boolean", "boolean": False}, {"kind": "boolean", "boolean": True}),
        ({"kind": "boolean", "boolean": False}, {"kind": "quantity", "quantity": {"number": Decimal(0), "unit": "unit.ratio"}}),
        ({"kind": "quantity", "quantity": {"number": Decimal(0), "unit": "unit.watt"}},
         {"kind": "quantity", "quantity": {"number": Decimal(0), "unit": "unit.volt"}}),
        ({"kind": "quantity", "quantity": {"number": Decimal("12.345678901234567891"), "unit": "unit.watt"}},
         {"kind": "quantity", "quantity": {"number": Decimal("12.345678901234567892"), "unit": "unit.watt"}}),
        ({"kind": "symbol", "symbol": {"namespace": "mode", "token": "off", "known": False}},
         {"kind": "symbol", "symbol": {"namespace": "mode", "token": "off", "known": True}}),
    ],
)
def test_complete_typed_qualifier_contributes_to_identity(left, right):
    with localcontext() as ctx:
        ctx.prec = 3
        assert resource_entity_unique_id("entry", "inverter", "power", [{"id": "q", "value": left}]) != (
            resource_entity_unique_id("entry", "inverter", "power", [{"id": "q", "value": right}])
        )


def test_order_of_qualifiers_and_record_members_does_not_change_identity():
    left = [
        {"id": "dimension|z", "value": {"kind": "symbol", "symbol": {"token": "on", "namespace": "mode", "known": True}}},
        text_qualifier("dimension|a", "phase A"),
    ]
    right = [
        text_qualifier("dimension|a", "phase A"),
        {"value": {"symbol": {"namespace": "mode", "token": "on", "known": True}, "kind": "symbol"}, "id": "dimension|z"},
    ]
    assert resource_entity_unique_id("entry", "inverter", "power", left) == (
        resource_entity_unique_id("entry", "inverter", "power", iter(right))
    )


@dataclass(frozen=True)
class Lifecycle:
    resource_id: str
    pack_version: str
    anchor: str
    serial: str

    def identities(self):
        return (
            resource_entity_unique_id(
                "entry", self.resource_id, "pv.ac.active_power",
                (text_qualifier("pv.dimension.phase", "phase:a"),),
            ),
            resource_device_identifier("entry", self.resource_id),
        )


def test_two_independent_lifecycles_keep_identity_until_resource_replacement():
    first = Lifecycle("resource:inverter", "1.0.0", "anchor:initial", "serial:initial")
    second = Lifecycle("resource:inverter", "1.1.0", "anchor:superseding", "serial:changed")
    replacement = Lifecycle("resource:replacement", "1.1.0", "anchor:superseding", "serial:changed")
    assert first.identities() == second.identities()
    assert all(original != replaced for original, replaced in zip(second.identities(), replacement.identities()))


def test_entry_resource_element_and_component_qualifier_have_distinct_keys():
    actual = {
        resource_entity_unique_id("entry", "resource:inverter", "pv.ac.active_power", ()),
        resource_entity_unique_id("other-entry", "resource:inverter", "pv.ac.active_power", ()),
        resource_entity_unique_id("entry", "resource:other-inverter", "pv.ac.active_power", ()),
        resource_entity_unique_id("entry", "resource:inverter", "pv.ac.frequency", ()),
        resource_entity_unique_id(
            "entry", "resource:inverter", "pv.ac.active_power", (text_qualifier("pv.dimension.phase", "phase:a"),),
        ),
        resource_entity_unique_id(
            "entry", "resource:inverter", "pv.ac.active_power", (text_qualifier("pv.dimension.phase", "phase:b"),),
        ),
        resource_entity_unique_id(
            "entry", "resource:inverter", "pv.ac.active_power", (text_qualifier("pv.dimension.input", "phase:a"),),
        ),
    }
    assert len(actual) == 7
    assert resource_device_identifier("entry", "resource:inverter") != (
        resource_device_identifier("entry", "resource:other-inverter")
    )
    assert resource_device_identifier("entry", "resource:inverter") != (
        resource_device_identifier("other-entry", "resource:inverter")
    )
