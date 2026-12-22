"""Response-only actions for the gateway's semantic graph reads.

Each action sends one graph document for the chosen config entry and returns
the served record unchanged after it has passed the strict decoder. A refused
read returns ``{"error": {"code": ...}}`` with the code the gateway gave.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .const import DOMAIN
from .graph_read import (
    CATALOG_QUERY, LENS_QUERY, PAGE_SIZE, RESOURCE_QUERY, TRAVERSAL_QUERY, GraphReadError,
    decode_catalog_metadata, decode_lens_result, decode_resource_page, decode_traversal_page, graph_field,
)
from .graphql import GraphQLClientError, GraphQLResponseError

ATTR_CONFIG_ENTRY_ID = "config_entry_id"
_PAGE = {"cut_id": str, "page_token": str}


@dataclass(frozen=True)
class GraphReadAction:
    """One graph document with the arguments an action call may give."""

    query: str
    field: str
    decode: Callable[[object], object]
    required: dict[str, type]
    optional: dict[str, type]


_WALK = {"entry": dict, "direction": str, "depth": int}
ACTIONS = {
    "list_resources": GraphReadAction(
        RESOURCE_QUERY, "semantic_resources", decode_resource_page, {}, {"kind": str, "plane": str, **_PAGE}),
    "traverse": GraphReadAction(
        TRAVERSAL_QUERY, "semantic_traversal", decode_traversal_page, _WALK,
        {"lens": str, "planes": list, "definitions": list, **_PAGE}),
    "get_lens": GraphReadAction(
        LENS_QUERY, "semantic_lens", decode_lens_result, {"lens": str, **_WALK}, _PAGE),
    "get_element_catalog": GraphReadAction(
        CATALOG_QUERY, "semantic_element_catalog", decode_catalog_metadata, {}, {}),
}


def refusal_code(error: Exception) -> str:
    """Return the gateway's own refusal code, or the reason no reply was accepted."""
    if isinstance(error, GraphReadError):
        return "INVALID_REPLY"
    if isinstance(error, GraphQLResponseError):
        rows = error.errors if isinstance(error.errors, list) else []
        for row in rows:
            extensions = row.get("extensions") if isinstance(row, dict) else None
            code = extensions.get("code") if isinstance(extensions, dict) else None
            if isinstance(code, str) and code:
                return code
    return "UNAVAILABLE"


async def _read(client: Any, action: GraphReadAction, arguments: dict[str, Any]) -> dict[str, Any]:
    paged = {"page_size": PAGE_SIZE} if action.optional else {}
    try:
        record = graph_field(await client.execute(action.query, {**arguments, **paged}), action.field)
        action.decode(record)
    except (GraphQLClientError, GraphReadError) as exc:
        return {"error": {"code": refusal_code(exc)}}
    return record


def _schema(action: GraphReadAction) -> Any:
    import voluptuous as vol

    def check(kind: type) -> Any:
        # The number selector gives a float.
        return vol.Coerce(int) if kind is int else kind

    fields: dict[Any, Any] = {vol.Required(ATTR_CONFIG_ENTRY_ID): str}
    fields.update({vol.Required(name): check(kind) for name, kind in action.required.items()})
    fields.update({vol.Optional(name): check(kind) for name, kind in action.optional.items()})
    return vol.Schema(fields)


def register_graph_read_services(hass: Any) -> None:
    """Offer the actions; each call reads through the client of its loaded entry."""
    from homeassistant.core import SupportsResponse
    from homeassistant.exceptions import ServiceValidationError

    def handler(action: GraphReadAction) -> Callable[[Any], Any]:
        async def handle(call: Any) -> dict[str, Any]:
            arguments = dict(call.data)
            entry = hass.config_entries.async_get_entry(arguments.pop(ATTR_CONFIG_ENTRY_ID))
            runtime = getattr(entry, "runtime_data", None)
            if runtime is None or entry.domain != DOMAIN:
                raise ServiceValidationError("The Helianthus config entry is not loaded")
            return await _read(runtime.connection.client, action, arguments)
        return handle

    for name, action in ACTIONS.items():
        hass.services.async_register(
            DOMAIN, name, handler(action), schema=_schema(action), supports_response=SupportsResponse.ONLY)
