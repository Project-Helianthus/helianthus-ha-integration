"""Gateway doubles for the ebusreg namespace: the query view, method calls and streams.

``fixtures/gateway_ebusreg_replies.json`` holds replies of a gateway: the ``tree_list``
listings with the member keys, results of method calls, stream events, and for each read
document the reply of the former root fields beside the reply of the query view.
"""
from __future__ import annotations

import base64
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType
from typing import Any
from unittest.mock import patch

VIEW = "ebusreg_view_ebusreg_query"
GATEWAY_ROOTS = frozenset({"adapter_status", "daemon_status", "watch_summary"})
REPLIES = json.loads(
    (Path(__file__).parent / "fixtures" / "gateway_ebusreg_replies.json").read_text(encoding="utf-8")
)
KEYS = {
    entry[kind]["descriptor"]["key"]["local"]: entry[kind]["descriptor"]["key"]
    for entry in REPLIES["members"]["tree_list"]["entries"]
    for kind in ("method", "stream")
    if entry[kind]
}


def view_paths(*paths: str) -> tuple[str, ...]:
    """The recorded paths of a document that selects ``paths`` in the query view."""
    return (VIEW, *(f"{VIEW}.{path}" for path in paths))


def view_response(document: str, payload: Any) -> Any:
    """Serve driver roots inside the query view, as the gateway answers ``document``."""
    if VIEW not in document or not isinstance(payload, dict):
        return payload
    response = {name: value for name, value in payload.items() if name in GATEWAY_ROOTS}
    return {**response, VIEW: {n: v for n, v in payload.items() if n not in GATEWAY_ROOTS}}


def native(value: Any) -> str:
    return base64.b64encode(json.dumps(value).encode()).decode()


def call_reply(result: Any = None, error: str | None = None) -> dict:
    """One ``ebusreg_call`` reply: a native result, or the error of an undecodable input."""
    return {"ebusreg_call": {"native": None if error else native(result), "error": error}}


def member_call(document: str, variables: dict) -> tuple[str, dict]:
    """Return the method and the arguments of one call; fail when the gateway lists no such key."""
    assert "ebusreg_call(key: $key, input: $input)" in document, document
    assert set(variables) == {"key", "input"}
    method = variables["key"]["local"]
    assert variables["key"] == KEYS[method]
    return method, json.loads(base64.b64decode(variables["input"], validate=True))


def subscription_message(name: str, event: Any) -> dict:
    """One ``next`` frame of the subscription ``name`` that carries ``event``."""
    data = {"ebusreg_subscribe": {"native": native(event)}}
    return {"id": name, "type": "next", "payload": {"data": data}}


def load_subscriptions() -> ModuleType:
    """Load the subscription module without a websocket library."""
    from custom_components.helianthus import graphql  # noqa: F401  imported with the real aiohttp

    path = Path(__file__).resolve().parents[1] / "custom_components/helianthus/subscriptions.py"
    spec = importlib.util.spec_from_file_location("custom_components.helianthus._subscriptions_read", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"aiohttp": ModuleType("aiohttp")}):
        spec.loader.exec_module(module)
    return module


def subscription_paths(name: str) -> set[str]:
    """Dotted paths, from the stream name, of the event fields that a subscription takes."""
    stream, _root, fields = load_subscriptions().SUBSCRIPTIONS[name]

    def walk(prefix: str, nested: dict | None) -> set[str]:
        return {prefix}.union(*(walk(f"{prefix}.{key}", item) for key, item in (nested or {}).items()))

    return walk(stream, fields) - {stream}


class EbusListingClient:
    """Answers the two listing queries that give the member keys."""

    async def query(self, document: str, variables: dict | None = None) -> dict:
        if variables is None:
            assert "query EbusInstances" in document
            return REPLIES["instances"]
        assert "query EbusMembers" in document
        assert variables == {"node": REPLIES["instances"]["tree_list"]["entries"][0]["node"]["descriptor"]["ref"]}
        return REPLIES["members"]
