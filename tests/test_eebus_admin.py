"""RED contract tests for the credential-free eeBUS AdminV1 HA client."""

from __future__ import annotations

import asyncio
import importlib
import inspect
from typing import Any

import pytest

from test_eebus_driver_namespace import Gateway, client_for


CONTRACT = "helianthus.eebus.operator-admin.v1"
SKI = "0123456789abcdef0123456789abcdef01234567"
PARTNER_ID = "p-" + "a" * 32
DATA_HASH = "sha256:" + "a" * 64


def _admin() -> Any:
    return importlib.import_module("custom_components.helianthus.eebus_admin")


def _envelope(data: dict[str, Any], revision: int = 7) -> dict[str, Any]:
    return {"contract": CONTRACT, "request_id": "request-opaque", "state_revision": revision, "data": data, "error": None}


def _error_envelope(code: str) -> dict[str, Any]:
    return {"contract": CONTRACT, "request_id": "request-opaque", "state_revision": 0, "data": None, "error": {"code": code}}


def _status() -> dict[str, Any]:
    return {
        "readiness": {
            "process_readiness": "READY",
            "eebus_readiness": "READY",
        },
        "status": "ready",
        "pairing_window": "closed",
        "register": "ready",
        "listener": "ready",
        "discovery": "ready",
        "trusted_count": 0,
        "connected_count": 0,
        "discovered_count": 0,
        "candidate_count": 0,
    }


def _gateway(*answers: Any) -> Gateway:
    """Answer the calls in order; a plain reply is a successful one."""
    queue = [answer if isinstance(answer, tuple) else (answer, None) for answer in answers]
    return Gateway(lambda _local, _sent: queue.pop(0))


def test_client_has_no_eebus_credential_or_reauth_source() -> None:
    source = inspect_source = __import__("inspect").getsource(_admin())
    assert "credential" not in source.lower()
    assert "authorization" not in source.lower()
    assert "reauth" not in source.lower()
    assert "password" not in source.lower()
    assert inspect_source  # keep this an explicit source-boundary assertion


def test_read_client_uses_closed_views_and_sends_nothing_for_another_view() -> None:
    gateway = _gateway(_envelope(_status()), *[_envelope({"partners": []}) for _ in range(4)])
    client = client_for(gateway)

    assert asyncio.run(client.fetch_status()).data == _status()
    for view in ("trusted", "connected", "discovered", "candidate"):
        assert asyncio.run(client.fetch_partners(view)).data == {"partners": []}
    for view in ("status", "raw", "spine", "anything"):
        with pytest.raises(ValueError):
            asyncio.run(client.fetch_partners(view))

    assert gateway.calls == [
        ("status", {}),
        *(("partners", {"view": view}) for view in ("trusted", "connected", "discovered", "candidate")),
    ]


@pytest.mark.parametrize("url", (
    "ftp://gateway.example.test/graphql",
    "https:///graphql",
    "https://user:word@gateway.example.test/graphql",
    "https://gateway.example.test/graphql?a=b",
    "https://gateway.example.test/graphql#a",
    "https://gateway.example.test:0/graphql",
))
def test_client_refuses_a_graphql_url_with_user_info_or_extra_parts(url: str) -> None:
    with pytest.raises(ValueError):
        _admin().EEBusAdminV1Client(session=object(), graphql_url=url)


def test_state_revision_envelope_and_all_five_closed_read_schemas_are_strict() -> None:
    admin = _admin()
    assert admin.parse_ha_admin_envelope(_envelope(_status()), expected_view="status").state_revision == 7
    rows = {
        "trusted": {"partner_id": PARTNER_ID, "view": "trusted", "remote_ski": SKI, "trust_state": "durably_trusted", "connection_state": "connected"},
        "connected": {"partner_id": PARTNER_ID, "view": "connected", "remote_ski": SKI, "trust_state": "durably_trusted", "connection_state": "connected"},
        "discovered": {"observation_id": "o-" + "b" * 32, "view": "discovered", "remote_ski": SKI, "observation_revision": 3, "connection_state": "discovered"},
        "candidate": {"view": "candidate", "remote_ski": SKI, "candidate_state": "tls_bound", "candidate_expires_at": "2026-08-15T12:00:00Z", "connection_state": "connected"},
    }
    for view, row in rows.items():
        assert admin.parse_ha_admin_envelope(_envelope({"partners": [row]}), expected_view=view).data == {"partners": [row]}
    for view in ("connected", "discovered"):
        row = {**rows[view], "endpoint": "192.0.2.44:4712"}
        assert admin.parse_ha_admin_envelope(_envelope({"partners": [row]}), expected_view=view).data == {"partners": [row]}
    invalid = [
        {"contract": CONTRACT, "projection_revision": 7, "data": _status(), "error": None},
        {**_envelope(_status()), "unexpected": True},
        _envelope({**_status(), "candidate_ref": "store-token"}),
        _envelope({"partners": [{**rows["trusted"], "endpoint": "192.0.2.1:4712"}]}),
        _envelope({"partners": [{**rows["connected"], "endpoint": "x" * 257}]}),
        _envelope({"partners": [{**rows["candidate"], "endpoint": "192.0.2.1:4712"}]}),
        _envelope({"partners": [{**rows["candidate"], "remote_ski": SKI.upper()}]}),
        _envelope({"partners": [{**rows["trusted"], "candidate_expires_at": "2026-08-15T12:00:00Z"}]}),
    ]
    for payload in invalid:
        with pytest.raises(admin.EEBusAdminV1ProtocolError):
            admin.parse_ha_admin_envelope(payload, expected_view="status" if payload["data"] == _status() else "trusted")


@pytest.mark.parametrize("revision", (65_536, 18_446_744_073_709_551_615))
def test_state_revision_is_a_nonzero_uint64_while_status_counts_remain_uint16(revision: int) -> None:
    admin = _admin()
    payload = _envelope(_status(), revision)
    assert admin.parse_ha_admin_envelope(payload, expected_view="status").state_revision == revision
    for invalid_revision in (0, True, -1, 18_446_744_073_709_551_616):
        with pytest.raises(admin.EEBusAdminV1ProtocolError):
            admin.parse_ha_admin_envelope(_envelope(_status(), invalid_revision), expected_view="status")
    for invalid_count in (-1, True, 65_536):
        invalid_status = {**_status(), "trusted_count": invalid_count}
        with pytest.raises(admin.EEBusAdminV1ProtocolError):
            admin.parse_ha_admin_envelope(_envelope(invalid_status), expected_view="status")


def test_status_pairing_window_deadline_is_optional_bounded_rfc3339_scalar_and_never_enters_lkg_as_a_container() -> None:
    admin = _admin()
    store = admin.HAAdminProjectionStore()
    baseline = admin.parse_ha_admin_envelope(_envelope(_status()), expected_view="status")
    assert store.accept("status", baseline) is True
    valid = {**_status(), "pairing_window_deadline": "2026-08-15T12:00:00Z"}
    assert admin.parse_ha_admin_envelope(_envelope(valid), expected_view="status").data == valid

    for deadline in (
        {},
        {"remote_ski": SKI},
        [],
        1,
        True,
        "",
        "x" * 129,
        "2026-08-15 12:00:00Z",
    ):
        with pytest.raises(admin.EEBusAdminV1ProtocolError):
            admin.parse_ha_admin_envelope(
                _envelope({**_status(), "pairing_window_deadline": deadline}), expected_view="status"
            )
        retained = store.data_for("status")
        assert retained == _status()
        assert retained["readiness"] == {
            "process_readiness": "READY",
            "eebus_readiness": "READY",
        }
        assert "active_action" not in retained
        assert SKI not in repr(retained)


def test_status_readiness_and_identity_free_active_action_are_closed_and_bounded() -> None:
    admin = _admin()
    action_id = "a" * 64
    active = {
        "action_id": action_id,
        "kind": "connect",
        "state": "terminal",
        "outcome": "pin_required",
        "retryable": True,
        "expiry": "2026-08-15T12:00:00Z",
    }
    status = {**_status(), "active_action": active}
    envelope = admin.parse_ha_admin_envelope(_envelope(status), expected_view="status")
    assert envelope.data == status
    store = admin.HAAdminProjectionStore()
    assert store.accept("status", envelope) is True
    assert store.data_for("status")["active_action"] == {
        "kind": "connect",
        "state": "terminal",
        "outcome": "pin_required",
        "retryable": True,
    }
    assert action_id not in repr(store.data_for("status"))
    store.clear_active_action()
    assert "active_action" not in store.data_for("status")

    invalid_statuses = (
        {**status, "readiness": {"process_readiness": "ok", "eebus_readiness": "READY"}},
        {**status, "readiness": {"process_readiness": "READY", "eebus_readiness": "DEGRADED"}},
        {**status, "readiness": {"process_readiness": "READY", "eebus_readiness": "READY", "eebus_degraded_reason": "LISTENER_UNAVAILABLE"}},
        {**status, "active_action": {**active, "action_id": "not an opaque id"}},
        {**status, "active_action": {**active, "remote_ski": SKI}},
        {**status, "active_action": {**active, "state": "pending", "outcome": "pin_required"}},
        {**status, "active_action": {**active, "outcome": ""}},
    )
    for invalid in invalid_statuses:
        with pytest.raises(admin.EEBusAdminV1ProtocolError):
            admin.parse_ha_admin_envelope(_envelope(invalid), expected_view="status")

    # The contract publishes an opaque action id and maps an unknown outcome to
    # unknown_state; the unlisted text itself is not kept.
    unlisted = {**active, "action_id": "opaque-id", "outcome": "raw_peer_failure"}
    parsed = admin.parse_ha_admin_envelope(
        _envelope({**status, "active_action": unlisted}), expected_view="status"
    )
    assert parsed.data["active_action"] == {**unlisted, "outcome": "unknown_state"}
    assert unlisted["outcome"] == "raw_peer_failure"

    degraded = {
        **_status(),
        "readiness": {
            "process_readiness": "READY",
            "eebus_readiness": "DEGRADED",
            "eebus_degraded_reason": "LISTENER_UNAVAILABLE",
        },
    }
    assert admin.parse_ha_admin_envelope(_envelope(degraded), expected_view="status").data == degraded


@pytest.mark.parametrize("observation_revision", (65_536, 18_446_744_073_709_551_615))
def test_discovered_observation_revision_is_nonzero_uint64_and_select_uses_its_opaque_id(
    observation_revision: int,
) -> None:
    admin = _admin()
    row = {
        "observation_id": "o-" + "b" * 32,
        "view": "discovered",
        "remote_ski": SKI,
        "observation_revision": observation_revision,
        "connection_state": "discovered",
    }
    discovered = admin.parse_ha_admin_envelope(
        _envelope({"partners": [row]}, revision=17), expected_view="discovered"
    )
    assert discovered.state_revision == 17
    gateway = _gateway({"state_revision": 18, "outcome": "accepted", "selection_id": "selection-opaque"})
    client = client_for(gateway)
    result = asyncio.run(
        client.select_observation(
            observation_id=discovered.data["partners"][0]["observation_id"],
            expected_ski=SKI,
            expected_state_revision=discovered.state_revision,
            idempotency_key="select-idempotency",
        )
    )
    assert result.state_revision == 18
    assert gateway.calls == [("select", {
        "observation_id": row["observation_id"], "ski": SKI,
        "expected_state_revision": 17, "idempotency_key": "select-idempotency",
    })]

    for invalid_revision in (0, True, -1, 18_446_744_073_709_551_616):
        with pytest.raises(admin.EEBusAdminV1ProtocolError):
            admin.parse_ha_admin_envelope(
                _envelope({"partners": [{**row, "observation_revision": invalid_revision}]}, revision=17),
                expected_view="discovered",
            )
    with pytest.raises(admin.EEBusAdminV1ProtocolError):
        admin.parse_ha_admin_envelope(
            _envelope({**_status(), "discovered_count": 65_536}, revision=17), expected_view="status"
        )


def test_candidate_identity_is_active_response_only_not_storeable_or_entity_safe() -> None:
    admin = _admin()
    candidate = {"view": "candidate", "remote_ski": SKI, "candidate_state": "tls_bound", "candidate_expires_at": "2026-08-15T12:00:00Z", "connection_state": "connected"}
    envelope = admin.parse_ha_admin_envelope(_envelope({"partners": [candidate]}), expected_view="candidate")
    store = admin.HAAdminProjectionStore()
    assert store.accept("candidate", envelope) is False
    assert store.data_for("candidate") is None
    active = admin.ActiveCandidateResponse.from_envelope(envelope)
    assert active.remote_ski == SKI
    for method in ("clear", "on_visibility_lost", "on_navigation_away", "on_candidate_expired"):
        getattr(active, method)()
        assert active.remote_ski is None


def test_spine_page_has_fixed_closed_query_shapes_and_bounded_lossless_nodes() -> None:
    node = {"node_id": "n1", "parent_node_id": None, "kind": "device", "sort_key": "device|1", "payload": {"ski": SKI, "address": "d1", "type": "device"}}
    gateway = _gateway(_envelope({"snapshot_id": "s-opaque", "snapshot_hash": DATA_HASH, "parent_node_id": None, "nodes": [node]}))
    client = client_for(gateway)
    page = asyncio.run(client.fetch_spine_root(PARTNER_ID))
    assert page.data["nodes"] == [node]
    assert gateway.calls == [("spine", {"partner_id": PARTNER_ID, "request": "root"})]
    for kwargs in ({"cursor": "caller-page-size"}, {"request": "anything"}):
        with pytest.raises(ValueError):
            asyncio.run(client.fetch_spine_page(PARTNER_ID, **kwargs))


def test_spine_snapshot_hash_is_exact_eebusreg_sha256_datahash() -> None:
    admin = _admin()
    valid = {"snapshot_id": "s-opaque", "snapshot_hash": DATA_HASH, "parent_node_id": None, "nodes": []}
    assert admin.parse_spine_page_envelope(_envelope(valid)).data == valid
    for invalid_hash in ("a" * 64, "sha256:" + "A" * 64, "sha512:" + "a" * 64, "sha256:" + "a" * 63):
        with pytest.raises(admin.EEBusAdminV1ProtocolError):
            admin.parse_spine_page_envelope(_envelope({**valid, "snapshot_hash": invalid_hash}))


def test_spine_responses_bind_to_the_request_shape_before_any_storage() -> None:
    admin = _admin()
    root = {"snapshot_id": "snapshot-opaque", "snapshot_hash": DATA_HASH, "parent_node_id": None, "nodes": []}
    child = {**root, "parent_node_id": "node-parent"}
    for method, arguments, response in (
        ("fetch_spine_root", (PARTNER_ID,), child),
        ("fetch_spine_page", (PARTNER_ID,), {**child, "parent_node_id": "wrong-parent"}),
        ("fetch_spine_page", (PARTNER_ID,), {**child, "parent_node_id": None}),
    ):
        client = client_for(_gateway(_envelope(response)))
        with pytest.raises(admin.EEBusAdminV1Error) as captured:
            if method == "fetch_spine_root":
                asyncio.run(client.fetch_spine_root(*arguments))
            elif response["parent_node_id"] == "wrong-parent":
                asyncio.run(client.fetch_spine_page(*arguments, request="children", snapshot_id="snapshot-opaque", parent_node_id="node-parent"))
            else:
                asyncio.run(client.fetch_spine_page(*arguments, request="continue", snapshot_id="snapshot-opaque", parent_node_id="node-parent", cursor="cursor-opaque"))
        assert captured.value.code == "invalid_response"
    with pytest.raises(ValueError):
        asyncio.run(client_for(_gateway()).fetch_spine_page(PARTNER_ID, request="root", snapshot_id="snapshot-opaque", parent_node_id="node-parent"))


def test_projection_store_refuses_a_raw_spine_page() -> None:
    admin = _admin()
    with pytest.raises(admin.EEBusAdminV1ProtocolError):
        admin.HAAdminProjectionStore().accept("raw_spine", _envelope({"raw": "forbidden"}))


_PRECONDITION = {"expected_state_revision": 7, "idempotency_key": "key"}
_OPERATIONS: dict[str, tuple[str, dict[str, Any]]] = {
    "status": ("fetch_status", {}),
    "partners": ("fetch_partners", {"view": "trusted"}),
    "spine": ("fetch_spine_root", {"partner_id": PARTNER_ID}),
    "open_pairing_window": ("open_pairing_window", {"duration_seconds": 60, **_PRECONDITION}),
    "close_pairing_window": ("close_pairing_window", _PRECONDITION),
    "select": ("select_observation", {"observation_id": "o-opaque", "expected_ski": SKI, **_PRECONDITION}),
    "connect": ("connect_selection", {"selection_id": "s-opaque", **_PRECONDITION}),
    "confirm": ("confirm_candidate", {"expected_ski": SKI, **_PRECONDITION}),
    "cancel": ("cancel_candidate", _PRECONDITION),
    "retry_trusted": ("retry_trusted_partner", {"partner_id": PARTNER_ID, **_PRECONDITION}),
    "untrust": ("untrust_partner", {"partner_id": PARTNER_ID, **_PRECONDITION}),
}
_CANDIDATE = {"view": "candidate", "remote_ski": SKI, "candidate_state": "tls_bound", "candidate_expires_at": "2026-08-15T12:00:00Z"}


def _refused(operation: str, reply: Any, error: str) -> str:
    """Return the code one operation raises when its driver method is refused."""
    name, arguments = _OPERATIONS[operation]
    before = [_envelope({"partners": [_CANDIDATE]})] if operation == "cancel" else []
    gateway = _gateway(*before, (reply, error))
    with pytest.raises(_admin().EEBusAdminV1Error) as captured:
        asyncio.run(getattr(client_for(gateway), name)(**arguments))
    assert gateway.calls[-1][0] == operation and len(gateway.calls) == len(before) + 1
    assert str(captured.value) == captured.value.code
    return captured.value.code


@pytest.mark.parametrize(
    ("operation", "code", "expected"),
    (
        ("spine", "disconnected", "disconnected"),
        ("spine", "snapshot_expired", "snapshot_expired"),
        ("spine", "spine_topology_unavailable", "spine_topology_unavailable"),
        ("spine", "admin_boundary_unavailable", "admin_boundary_unavailable"),
        ("spine", "raw_remote_ski_leak", "admin_boundary_unavailable"),
        ("status", "snapshot_expired", "unknown_state"),
        ("partners", "invalid_request", "invalid_request"),
        ("open_pairing_window", "pairing_closed", "pairing_closed"),
        ("close_pairing_window", "pairing_closed", "unknown_state"),
        ("select", "observation_stale", "observation_stale"),
        ("select", "candidate_busy", "candidate_busy"),
        ("select", "trust_denied", "trust_denied"),
        ("connect", "pin_required", "pin_required"),
        ("connect", "candidate_busy", "candidate_busy"),
        ("connect", "listener_unavailable", "listener_unavailable"),
        ("confirm", "identity_mismatch", "identity_mismatch"),
        ("confirm", "pin_required", "unknown_state"),
        ("cancel", "candidate_expired", "candidate_expired"),
        ("retry_trusted", "backoff_active", "backoff_active"),
        ("retry_trusted", "observation_stale", "observation_stale"),
        ("retry_trusted", "discovery_unavailable", "discovery_unavailable"),
        ("retry_trusted", "listener_unavailable", "listener_unavailable"),
        ("retry_trusted", "candidate_busy", "candidate_busy"),
        ("retry_trusted", "trust_denied", "trust_denied"),
        ("untrust", "revocation_withdrawal_incomplete", "revocation_withdrawal_incomplete"),
        ("untrust", "remote_ski_leak", "unknown_state"),
    ),
)
def test_every_operation_accepts_only_its_closed_error_codes(
    operation: str, code: str, expected: str
) -> None:
    read = operation in {"status", "partners", "spine"}
    reply = _error_envelope(code) if read else {"code": code}
    assert _refused(operation, reply, code) == expected


@pytest.mark.parametrize("operation", ("confirm", "cancel"))
def test_absent_candidate_text_is_an_expired_candidate(operation: str) -> None:
    assert _refused(operation, None, "candidate is absent") == "candidate_expired"
    assert _refused(operation, None, "another driver text") == "unknown_state"
    assert _refused("untrust", None, "candidate is absent") == "unknown_state"


def test_cancel_without_a_candidate_is_expired_and_sends_no_mutation() -> None:
    gateway = _gateway(_envelope({"partners": []}))
    with pytest.raises(_admin().EEBusAdminV1Error, match="^candidate_expired$"):
        asyncio.run(client_for(gateway).cancel_candidate(**_PRECONDITION))
    assert gateway.calls == [("partners", {"view": "candidate"})]


def test_no_operation_takes_a_caller_supplied_route() -> None:
    client = client_for(_gateway())
    for name, _arguments in _OPERATIONS.values():
        assert not {"route", "endpoint", "url", "path"} & set(inspect.signature(getattr(client, name)).parameters)


@pytest.mark.parametrize("change", (
    {"state_revision": 0},
    {"state_revision": True},
    {"outcome": ""},
    {"replayed": "false"},
    {"unexpected": 1},
    {"selection_id": "s-opaque"},
    {"action_id": "not opaque!"},
))
def test_mutation_reply_is_a_closed_object(change: dict[str, Any]) -> None:
    reply = {"state_revision": 8, "outcome": "connection_started", "action_id": "b" * 64, **change}
    with pytest.raises(_admin().EEBusAdminV1ProtocolError):
        asyncio.run(client_for(_gateway(reply)).connect_selection(selection_id="s-opaque", **_PRECONDITION))


def test_connect_accepts_only_exact_optional_pin_and_returns_the_action_id() -> None:
    action_id = "b" * 64
    reply = {"state_revision": 8, "outcome": "connection_started", "action_id": action_id}
    gateway = _gateway(reply, {**reply, "replayed": True})
    client = client_for(gateway)
    first = asyncio.run(client.connect_selection(selection_id="s-opaque", pin="A1b2C3d4", **_PRECONDITION))
    replay = asyncio.run(client.connect_selection(selection_id="s-opaque", **_PRECONDITION))
    assert (first.action_id, first.replayed) == (action_id, False)
    assert (replay.action_id, replay.replayed) == (action_id, True)
    assert gateway.calls == [
        ("connect_with_pin", {"selection_id": "s-opaque", "pin": "A1b2C3d4", **_PRECONDITION}),
        ("connect", {"selection_id": "s-opaque", **_PRECONDITION}),
    ]

    for invalid in ("", "1234567", "12345678901234567", " 12345678", "abcdefgh", "Ａ1234567"):
        with pytest.raises(ValueError):
            asyncio.run(client.connect_selection(selection_id="s-opaque", pin=invalid, **_PRECONDITION))
    assert len(gateway.calls) == 2
