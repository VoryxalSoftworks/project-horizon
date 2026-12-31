"""The console's routes of support access (issue #551, ADR-0034): what each says of itself, without a database."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi.routing import APIRoute, iter_route_contexts

import horizon_console
from horizon.core.auditing import audited_actions
from horizon.core.db_roles import CONSOLE
from horizon.core.http.conventions import calls
from horizon.core.settings import load_settings
from horizon_console import support_reads
from horizon_console.app import create_app
from horizon_console.support import _not_stored, _reader

ACCESS = "/console/v1/tenants/{tenant_id}/support-accesses"
LOOKS = {
    f"{ACCESS}/{{access_id}}/forecast-runs",
    f"{ACCESS}/{{access_id}}/forecast-runs/{{run_id}}",
    f"{ACCESS}/{{access_id}}/data-loads",
    f"{ACCESS}/{{access_id}}/quality-reports/{{batch_id}}",
    f"{ACCESS}/{{access_id}}/plan-versions",
    f"{ACCESS}/{{access_id}}/forecast-schedules",
    f"{ACCESS}/{{access_id}}/settings",
    f"{ACCESS}/{{access_id}}/agents",
    f"{ACCESS}/{{access_id}}/source-mappings",
    f"{ACCESS}/{{access_id}}/source-mappings/{{mapping_id}}/versions",
    f"{ACCESS}/{{access_id}}/webhooks",
    f"{ACCESS}/{{access_id}}/webhook-deliveries",
    f"{ACCESS}/{{access_id}}/forecast-runs/{{run_id}}/series/{{series_id}}",
}
TYPED = {  # somebody types codes, which go in the body and in no address
    f"{ACCESS}/{{access_id}}/forecast-runs/{{run_id}}/series:find",
    f"{ACCESS}/{{access_id}}/plan-versions/{{version_id}}/numbers:query",
}


def _routes() -> dict[tuple[str, str], APIRoute]:
    found = {}
    for route in iter_route_contexts(create_app(load_settings(local_database_role=CONSOLE)).routes):
        original = route.original_route
        if isinstance(original, APIRoute) and "/support-accesses" in str(route.path):
            for method in route.methods or ():
                found[(method, str(route.path))] = original
    return found


def test_every_route_that_shows_a_tenants_data_records_the_read() -> None:
    routes = _routes()
    looks = {key for key, route in routes.items() if _reader in set(calls(route.dependant))}

    assert looks == {*(("GET", path) for path in LOOKS), *(("POST", path) for path in TYPED)}
    for key in looks:
        assert audited_actions(routes[key].endpoint) == ("support_access.read",)
    others = set(routes) - looks
    assert others == {
        ("GET", ACCESS),
        ("POST", ACCESS),
        ("GET", f"{ACCESS}/{{access_id}}"),
        ("POST", f"{ACCESS}/{{access_id}}:end"),
    }  # none of them approves


def test_no_answer_of_support_access_is_stored() -> None:
    assert all(_not_stored in set(calls(route.dependant)) for route in _routes().values())


def test_only_one_module_opens_a_support_read() -> None:
    """The setting that a view asks for is named once, and that module reads through `reading` alone."""
    sources = [Path(horizon_console.__file__).parent, Path(horizon_console.__file__).parents[1] / "horizon"]
    named = {
        file.name
        for folder in sources
        for file in folder.rglob("*.py")
        if re.search(r"app\.support_read|schema=\"support\"", file.read_text(encoding="utf-8"))
    }
    assert named == {"support_reads.py"}
    text = Path(support_reads.__file__).read_text(encoding="utf-8")
    assert text.count("unit_of_work.transaction(") == 1
    assert {view.value for view in support_reads.View} == {
        table.name for table in support_reads._metadata.sorted_tables
    }
