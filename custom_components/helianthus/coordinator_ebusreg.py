"""The gateway's ebusreg namespace: the query view, method calls and event streams.

A read selects fields of the driver's query view. A write or a service operation calls
a method of the driver instance. A live update is an event of one of its streams. A
method or a stream is addressed by the member key that ``tree_list`` returns; input,
results and events are base64 text of JSON.
"""

from __future__ import annotations

import base64
from copy import deepcopy
import json
from typing import Any

from .graphql import GraphQLClientError, GraphQLResponseError

EBUS_NAMESPACE = "ebusreg"
EBUS_INSTANCE = "primary"
EBUS_VIEW = "ebusreg_view_ebusreg_query"

QUERY_EBUS_INSTANCES = """
query EbusInstances {
  tree_list {
    entries {
      node {
        descriptor {
          ref
          namespace
          instance
        }
      }
    }
  }
}
"""

QUERY_EBUS_MEMBERS = """
query EbusMembers($node: String) {
  tree_list(node: $node) {
    entries {
      method {
        descriptor {
          withdrawn
          key {
            namespace
            instance
            node
            local
          }
        }
      }
      stream {
        descriptor {
          withdrawn
          key {
            namespace
            instance
            node
            local
          }
        }
      }
    }
  }
}
"""

# The view answers an empty text or null where a field has no value. These are the
# values that the coordinators and entities read in that case, per view root.
_EMPTY_FIELDS: dict[str, dict[str, Any]] = {
    "adapter_hardware_info": {"jumper_flags": []},
    "circuits": dict.fromkeys(("circuit_state", "circuit_room_temperature_influence_mode")),
    "dhw": dict.fromkeys((
        "dhw_special_function_mode",
        "dhw_operating_mode",
        "preset",
        "dhw_holiday_start_date",
        "dhw_holiday_end_date",
    )),
    "fm5_interpretation": {"degraded_reason": None},
    "radio_devices": {"device_model": None},
    "schedules": {"programs": [], "days": []},
    "zones": {
        **dict.fromkeys((
            "hvac_action",
            "zone_special_function_mode",
            "operating_mode",
            "preset",
            "circuit_type",
            "quick_veto_expiry",
            "zone_holiday_start_date",
            "zone_holiday_end_date",
            "zone_holiday_start_clock_time",
            "zone_holiday_end_clock_time",
        )),
        "allowed_modes": ["off", "auto", "heat"],
    },
}
_LIST_ROOTS = frozenset({"circuits", "cylinders", "radio_devices", "zones"})


def view_root_value(root: str, value: Any) -> Any:
    """Return one view root with the values its readers expect for empty fields."""
    if root == "fm5_interpretation" and isinstance(value, dict) and not value.get("mode"):
        return None
    return _with_empty_fields(value, _EMPTY_FIELDS.get(root, {}))


def _with_empty_fields(value: Any, empty: dict[str, Any]) -> Any:
    if isinstance(value, list):
        return [_with_empty_fields(item, empty) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        name: deepcopy(empty[name])
        if name in empty and item in (None, "", [])
        else _with_empty_fields(item, empty)
        for name, item in value.items()
    }


def lift_ebus_view(payload: Any) -> Any:
    """Return a response with the roots of the query view beside the gateway's own roots."""
    if not isinstance(payload, dict):
        return payload
    lifted: dict[str, Any] = {}
    for name, value in payload.items():
        if name != EBUS_VIEW:
            lifted[name] = value
            continue
        for root, item in value.items() if isinstance(value, dict) else ():
            missing_list = item is None and root in _LIST_ROOTS
            lifted[root] = [] if missing_list else view_root_value(root, item)
    return lifted


async def ebus_member_keys(client: Any, kind: str) -> dict[str, dict[str, str]]:
    """Return the member key of every ``method`` or ``stream`` of the instance by local name."""
    keys: dict[str, dict[str, str]] = {}
    for node in _descriptors(await client.query(QUERY_EBUS_INSTANCES), "node"):
        if not _of_instance(node):
            continue
        members = await client.query(QUERY_EBUS_MEMBERS, {"node": node.get("ref")})
        for member in _descriptors(members, kind):
            key = member.get("key")
            if isinstance(key, dict) and _of_instance(key):
                keys[str(key.get("local"))] = key
    return keys


async def ebus_instance_absent(client: Any) -> bool:
    """Return whether the gateway lists no method or stream that the instance serves now.

    The gateway lists a declared instance as a node before it starts, without methods and
    streams, and lists those of an instance that has left as withdrawn. A listing that
    cannot be read does not show that the instance is absent.
    """
    try:
        instances = await client.query(QUERY_EBUS_INSTANCES)
        if not _is_listing(instances):
            return False
        for node in filter(_of_instance, _descriptors(instances, "node")):
            members = await client.query(QUERY_EBUS_MEMBERS, {"node": node.get("ref")})
            served = _descriptors(members, "method") + _descriptors(members, "stream")
            if not _is_listing(members) or any(not member.get("withdrawn") for member in served):
                return False
    except GraphQLClientError:
        return False
    return True


async def ebus_data_absent(coordinator: Any, empty: Any) -> bool:
    """Return whether a failed read leaves ``empty``: no data so far, and no instance."""
    if getattr(coordinator, "data", None) not in (None, empty):
        return False
    return await ebus_instance_absent(coordinator._client)


def _is_listing(payload: Any) -> bool:
    page = payload.get("tree_list") if isinstance(payload, dict) else None
    return isinstance(page, dict) and isinstance(page.get("entries"), list)


def _of_instance(record: dict[str, Any]) -> bool:
    return record.get("namespace") == EBUS_NAMESPACE and record.get("instance") == EBUS_INSTANCE


def _descriptors(payload: Any, kind: str) -> list[dict[str, Any]]:
    found = []
    for entry in payload["tree_list"]["entries"] if _is_listing(payload) else []:
        member = entry.get(kind) if isinstance(entry, dict) else None
        descriptor = member.get("descriptor") if isinstance(member, dict) else None
        if isinstance(descriptor, dict):
            found.append(descriptor)
    return found


async def call_ebus_method(
    client: Any, document: str, method: str, arguments: dict[str, Any]
) -> Any:
    """Look up one driver method, call it with ``document`` and return its result."""
    return await call_ebus_member(
        client, document, (await ebus_member_keys(client, "method")).get(method), arguments
    )


async def call_ebus_member(
    client: Any, document: str, key: dict[str, str] | None, arguments: dict[str, Any]
) -> Any:
    """Call the method of ``key`` and return its result, or None for a malformed response."""
    if key is None:
        raise GraphQLClientError("the gateway does not serve this eBUS method")
    encoded = base64.b64encode(json.dumps(arguments).encode()).decode()
    payload = await client.mutation(document, {"key": key, "input": encoded})
    call = payload.get("ebusreg_call") if isinstance(payload, dict) else None
    if not isinstance(call, dict):
        return None
    if call.get("error"):
        raise GraphQLResponseError([{"message": call["error"]}])
    try:
        return decode_native(call.get("native"))
    except ValueError:
        return None


def decode_native(native: Any) -> Any:
    """Return the JSON value of a native result or event; raise ValueError when it has none."""
    if not isinstance(native, str):
        raise ValueError("native value is not text")
    return json.loads(base64.b64decode(native, validate=True))
