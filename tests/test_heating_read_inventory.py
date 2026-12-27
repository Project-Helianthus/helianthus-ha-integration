"""The heating read inventory accounts for every selected native field."""

from pathlib import Path
import re

import pytest

from test_thermal_lens_entities import component, isolated_home_assistant  # noqa: F401

_DOC = Path(__file__).resolve().parents[1] / "docs" / "semantic-graph-consumer.md"
_DOCUMENTS = {
    "coordinator_semantic": ("QUERY_SEMANTIC_PROMOTED",),
    "coordinator_boiler": ("QUERY_BOILER", "QUERY_BOILER_INSTALLER", "QUERY_BOILER_SENSITIVE"),
    "coordinator_circuits": ("QUERY_CIRCUITS",),
    "coordinator_system": ("QUERY_SYSTEM", "QUERY_SYSTEM_INSTALLER", "QUERY_SYSTEM_SENSITIVE",
                           "QUERY_SYSTEM_GATEWAY_METADATA"),
    "coordinator_fm5": ("QUERY_FM5",),
    "coordinator_radio": ("QUERY_RADIO_DEVICES",),
    "coordinator_schedules": ("QUERY_SCHEDULES",),
    "thermal_lens_entities": ("QUERY_NATIVE_RESOURCES",),
}


def _columns(text: str, heading: str) -> list[list[str]]:
    section = text.split(f"#### {heading}\n", 1)[1].split("\n#", 1)[0]
    return [line.strip("|").split("|") for line in section.splitlines() if line.startswith("|")][2:]


def _paths(rows: list[list[str]], index: int) -> set[str]:
    return {path for row in rows for path in re.findall(r"`([^`]+)`", row[index])}


@pytest.mark.usefixtures("isolated_home_assistant")
def test_native_documents_match_the_graph_only_conditional_and_native_tables():
    selected_paths = set()
    query_field_paths = component("gateway_capabilities").query_field_paths
    for module, documents in _DOCUMENTS.items():
        for name in documents:
            selected_paths.update(path.removeprefix("ebusreg_view_ebusreg_query.")
                                  for path in query_field_paths(getattr(component(module), name))
                                  if "." in path)
    # Only leaves are values or record keys; containers select their children.
    containers = {path.rpartition(".")[0] for path in selected_paths}
    leaves = selected_paths - containers

    text = _DOC.read_text(encoding="utf-8")
    graph = _columns(text, "Graph-only quantities")
    conditional = _columns(text, "Resource-bound conditional quantities")
    native = _columns(text, "Quantities and metadata served by the native view")
    assert _paths(graph, 0) == {"thermal.status.fault", "thermal.status.heat_generator_fault", "thermal.overrun.party"}
    assert _paths(graph, 1) == {"fault", "heat_generator_fault", "party"}
    assert _paths(graph, 1).isdisjoint(path.rsplit(".", 1)[-1] for path in leaves)
    assert _paths(conditional, 0) and _paths(native, 0)
    assert _paths(conditional, 0).isdisjoint(_paths(native, 0))
    assert leaves == _paths(conditional, 0) | _paths(native, 0)
    values = component("thermal_lens_entities")
    assert _paths(conditional, 1) == set(values._DIMENSIONS) | set(values.PROGRAM_ENTRY_ELEMENTS)
    assert all(row[-1].strip() for row in conditional + native)
