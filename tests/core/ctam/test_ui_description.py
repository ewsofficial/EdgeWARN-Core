"""The display description: one document set, checked by the schema, SDK and Core."""
from __future__ import annotations

import json
import logging
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from common.config.loader import _walk
from EdgeWARN.ctam.api import CTAMReadService, LoopbackCTAMServer
from EdgeWARN.ctam.discovery import discover_modules
from EdgeWARN.ctam.display import description_problems
from EdgeWARN.ctam.manifest import ModuleManifest, ModuleWrite, PublicRoute
from EdgeWARN.ctam.readiness import READY, CatalogFile, CTAMCycleCatalog
from EdgeWARN.ctam.runner import ExternalModuleRunner
from EdgeWARN.ctam.sdk import CTAMAPIError, CTAMClient, ui_description, ui_description_problems
from EdgeWARN.ctam.transaction import CTAMTransactionService

pytestmark = pytest.mark.ctam

REPO_ROOT = Path(__file__).resolve().parents[3]
SCHEMA = json.loads((REPO_ROOT / "docs/ctam/schema/ui-description.schema.json").read_text())
CASES = json.loads(
    (REPO_ROOT / "tests/fixtures/ctam_ui/descriptions.json").read_text())["cases"]
EXAMPLE = CASES[0]["description"]


def _schema_accepts(document) -> bool:
    errors: list = []
    _walk(SCHEMA, document, [], errors)
    return not errors


def _manifest(tmp_path, *, routes=("ui", "tracks"), writes=True) -> ModuleManifest:
    return ModuleManifest(
        module_id="hailnet", name="HailNet", version="1.0.0", api_version="1",
        enabled=True, required=False, scope="stormcells",
        entrypoint=("{python}", "main.py"), timeout_seconds=10, after=(), requires=(),
        writes=(ModuleWrite("stormcells.current", "/features/*/modules/HailNet"),) if writes else (),
        directory=tmp_path, manifest_path=tmp_path / "module.toml",
        public_routes=tuple(PublicRoute(route, route) for route in routes),
    )


def _catalog():
    return CTAMCycleCatalog(
        "20260805-120000", "2026-08-05T12:00:00+00:00", False, 1,
        (CatalogFile("stormcells:current", "stormcells", None, None, "current", "",
                     True, True, READY, None, None, "application/json", None),))


@pytest.fixture
def client(tmp_path):
    manifests = {"hailnet": _manifest(tmp_path)}
    cells = [{"id": "7"}]
    service = CTAMReadService(
        catalog=_catalog(), cells=cells, manifests=manifests,
        transactions=CTAMTransactionService(cells=cells, manifests=manifests))
    with LoopbackCTAMServer(service, tokens={"hailnet": "token"}) as server:
        client = CTAMClient(server.url, "token")
        client.host = service.transactions
        yield client


# --- One document set, one result --------------------------------------------

def test_the_shared_set_covers_both_outcomes():
    names = [case["name"] for case in CASES]
    assert len(names) == len(set(names))
    assert sum(case["valid"] for case in CASES) >= 10
    assert sum(not case["valid"] for case in CASES) >= 50


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_schema_and_sdk_agree_on_every_shared_document(case):
    problems = ui_description_problems(case["description"])
    assert (not problems) is case["valid"], problems
    # A document marked schemaAccepts breaks one of the rules that the schema
    # lists in its description because its keyword set cannot express them.
    assert _schema_accepts(case["description"]) is case.get("schemaAccepts", case["valid"])


def test_sdk_rules_restate_the_schema():
    """The SDK cannot read the documentation tree, so its copies are pinned here."""
    top = SCHEMA["properties"]
    metrics = top["cell"]["properties"]["metrics"]
    metric = metrics["items"]["properties"]
    layer = top["layers"]["items"]["properties"]
    thresholds = layer["colormap"]["properties"]["thresholds"]
    text = ui_description.text_pattern
    assert top["schema"]["const"] == ui_description.UI_SCHEMA_VERSION
    assert top["title"]["pattern"] == text(24)
    assert top["hint"]["pattern"] == layer["description"]["pattern"] == text(120, blank=True)
    assert metric["label"]["pattern"] == layer["label"]["pattern"] == text(48)
    assert metric["units"]["pattern"] == layer["units"]["pattern"] == text(12, blank=True)
    assert layer["colormap"]["properties"]["ref"]["pattern"] == text(128)
    assert metric["path"]["items"]["pattern"] == ui_description.PATH_KEY_PATTERN
    assert layer["id"]["pattern"] == layer["grid"]["pattern"] == ui_description.LAYER_ID_PATTERN
    assert layer["route"]["pattern"] == ui_description.LAYER_ROUTE_PATTERN
    assert tuple(metric["tone"]["enum"]) == tuple(layer["tone"]["enum"]) == ui_description.TONES
    assert tuple(layer["kind"]["enum"]) == ui_description.LAYER_KINDS
    assert tuple(layer["resampling"]["enum"]) == ui_description.RESAMPLING
    assert metrics["maxItems"] == ui_description.MAX_METRICS
    assert metric["path"]["maxItems"] == ui_description.MAX_PATH_KEYS
    assert top["layers"]["maxItems"] == ui_description.MAX_LAYERS
    assert thresholds["maxItems"] == ui_description.MAX_THRESHOLDS


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_non_finite_numbers_are_invalid(value):
    document = json.loads(json.dumps(EXAMPLE))
    document["cell"]["metrics"][0]["range"] = [0, value]
    assert ui_description_problems(document)
    assert not _schema_accepts(document)


def test_problems_never_repeat_the_submitted_value():
    document = {"schema": 1, "title": "secret-token\n" * 9, "layers": [
        {"id": "secret-token!", "kind": "secret-token", "label": "", "route": "secret-token/"}]}
    problems = ui_description_problems(document)
    assert problems and "secret-token" not in " ".join(problems)


# --- What only Core can check ------------------------------------------------

def test_core_requires_layer_routes_to_be_declared(tmp_path):
    manifest = _manifest(tmp_path, routes=("ui",))
    assert "ui.layers[0].route is not declared in [[public_routes]]" in description_problems(
        manifest, EXAMPLE)


def test_core_requires_a_write_grant_for_cell_metrics(tmp_path):
    document = {key: value for key, value in EXAMPLE.items() if key != "layers"}
    assert description_problems(_manifest(tmp_path), document) == []
    [problem] = description_problems(_manifest(tmp_path, writes=False), document)
    assert "[[writes]]" in problem
    history_only = replace(_manifest(tmp_path), writes=(
        ModuleWrite("cells.history", "/*/modules/HailNet"),))
    assert description_problems(history_only, document)


# --- Upload ------------------------------------------------------------------

def test_core_warns_about_an_invalid_description_but_still_stages_it(client, caplog):
    legacy = {"unrelated": "json-that-predates-the-reserved-id"}
    with caplog.at_level(logging.WARNING):
        assert client.register_route("ui", legacy)["route_id"] == "ui"
    host = [r for r in caplog.records if r.name == "EdgeWARN.ctam.transaction"]
    assert len(host) == 1
    assert "'hailnet'" in host[0].getMessage() and "ui.schema is required" in host[0].getMessage()
    assert "predates" not in host[0].getMessage()
    client.commit_transaction()
    assert client.transaction()["staged"]["routes"] == 1


def test_a_valid_description_and_other_routes_log_nothing(client, caplog):
    document = {key: value for key, value in EXAMPLE.items() if key != "layers"}
    with caplog.at_level(logging.WARNING):
        assert client.register_ui(document)["route_id"] == "ui"
        assert client.register_route("tracks", {"any": "json"})["route_id"] == "tracks"
    assert caplog.records == []


def test_sdk_skips_an_invalid_description_and_cell_data_still_commits(client, caplog):
    client.patch_stormcell(7, revision=0, operations=[
        {"op": "add", "path": "/modules/HailNet", "value": {"prob": 40}}])
    with caplog.at_level(logging.WARNING):
        assert client.register_ui({"schema": 1, "title": "HailNet"}) is None
        assert client.register_ui({**EXAMPLE, "later": float("nan")}) is None
    assert "ui must have cell or layers" in caplog.records[0].getMessage()
    assert client.transaction()["staged"]["routes"] == 0
    assert client.commit_transaction()["state"] == "sealed"
    assert client.host.cells["7"]["modules"]["HailNet"] == {"prob": 40}


def test_sdk_survives_a_core_that_refuses_the_description(client, monkeypatch, caplog):
    def refuse(status):
        def request(*_args, **_kwargs):
            raise CTAMAPIError(status, {"errors": [{"message": "refused"}]})
        return request

    monkeypatch.setattr(client, "_request", refuse(400))
    with caplog.at_level(logging.WARNING):
        assert client.register_ui(EXAMPLE) is None
    assert "refused" in caplog.text
    # A sealed transaction is the module's own bug, not a bad description.
    monkeypatch.setattr(client, "_request", refuse(409))
    with pytest.raises(CTAMAPIError):
        client.register_ui(EXAMPLE)


# --- The example module ------------------------------------------------------

def test_example_module_publishes_a_valid_description(tmp_path, caplog):
    shutil.copytree(REPO_ROOT / "examples/ctam_module", tmp_path / "example_stats")
    [module] = discover_modules(tmp_path).runnable
    runner = ExternalModuleRunner(
        catalog=_catalog(), cells=[{"id": "7", "num_gates": 120}, {"id": "8"}],
        manifests={"example_stats": module.manifest})
    with caplog.at_level(logging.WARNING):
        [result] = runner.run()
    assert result.state == "completed", result.stderr
    assert caplog.records == []
    description = runner.transactions.committed_routes()["example_stats"]["ui"]
    assert description_problems(module.manifest, description) == []
    assert _schema_accepts(description)
    # The described path resolves to the number the module wrote.
    [key] = description["cell"]["metrics"][0]["path"]
    assert runner.transactions.cells["7"]["modules"]["ExampleStats"][key] == 120
    assert runner.transactions.cells["8"]["modules"]["ExampleStats"][key] is None


def test_one_bad_description_leaves_other_modules_working(tmp_path, caplog):
    shutil.copytree(REPO_ROOT / "examples/ctam_module", tmp_path / "example_stats")
    bad = tmp_path / "broken"
    shutil.copytree(REPO_ROOT / "examples/ctam_module", bad)
    toml = (bad / "module.toml").read_text()
    (bad / "module.toml").write_text(
        toml.replace("example_stats", "broken").replace("ExampleStats", "Broken"))
    main = (bad / "main.py").read_text()
    (bad / "main.py").write_text(
        main.replace("ExampleStats", "Broken").replace('"schema": 1', '"schema": 9'))
    manifests = {m.module_id: m.manifest for m in discover_modules(tmp_path).runnable}
    runner = ExternalModuleRunner(catalog=_catalog(), cells=[{"id": "7"}], manifests=manifests)
    with caplog.at_level(logging.WARNING):
        assert {r.module_id: r.state for r in runner.run()} == {
            "broken": "completed", "example_stats": "completed"}
    assert [r for r in caplog.records if "'broken'" in r.getMessage()]
    assert not [r for r in caplog.records if "'example_stats'" in r.getMessage()]
    assert runner.transactions.committed_routes()["example_stats"]["ui"]["schema"] == 1


# --- GeoJSON layers use the existing JSON routes unchanged --------------------

SHAPES = {
    "Point": [-97.5, 35.2],
    "MultiPoint": [[-97.5, 35.2], [-97.4, 35.3]],
    "LineString": [[-97.5, 35.2], [-97.4, 35.3]],
    "MultiLineString": [[[-97.5, 35.2], [-97.4, 35.3]]],
    "Polygon": [[[-97.5, 35.2], [-97.4, 35.2], [-97.4, 35.3], [-97.5, 35.2]]],
    "MultiPolygon": [[[[-97.5, 35.2], [-97.4, 35.2], [-97.4, 35.3], [-97.5, 35.2]]]],
}


def _collection(kind):
    return {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"prob": 40},
         "geometry": {"type": kind, "coordinates": SHAPES[kind]}}]}


@pytest.mark.parametrize("kind", SHAPES)
def test_every_supported_geometry_fits_an_existing_route(client, kind):
    client.register_route("tracks", _collection(kind))
    client.commit_transaction()
    assert client.host.committed_routes()["hailnet"]["tracks"] == _collection(kind)


def test_a_wrapped_multipolygon_exceeds_the_depth_limit(client):
    with pytest.raises(CTAMAPIError) as excinfo:
        client.register_route("tracks", {"collection": _collection("MultiPolygon")})
    assert excinfo.value.status == 400


def test_a_quiet_cycle_replaces_the_previous_shapes(client):
    empty = {"type": "FeatureCollection", "features": []}
    client.register_route("tracks", empty)
    client.commit_transaction()
    assert client.host.committed_routes()["hailnet"]["tracks"] == empty
