"""One bad PV or storage reading leaves sibling sensors available."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from decimal import Decimal
import logging
import sys
from unittest.mock import AsyncMock, Mock

import pytest

from test_sensor import sensor_platform

from custom_components import helianthus
from custom_components.helianthus import pv_m2m, sensor_setup, storage_m2m
from entry_setup_harness import config_entry, install_harness, install_module, run
from test_pv_m2m import _Response
from test_pv_unknown_zero import _pv_payload
from test_storage_m2m import _payload as storage_payload

PV_ASSET = "pv-asset-01"
STORAGE_ASSET = "asset:synthetic-storage"
ENDPOINT = "https://gateway.example.test/graphql/m2m/v1"


def _storage_payload():
    return storage_payload(asset_ref=STORAGE_ASSET)


def _candidate(payload, index=0):
    current = next(iter(payload["data"].values()))
    return current["snapshot"]["facts"][index]["candidates"][0]


def _responses(payload, fault):
    bad = deepcopy(payload)
    candidate = _candidate(bad)
    if fault == "wrong-unit":
        candidate["value"]["quantity"]["unit"] = "unit.incompatible"
    elif fault == "missing-value":
        del candidate["value"]
    else:
        candidate["value"]["quantity"]["number"]["coefficient"] = "invalid-reading"

    bad_with_zero_peer = deepcopy(bad)
    _candidate(bad_with_zero_peer, 1)["value"]["quantity"]["number"]["coefficient"] = (
        "0"
    )
    zero = deepcopy(payload)
    _candidate(zero)["value"]["quantity"]["number"]["coefficient"] = "0"
    return [_Response(body) for body in (bad, payload, bad_with_zero_peer, zero)]


def _setup_entry(monkeypatch, fault):
    harness = install_harness(monkeypatch)
    options = {}
    sessions = []
    for family, module, coordinator_class, asset, payload in (
        ("pv", pv_m2m, pv_m2m.HelianthusPVM2MCoordinator, PV_ASSET, _pv_payload()),
        (
            "storage",
            storage_m2m,
            storage_m2m.HelianthusStorageM2MCoordinator,
            STORAGE_ASSET,
            _storage_payload(),
        ),
    ):
        monkeypatch.setitem(sys.modules, module.__name__, module)
        monkeypatch.setattr(helianthus, f"{family}_m2m", module)
        monkeypatch.setattr(
            coordinator_class,
            "async_config_entry_first_refresh",
            coordinator_class._async_update_data,
            raising=False,
        )
        monkeypatch.setattr(
            coordinator_class, "async_add_listener", Mock(), raising=False
        )
        monkeypatch.setattr(module, f"async_build_{family}_ssl_context", AsyncMock())
        options.update(
            {
                f"{family}_m2m_enabled": True,
                f"{family}_m2m_asset_ref": asset,
                f"{family}_m2m_endpoint": ENDPOINT,
                f"{family}_m2m_ca_cert_file": "/config/synthetic/ca.pem",
            }
        )
        session = Mock()
        session.post.side_effect = _responses(payload, fault)
        sessions.append(session)

    install_module(
        monkeypatch,
        "aiohttp",
        ClientSession=Mock(side_effect=sessions),
        TCPConnector=Mock(),
        DummyCookieJar=Mock(),
        ClientTimeout=Mock(),
    )
    entry = config_entry("synthetic-entry", options=options)
    setup = harness.build(entry)
    sensors = []

    async def forward_platforms(entry, platforms):
        assert "sensor" in platforms
        await sensor_setup.async_setup_entry(setup.hass, entry, sensors.extend)

    setup.hass.config_entries.async_forward_entry_setups.side_effect = forward_platforms
    assert run(setup, entry) is True
    return entry.runtime_data.services, sensors


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("wrong-unit", " unit"),
        ("missing-value", "missing "),
        ("invalid-number", " value"),
    ],
)
def test_bad_value_isolated_during_entry_setup_and_updates(
    monkeypatch, caplog, fault, reason
):
    with caplog.at_level(logging.WARNING):
        services, sensors = _setup_entry(monkeypatch, fault)

    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name in {pv_m2m.__name__, storage_m2m.__name__}
    ]
    assert len(warnings) == 2
    for private_value in (
        PV_ASSET,
        STORAGE_ASSET,
        ENDPOINT,
        "unit.incompatible",
        "invalid-reading",
    ):
        assert all(private_value not in message for message in warnings)

    for (
        coordinator,
        sensor,
        fact_id,
        peer_id,
        reading,
        peer_reading,
        unit,
        state_class,
    ) in (
        (
            services.pv_m2m_coordinator,
            sensor_platform.HelianthusPVM2MSensor,
            "pv.energy.active_export_total",
            "pv.ac.power.active",
            Decimal("123450"),
            Decimal("7312.5"),
            "Wh",
            "total_increasing",
        ),
        (
            services.storage_m2m_coordinator,
            sensor_platform.HelianthusStorageM2MSensor,
            "storage.state.soc",
            "storage.pack.voltage",
            Decimal("7.5"),
            Decimal("52"),
            "%",
            "measurement",
        ),
    ):
        first = coordinator.data
        by_id = {
            entity._descriptor.fact_id: entity
            for entity in sensors
            if isinstance(entity, sensor)
        }
        target, peer = by_id[fact_id], by_id[peer_id]
        initial_ids = (target._attr_unique_id, peer._attr_unique_id)
        assert any(fact_id in message and reason in message for message in warnings)
        assert first.source_available and first.error is None
        assert not target.available and target.native_value is None
        assert target._attr_native_unit_of_measurement == unit
        assert target._attr_state_class == state_class
        assert peer.available and peer.native_value == peer_reading

        recovered = asyncio.run(coordinator._async_update_data())
        assert recovered.descriptors == first.descriptors
        assert target.available and target.native_value == reading
        assert peer.available and peer.native_value == peer_reading

        degraded = asyncio.run(coordinator._async_update_data())
        assert degraded.descriptors == first.descriptors
        assert degraded.source_available and degraded.error is None
        assert not target.available and target.native_value is None
        assert peer.available and peer.native_value == Decimal(0)

        valid_zero = asyncio.run(coordinator._async_update_data())
        assert valid_zero.descriptors == first.descriptors
        assert target.available and target.native_value == Decimal(0)
        assert peer.available and peer.native_value == peer_reading
        assert (target._attr_unique_id, peer._attr_unique_id) == initial_ids


@pytest.mark.parametrize(
    ("reader", "error", "payload_factory", "asset_ref"),
    [
        (pv_m2m, pv_m2m.PVM2MProtocolError, _pv_payload, PV_ASSET),
        (
            storage_m2m,
            storage_m2m.StorageM2MProtocolError,
            _storage_payload,
            STORAGE_ASSET,
        ),
    ],
    ids=["pv", "storage"],
)
@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("envelope", "success envelope"),
        ("structure", "invalid snapshot fact 0"),
        ("evaluation-id", "invalid evaluated fact"),
        ("evaluation-revision", "invalid evaluated fact"),
        ("projection-count", "invalid projection accounting"),
    ],
)
def test_invalid_reading_does_not_mask_document_errors(
    reader,
    error,
    payload_factory,
    asset_ref,
    fault,
    reason,
):
    payload = payload_factory()
    current = next(iter(payload["data"].values()))
    candidate = _candidate(payload)
    del candidate["value"]
    if fault == "envelope":
        payload["extra"] = True
    elif fault == "structure":
        candidate["evidence"] = {}
    elif fault == "evaluation-id":
        current["evaluation"]["facts"][0]["candidate_id"] = "candidate:unknown"
    elif fault == "evaluation-revision":
        current["evaluation"]["facts"][0]["candidate_revision"] = "2"
    else:
        current["projection"]["dispositions"].pop()

    with pytest.raises(error, match=reason):
        reader.parse_m2m_response(payload, expected_asset_ref=asset_ref)


def test_bad_value_does_not_skip_pv_energy_projection_accounting():
    payload = _pv_payload()
    current = payload["data"]["semantic_pv_current"]
    del _candidate(payload)["value"]
    energy, = [row for row in current["projection"]["dispositions"]
               if row["item_id"].endswith("energy_lifetime")]
    del energy["reason"]
    with pytest.raises(
        pv_m2m.PVM2MProtocolError, match="counter continuity projection loss"
    ):
        pv_m2m.parse_m2m_response(payload, expected_asset_ref=PV_ASSET)


def test_malformed_storage_symbol_isolated_from_quantity_readings():
    payload = _storage_payload()
    _candidate(payload, -1)["value"]["symbol"]["token"] = []
    snapshot = storage_m2m.parse_m2m_response(payload, expected_asset_ref=STORAGE_ASSET)
    readings = {fact.fact_id: fact for fact in snapshot.facts}
    symbol = readings["storage.status.operating"]
    assert symbol.availability == "UNAVAILABLE" and symbol.value is None
    assert readings["storage.state.soc"].value == Decimal("7.5")
