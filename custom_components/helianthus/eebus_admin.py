"""Typed eeBUS operator-admin v1 client over the eebusreg driver namespace."""

from __future__ import annotations

import base64
import copy
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

CONTRACT = "helianthus.eebus.operator-admin.v1"
MAX_BODY_BYTES = 64 * 1024
# A reply arrives as base64 inside a GraphQL result, and the installation
# listing holds one entry per child of the installation.
_MAX_CALL_RESPONSE_BYTES = 2 * MAX_BODY_BYTES
_MAX_LIST_RESPONSE_BYTES = 1024 * 1024
DRIVER_NAMESPACE = "eebusreg"
DRIVER_INSTANCE = "eebus.primary"
# Without a node the listing starts at the installation root, and without a page
# size it holds every child.
TREE_LIST_QUERY = """query EebusDriverInstance {
  tree_list {
    entries { node { descriptor { ref driver instance } } }
  }
}
"""
DRIVER_CALL_MUTATION = """mutation EebusDriverCall($key: member_key_input!, $input: String) {
  eebusreg_call(key: $key, input: $input) { native error }
}
"""
_BOUNDARY_UNAVAILABLE = "admin_boundary_unavailable"
_MISSING_MEMBER = "dangling_reference"
# The driver's text, not a code, when confirm or cancel names no candidate.
_ABSENT_CANDIDATE = "candidate is absent"
# The driver writes its absent expiry as this time on rows of the other views.
_ABSENT_TIME = "0001-01-01T00:00:00Z"
_VIEWS = frozenset({"status", "trusted", "connected", "discovered", "candidate"})
_SKI = re.compile(r"[0-9a-f]{40}")
_OPAQUE = re.compile(r"[A-Za-z0-9_-]{1,256}")
_DATA_HASH = re.compile(r"sha256:[0-9a-f]{64}")
_RFC3339_UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z")
_UNSET = object()
_READINESS_REASONS = frozenset(
    {
        "CONFIGURATION_INVALID",
        "LOCAL_IDENTITY_UNAVAILABLE",
        "LISTENER_UNAVAILABLE",
        "RUNTIME_FACTORY_UNAVAILABLE",
        "ADMIN_BOUNDARY_UNAVAILABLE",
        "UNKNOWN_STARTUP_FAILURE",
    }
)
_ACTION_OUTCOMES = frozenset(
    {
        "connection_completed",
        "attempt_timeout",
        "disconnected",
        "trust_denied",
        "unknown_state",
        "pin_required",
        "pin_optional",
        "pin_busy",
        "pin_rejected",
        "pin_unavailable",
        "pin_protocol_error",
    }
)
_READ_ERRORS = frozenset({"invalid_request", "admin_boundary_unavailable", "unknown_state"})
_ACTION_ERRORS = _READ_ERRORS | {"state_conflict", "idempotency_conflict"}
_AVAILABILITY_ERRORS = frozenset({"listener_unavailable", "discovery_unavailable"})
_SELECTION_ERRORS = _ACTION_ERRORS | _AVAILABILITY_ERRORS | {
    "identity_mismatch",
    "pairing_closed",
    "observation_stale",
    "candidate_busy",
    "trust_denied",
}
# The codes each operation accepts from the driver.
_ERROR_CODES: dict[str, frozenset[str]] = {
    "status": frozenset({"admin_boundary_unavailable", "unknown_state"}),
    "partners": _READ_ERRORS,
    "spine": frozenset(
        {
            "disconnected",
            "snapshot_expired",
            "admin_boundary_unavailable",
            "spine_topology_unavailable",
        }
    ),
    "open_pairing_window": _ACTION_ERRORS | _AVAILABILITY_ERRORS | {"pairing_closed"},
    "close_pairing_window": _ACTION_ERRORS,
    "select": _SELECTION_ERRORS,
    "connect": _SELECTION_ERRORS
    | {
        "endpoint_scope_unavailable",
        "association_incomplete",
        "attempt_timeout",
        "disconnected",
        "pin_required",
        "pin_optional",
        "pin_busy",
        "pin_rejected",
        "pin_unavailable",
        "pin_protocol_error",
    },
    "confirm": _ACTION_ERRORS
    | {
        "identity_mismatch",
        "candidate_expired",
        "candidate_busy",
        "association_incomplete",
        "persistence_failure",
        "trust_denied",
    },
    "cancel": _ACTION_ERRORS | {"candidate_expired", "candidate_busy"},
    "retry_trusted": _ACTION_ERRORS
    | _AVAILABILITY_ERRORS
    | {
        "snapshot_expired",
        "observation_stale",
        "backoff_active",
        "candidate_busy",
        "terminal_quarantine",
        "association_incomplete",
        "disconnected",
        "trust_denied",
    },
    "untrust": _ACTION_ERRORS
    | {
        "snapshot_expired",
        "terminal_quarantine",
        "persistence_failure",
        "revocation_withdrawal_incomplete",
        "association_incomplete",
    },
}


class EEBusAdminV1Error(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class EEBusAdminV1ProtocolError(EEBusAdminV1Error):
    def __init__(self) -> None:
        super().__init__("invalid_response")


class _MissingMemberError(EEBusAdminV1Error):
    """The tree does not hold the addressed node or method; nothing was called."""

    def __init__(self) -> None:
        super().__init__(_BOUNDARY_UNAVAILABLE)


def _graphql_failure(errors: Any) -> EEBusAdminV1Error:
    """Reduce GraphQL errors to a code; their text stays here."""
    for error in errors if isinstance(errors, list) else ():
        extensions = error.get("extensions") if isinstance(error, dict) else None
        if isinstance(extensions, dict) and extensions.get("code") == _MISSING_MEMBER:
            return _MissingMemberError()
    return EEBusAdminV1Error(_BOUNDARY_UNAVAILABLE)


def _reply_code(reply: Any) -> str | None:
    """Return the code of a refused read envelope or a refused mutation reply."""
    if not isinstance(reply, dict):
        return None
    if set(reply) == {"code"}:
        code = reply["code"]
    else:
        error = reply.get("error")
        if (
            set(reply) != {"contract", "request_id", "state_revision", "data", "error"}
            or reply["contract"] != CONTRACT
            or not _is_opaque(reply["request_id"])
            or not isinstance(error, dict)
            or set(error) != {"code"}
        ):
            return None
        code = error["code"]
    return code if isinstance(code, str) else None


def _refusal_code(operation: str, reply: Any, error: Any) -> str:
    """Return the accepted code of a refused call; anything else fails closed."""
    accepted = _ERROR_CODES[operation]
    code = _reply_code(reply)
    if code in accepted:
        return code
    if reply is None and error == _ABSENT_CANDIDATE and "candidate_expired" in accepted:
        return "candidate_expired"
    return "unknown_state" if "unknown_state" in accepted else _BOUNDARY_UNAVAILABLE


def _decoded_native(native: Any) -> Any:
    """Decode the JSON body a driver method returned; ``None`` when it returned none."""
    if native is None:
        return None
    try:
        body = base64.b64decode(native, validate=True)
        if len(body) > MAX_BODY_BYTES:
            raise EEBusAdminV1ProtocolError()
        return json.loads(body)
    except (TypeError, ValueError):
        raise EEBusAdminV1ProtocolError() from None


def _driver_instance(data: Any) -> tuple[str, str]:
    """Return the name and node of the eeBUS driver instance from the root listing.

    That is ``eebus.primary``, or the only instance of the driver when the host
    names it otherwise. Several others are ambiguous, and none is chosen.
    """
    nodes: dict[str, str] = {}
    try:
        for entry in data["tree_list"]["entries"]:
            descriptor = (entry["node"] or {}).get("descriptor") or {}
            if descriptor.get("driver") == DRIVER_NAMESPACE:
                nodes[descriptor["instance"]] = descriptor["ref"].removeprefix("/")
    except (AttributeError, KeyError, TypeError):
        raise EEBusAdminV1ProtocolError() from None
    if DRIVER_INSTANCE in nodes:
        return DRIVER_INSTANCE, nodes[DRIVER_INSTANCE]
    if len(nodes) != 1:
        raise EEBusAdminV1Error(_BOUNDARY_UNAVAILABLE)
    return next(iter(nodes.items()))


async def _read_bounded(content: Any, limit: int) -> bytes:
    raw = bytearray()
    while chunk := await content.read(limit + 1 - len(raw)):
        raw += chunk
        if len(raw) > limit:
            raise EEBusAdminV1ProtocolError()
    return bytes(raw)


@dataclass(frozen=True)
class HAAdminEnvelopeV1:
    request_id: str
    state_revision: int
    data: dict[str, Any]


@dataclass
class ActiveCandidateResponse:
    remote_ski: str | None

    @classmethod
    def from_envelope(cls, envelope: HAAdminEnvelopeV1) -> "ActiveCandidateResponse":
        partners = envelope.data.get("partners")
        if not isinstance(partners, list) or len(partners) != 1:
            raise EEBusAdminV1ProtocolError()
        ski = partners[0].get("remote_ski") if isinstance(partners[0], dict) else None
        if not _is_ski(ski):
            raise EEBusAdminV1ProtocolError()
        return cls(ski)

    def clear(self) -> None:
        self.remote_ski = None

    on_visibility_lost = clear
    on_navigation_away = clear
    on_candidate_expired = clear


def validated_graphql_url(value: str) -> str:
    """Return the gateway GraphQL URL; one with user info, a query or a fragment is refused."""
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid GraphQL URL") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username
        or "@" in parsed.netloc
        or parsed.query
        or parsed.fragment
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise ValueError("invalid GraphQL URL")
    return value


def _is_ski(value: Any) -> bool:
    return isinstance(value, str) and _SKI.fullmatch(value) is not None


def _is_opaque(value: Any) -> bool:
    return isinstance(value, str) and _OPAQUE.fullmatch(value) is not None


def valid_action_id(value: Any) -> bool:
    """The contract publishes the action id as one opaque value, compared only for equality."""
    return _is_opaque(value)


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 65535


def _is_state_revision(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 18_446_744_073_709_551_615


def _is_string(value: Any, maximum: int = 256) -> bool:
    return isinstance(value, str) and 0 < len(value) <= maximum


def _is_rfc3339_utc(value: Any) -> bool:
    if not _is_string(value, 128) or _RFC3339_UTC.fullmatch(value) is None:
        return False
    try:
        datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        return False
    return True


def _valid_status(data: dict[str, Any]) -> bool:
    required = {
        "readiness", "status", "pairing_window", "register", "listener", "discovery", "trusted_count",
        "connected_count", "discovered_count", "candidate_count",
    }
    if not required <= set(data) <= required | {"pairing_window_deadline", "degraded_code", "active_action"}:
        return False
    return _valid_readiness(data["readiness"]) and all(_is_string(data[key]) for key in ("status", "pairing_window", "register", "listener", "discovery")) and all(
        _is_count(data[key]) for key in ("trusted_count", "connected_count", "discovered_count", "candidate_count")
    ) and ("degraded_code" not in data or _is_string(data["degraded_code"], 128)) and (
        "pairing_window_deadline" not in data or _is_rfc3339_utc(data["pairing_window_deadline"])
    ) and ("active_action" not in data or _valid_active_action(data["active_action"]))


def _valid_readiness(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    base = {"process_readiness", "eebus_readiness"}
    if not base <= set(value) <= base | {"eebus_degraded_reason"}:
        return False
    if value["process_readiness"] not in {"READY", "NOT_READY"}:
        return False
    readiness = value["eebus_readiness"]
    if readiness == "DEGRADED":
        return value.get("eebus_degraded_reason") in _READINESS_REASONS
    return readiness in {"DISABLED", "STARTING", "READY"} and "eebus_degraded_reason" not in value


def _valid_active_action(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    required = {"action_id", "kind", "state", "retryable", "expiry"}
    if not required <= set(value) <= required | {"outcome"}:
        return False
    if not valid_action_id(value["action_id"]) or value["kind"] != "connect":
        return False
    if value["state"] not in {"pending", "terminal"} or not isinstance(value["retryable"], bool) or not _is_rfc3339_utc(value["expiry"]):
        return False
    if value["state"] == "pending":
        return "outcome" not in value
    return value.get("outcome") in _ACTION_OUTCOMES


def _valid_partner(view: str, row: dict[str, Any]) -> bool:
    common = {"view", "remote_ski", "brand", "device_type", "model", "remote_ship_id", "trust_state", "connection_state", "last_seen", "degraded_reason"}
    required_by_view = {
        "trusted": {"partner_id"},
        "connected": {"partner_id"},
        "discovered": {"observation_id", "observation_revision"},
        "candidate": {"candidate_state", "candidate_expires_at"},
    }
    endpoint_views = {"connected", "discovered"}
    allowed = common | required_by_view.get(view, set()) | ({"endpoint"} if view in endpoint_views else set())
    if view not in required_by_view or not required_by_view[view] <= set(row) <= allowed:
        return False
    if row.get("view") != view or not _is_ski(row.get("remote_ski")):
        return False
    if view in {"trusted", "connected"} and not _is_opaque(row.get("partner_id")):
        return False
    if view == "discovered" and (not _is_opaque(row.get("observation_id")) or not _is_state_revision(row.get("observation_revision"))):
        return False
    if view == "candidate" and (not _is_string(row.get("candidate_state")) or not _is_string(row.get("candidate_expires_at"))):
        return False
    return all(_is_string(value) for key, value in row.items() if key not in {"view", "remote_ski", "observation_revision"})


def _valid_partners(view: str, data: dict[str, Any]) -> bool:
    return set(data) == {"partners"} and isinstance(data["partners"], list) and len(data["partners"]) <= 128 and all(
        isinstance(row, dict) and _valid_partner(view, row) for row in data["partners"]
    )


def _published_data(view: str, data: dict[str, Any]) -> dict[str, Any]:
    """Return a copy without absent expiries and with an unlisted outcome as ``unknown_state``."""
    data = copy.deepcopy(data)
    if view == "status":
        action = data.get("active_action")
        if (
            isinstance(action, dict)
            and action.get("state") == "terminal"
            and _is_string(action.get("outcome"))
            and action["outcome"] not in _ACTION_OUTCOMES
        ):
            action["outcome"] = "unknown_state"
    elif view != "candidate" and isinstance(data.get("partners"), list):
        for row in data["partners"]:
            if isinstance(row, dict) and row.get("candidate_expires_at") == _ABSENT_TIME:
                del row["candidate_expires_at"]
    return data


def parse_ha_admin_envelope(payload: Any, *, expected_view: str) -> HAAdminEnvelopeV1:
    if expected_view not in _VIEWS or not isinstance(payload, dict) or set(payload) != {"contract", "request_id", "state_revision", "data", "error"}:
        raise EEBusAdminV1ProtocolError()
    revision = payload["state_revision"]
    if payload["contract"] != CONTRACT or not _is_opaque(payload["request_id"]) or not _is_state_revision(revision) or payload["error"] is not None or not isinstance(payload["data"], dict):
        raise EEBusAdminV1ProtocolError()
    data = _published_data(expected_view, payload["data"])
    if not ((_valid_status(data) if expected_view == "status" else _valid_partners(expected_view, data))):
        raise EEBusAdminV1ProtocolError()
    return HAAdminEnvelopeV1(payload["request_id"], revision, data)


def _valid_spine_data(data: dict[str, Any]) -> bool:
    required = {"snapshot_id", "snapshot_hash", "parent_node_id", "nodes"}
    if not required <= set(data) <= required | {"next_cursor"} or not _is_opaque(data.get("snapshot_id")) or not isinstance(data.get("snapshot_hash"), str) or _DATA_HASH.fullmatch(data["snapshot_hash"]) is None or not isinstance(data["nodes"], list) or len(data["nodes"]) > 8:
        return False
    if data["parent_node_id"] is not None and not _is_opaque(data["parent_node_id"]):
        return False
    if "next_cursor" in data and not _is_opaque(data["next_cursor"]):
        return False
    allowed_kinds = {"device", "entity", "feature", "use_case_claim", "opaque"}
    return all(isinstance(node, dict) and set(node) == {"node_id", "parent_node_id", "kind", "sort_key", "payload"} and _is_opaque(node["node_id"]) and (node["parent_node_id"] is None or _is_opaque(node["parent_node_id"])) and node["kind"] in allowed_kinds and _is_string(node["sort_key"]) and isinstance(node["payload"], dict) for node in data["nodes"])


def parse_spine_page_envelope(
    payload: Any,
    *,
    expected_snapshot_id: str | None = None,
    expected_parent_node_id: Any = _UNSET,
) -> HAAdminEnvelopeV1:
    if not isinstance(payload, dict) or set(payload) != {"contract", "request_id", "state_revision", "data", "error"}:
        raise EEBusAdminV1ProtocolError()
    if payload["contract"] != CONTRACT or not _is_opaque(payload["request_id"]) or not _is_state_revision(payload["state_revision"]) or payload["error"] is not None or not isinstance(payload["data"], dict) or not _valid_spine_data(payload["data"]):
        raise EEBusAdminV1ProtocolError()
    data = payload["data"]
    if expected_snapshot_id is not None and data["snapshot_id"] != expected_snapshot_id:
        raise EEBusAdminV1ProtocolError()
    if expected_parent_node_id is not _UNSET and data["parent_node_id"] != expected_parent_node_id:
        raise EEBusAdminV1ProtocolError()
    return HAAdminEnvelopeV1(payload["request_id"], payload["state_revision"], copy.deepcopy(data))


@dataclass(frozen=True)
class HAAdminMutationResultV1:
    state_revision: int
    outcome: str
    replayed: bool
    selection_id: str | None = None
    action_id: str | None = None


def _parse_mutation(payload: Any, *, expected_extra: str | None = None) -> HAAdminMutationResultV1:
    """Parse a mutation reply; the driver omits ``replayed`` when it is false."""
    required = {"state_revision", "outcome"} | ({expected_extra} if expected_extra else set())
    if (
        not isinstance(payload, dict)
        or not required <= set(payload) <= required | {"replayed"}
        or not _is_state_revision(payload["state_revision"])
        or not _is_string(payload["outcome"], 128)
        or not isinstance(payload.get("replayed", False), bool)
        or (expected_extra is not None and not _is_opaque(payload[expected_extra]))
    ):
        raise EEBusAdminV1ProtocolError()
    return HAAdminMutationResultV1(
        payload["state_revision"],
        payload["outcome"],
        payload.get("replayed", False),
        payload.get("selection_id"),
        payload.get("action_id"),
    )


class EEBusAdminV1Client:
    """Call the operator methods of the driver instance ``eebus.primary``."""

    def __init__(self, *, session: Any, graphql_url: str) -> None:
        self._session = session
        self._graphql_url = validated_graphql_url(graphql_url)
        self._driver: tuple[str, str] | None = None

    async def _post(self, document: str, variables: dict[str, Any], *, limit: int) -> Any:
        """Send one GraphQL document once and return its ``data``."""
        try:
            async with self._session.post(
                self._graphql_url,
                json={"query": document, "variables": variables},
                headers={"Accept": "application/json"},
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise EEBusAdminV1Error(_BOUNDARY_UNAVAILABLE)
                payload = json.loads(await _read_bounded(response.content, limit))
            if not isinstance(payload, dict):
                raise EEBusAdminV1ProtocolError()
            if payload.get("errors"):
                raise _graphql_failure(payload["errors"])
            return payload.get("data")
        except EEBusAdminV1Error:
            self._driver = None
            raise
        except Exception:
            self._driver = None
            raise EEBusAdminV1Error("invalid_response") from None

    async def _find_driver(self) -> tuple[str, str]:
        """Return the instance's name and node, listed again after any failed request."""
        if self._driver is None:
            self._driver = _driver_instance(
                await self._post(TREE_LIST_QUERY, {}, limit=_MAX_LIST_RESPONSE_BYTES)
            )
        return self._driver

    async def _call(self, method: str, encoded: str) -> Any:
        instance, node = await self._find_driver()
        key = {
            "namespace": DRIVER_NAMESPACE,
            "instance": instance,
            "node": node,
            "local": method,
        }
        return await self._post(
            DRIVER_CALL_MUTATION, {"key": key, "input": encoded}, limit=_MAX_CALL_RESPONSE_BYTES
        )

    async def _request(
        self, operation: str, arguments: dict[str, Any], *, method: str | None = None
    ) -> Any:
        """Call the operation's driver method and return its reply, or raise its code.

        A missing member is refused before the driver is called, so that one
        failure looks the node up again and repeats the identical input. No
        other failure is sent again.
        """
        method = method or operation
        encoded = base64.b64encode(json.dumps(arguments).encode()).decode("ascii")
        try:
            data = await self._call(method, encoded)
        except _MissingMemberError:
            data = await self._call(method, encoded)
        result = data.get("eebusreg_call") if isinstance(data, dict) else None
        if not isinstance(result, dict) or not {"native", "error"} <= set(result):
            raise EEBusAdminV1ProtocolError()
        reply = _decoded_native(result["native"])
        if result["error"] is not None:
            raise EEBusAdminV1Error(_refusal_code(operation, reply, result["error"]))
        return reply

    async def fetch_status(self) -> HAAdminEnvelopeV1:
        return parse_ha_admin_envelope(await self._request("status", {}), expected_view="status")

    async def fetch_partners(self, view: str) -> HAAdminEnvelopeV1:
        if view not in _VIEWS - {"status"}:
            raise ValueError("invalid view")
        return parse_ha_admin_envelope(await self._request("partners", {"view": view}), expected_view=view)

    async def fetch_spine_root(self, partner_id: str) -> HAAdminEnvelopeV1:
        if not _is_opaque(partner_id):
            raise ValueError("invalid partner")
        return parse_spine_page_envelope(
            await self._request("spine", {"partner_id": partner_id, "request": "root"}),
            expected_parent_node_id=None,
        )

    async def fetch_spine_page(self, partner_id: str, *, request: str | None = None, snapshot_id: str | None = None, parent_node_id: str | None = None, cursor: str | None = None) -> HAAdminEnvelopeV1:
        if not _is_opaque(partner_id) or request not in {"children", "continue"} or not _is_opaque(snapshot_id) or not _is_opaque(parent_node_id) or (request == "children" and cursor is not None) or (request == "continue" and not _is_opaque(cursor)):
            raise ValueError("invalid spine request")
        arguments = {
            "partner_id": partner_id,
            "request": request,
            "snapshot_id": snapshot_id,
            "parent_node_id": parent_node_id,
            **({"cursor": cursor} if cursor is not None else {}),
        }
        return parse_spine_page_envelope(
            await self._request("spine", arguments),
            expected_snapshot_id=snapshot_id,
            expected_parent_node_id=parent_node_id,
        )

    @staticmethod
    def _precondition(expected_state_revision: int, idempotency_key: str) -> dict[str, Any]:
        if not _is_state_revision(expected_state_revision) or not _is_string(idempotency_key, 128):
            raise ValueError("invalid mutation precondition")
        return {"expected_state_revision": expected_state_revision, "idempotency_key": idempotency_key}

    async def open_pairing_window(self, *, duration_seconds: int, expected_state_revision: int, idempotency_key: str) -> HAAdminMutationResultV1:
        if not _is_count(duration_seconds) or duration_seconds == 0:
            raise ValueError("invalid duration")
        precondition = self._precondition(expected_state_revision, idempotency_key)
        return _parse_mutation(await self._request("open_pairing_window", {"duration_ns": duration_seconds * 1_000_000_000, **precondition}))

    async def close_pairing_window(self, *, expected_state_revision: int, idempotency_key: str) -> HAAdminMutationResultV1:
        return _parse_mutation(await self._request("close_pairing_window", self._precondition(expected_state_revision, idempotency_key)))

    async def select_observation(self, *, observation_id: str, expected_ski: str, expected_state_revision: int, idempotency_key: str) -> HAAdminMutationResultV1:
        if not _is_opaque(observation_id) or not _is_ski(expected_ski):
            raise ValueError("invalid selection")
        precondition = self._precondition(expected_state_revision, idempotency_key)
        return _parse_mutation(await self._request("select", {"observation_id": observation_id, "ski": expected_ski, **precondition}), expected_extra="selection_id")

    async def connect_selection(self, *, selection_id: str, expected_state_revision: int, idempotency_key: str, pin: str | None = None) -> HAAdminMutationResultV1:
        if not _is_opaque(selection_id):
            raise ValueError("invalid selection")
        if pin is not None and (not isinstance(pin, str) or not 8 <= len(pin) <= 16 or any(character not in "0123456789abcdefABCDEF" for character in pin)):
            raise ValueError("invalid pin")
        arguments = {"selection_id": selection_id, **self._precondition(expected_state_revision, idempotency_key)}
        method = "connect"
        if pin is not None:
            arguments["pin"] = pin
            method = "connect_with_pin"
        try:
            return _parse_mutation(await self._request("connect", arguments, method=method), expected_extra="action_id")
        finally:
            arguments.clear()

    async def confirm_candidate(self, *, expected_ski: str, expected_state_revision: int, idempotency_key: str) -> HAAdminMutationResultV1:
        if not _is_ski(expected_ski):
            raise ValueError("invalid confirmation")
        precondition = self._precondition(expected_state_revision, idempotency_key)
        return _parse_mutation(await self._request("confirm", {"ski": expected_ski, **precondition}))

    async def cancel_candidate(self, *, expected_state_revision: int, idempotency_key: str) -> HAAdminMutationResultV1:
        """Cancel the current candidate; the driver names it by SKI, so it is read first."""
        precondition = self._precondition(expected_state_revision, idempotency_key)
        candidate = await self.fetch_partners("candidate")
        if not candidate.data["partners"]:
            raise EEBusAdminV1Error("candidate_expired")
        ski = ActiveCandidateResponse.from_envelope(candidate).remote_ski
        return _parse_mutation(await self._request("cancel", {"ski": ski, **precondition}))

    async def retry_trusted_partner(self, *, partner_id: str, expected_state_revision: int, idempotency_key: str) -> HAAdminMutationResultV1:
        if not _is_opaque(partner_id):
            raise ValueError("invalid partner")
        precondition = self._precondition(expected_state_revision, idempotency_key)
        return _parse_mutation(await self._request("retry_trusted", {"partner_id": partner_id, **precondition}))

    async def untrust_partner(self, *, partner_id: str, expected_state_revision: int, idempotency_key: str) -> HAAdminMutationResultV1:
        if not _is_opaque(partner_id):
            raise ValueError("invalid partner")
        precondition = self._precondition(expected_state_revision, idempotency_key)
        return _parse_mutation(await self._request("untrust", {"partner_id": partner_id, **precondition}))


class HAAdminProjectionStore:
    def __init__(self) -> None:
        self._data: dict[str, dict[str, Any]] = {}

    def accept(self, view: str, envelope: HAAdminEnvelopeV1) -> bool:
        if view not in _VIEWS or not isinstance(envelope, HAAdminEnvelopeV1):
            raise EEBusAdminV1ProtocolError()
        if view == "candidate":
            return False
        accepted = copy.deepcopy(envelope.data)
        if view == "status" and isinstance(accepted.get("active_action"), dict):
            action = accepted["active_action"]
            accepted["active_action"] = {
                key: action.get(key)
                for key in ("kind", "state", "outcome", "retryable")
            }
        changed = self._data.get(view) != accepted
        if changed:
            self._data[view] = accepted
        return changed

    def data_for(self, view: str) -> dict[str, Any] | None:
        return copy.deepcopy(self._data[view]) if view in self._data else None

    def clear(self) -> None:
        self._data.clear()

    def clear_active_action(self) -> None:
        status = self._data.get("status")
        if status is not None:
            status.pop("active_action", None)
