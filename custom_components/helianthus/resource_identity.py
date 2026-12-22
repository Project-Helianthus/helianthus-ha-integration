"""Home Assistant keys for canonical semantic resources."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any
from urllib.parse import quote

from .const import DOMAIN


def resource_entity_unique_id(
    entry_id: str,
    resource_id: str,
    element_id: str,
    qualifiers: Iterable[Mapping[str, Any]] = (),
) -> str:
    """Identify an element on an opaque resource and its decoded qualifiers.

    Qualifiers use the decoded semantic dimension records with unique IDs.
    The identity owner supplies the same resource ID through metadata changes
    and a different resource ID for a declared replacement.
    """
    return _escaped_key((entry_id, resource_id)) + "|" + element_key(element_id, qualifiers)


def element_key(element_id: str, qualifiers: Iterable[Mapping[str, Any]] = ()) -> str:
    """Identify an element and its decoded qualifiers, in whatever order they arrive."""
    parts = [element_id]
    for qualifier in sorted(qualifiers, key=lambda qualifier: qualifier["id"]):
        parts.append(qualifier["id"])
        parts.append(json.dumps(
            _identity_value(qualifier["value"]),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ))
    return _escaped_key(parts)


def resource_device_identifier(entry_id: str, resource_id: str) -> tuple[str, str]:
    """Identify one equipment device by the owner's opaque resource ID."""
    return DOMAIN, _escaped_key(("resource", entry_id, resource_id))


def is_resource_device_of(token: str, entry_id: str) -> bool:
    """Return whether a device identifier token names a resource of the entry."""
    return token.startswith(_escaped_key(("resource", entry_id, "")))


def _escaped_key(parts: Iterable[str]) -> str:
    return "|".join(quote(part, safe="") for part in parts)


def _identity_value(value: Any) -> Any:
    """Encode the complete typed value without rounding an exact decimal."""
    if isinstance(value, Decimal):
        sign, digits, exponent = value.as_tuple()
        return ["decimal", sign, list(digits), exponent]
    if isinstance(value, Mapping):
        # An absent value arm and an explicit null arm are the same typed value.
        return {key: _identity_value(member) for key, member in value.items() if member is not None}
    if isinstance(value, (tuple, list)):
        return [_identity_value(member) for member in value]
    return value
