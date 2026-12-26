"""CTAM grids: the file format, upload, storage and publication."""
from __future__ import annotations

import gzip
import json
import logging
import os
import struct
import time
import zlib
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import numpy as np
import pytest

from EdgeWARN.ctam import grid_store
from EdgeWARN.ctam.api import CTAMReadService, LoopbackCTAMServer
from EdgeWARN.ctam.api.models import APIError
from EdgeWARN.ctam.display import description_problems
from EdgeWARN.ctam.limits import (
    MAX_GRID_FILE_BYTES,
    MAX_GRID_TOTAL_BYTES,
    MAX_GRID_VALUE_BYTES,
    MAX_GRIDS_PER_MODULE,
    MODULE_TIME_BUDGET_SECONDS,
)
from EdgeWARN.ctam.manifest import (
    GridDeclaration,
    ManifestError,
    ModuleManifest,
    ModuleWrite,
    parse_manifest,
)
from EdgeWARN.ctam.readiness import READY, CatalogFile, CTAMCycleCatalog
from EdgeWARN.ctam.runner import ExternalModuleRunner, ModuleRunResult
from EdgeWARN.ctam.sdk import CTAMAPIError, CTAMClient, GridError, encode_grid
from EdgeWARN.ctam.sdk.grid import GRID_HEADER, check_grid, cycle_unix_ms, read_grid_header
from EdgeWARN.ctam.transaction import CTAMTransactionService

pytestmark = pytest.mark.ctam

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "serialization" / "ewgrid"
CYCLE = "20260805-120000"
CYCLE_MS = 1785931200000
GEOMETRY = {"cycle_id": CYCLE, "first_lat": 36.0, "first_lon": -100.0, "dlat": 0.01, "dlon": 0.01}
VALUES = np.arange(12, dtype=np.uint8).reshape(3, 4)
HEADER_FIELDS = (
    "magic", "valid_unix_ms", "dtype", "flags", "reserved", "nodata", "scale", "offset",
    "first_lat", "first_lon", "dlat", "dlon", "rows", "cols")


def _decode(payload: bytes):
    """Independent decoder: shares only the documented struct with the encoder."""
    header = dict(zip(HEADER_FIELDS, struct.unpack_from("<8sQBBHi6d2I", payload)))
    if not header["rows"]:
        assert len(payload) == 80
        return header, np.zeros((0, 0))
    dtype = {1: "<u1", 2: "<i2"}[header["dtype"]]
    stored = np.frombuffer(gzip.decompress(payload[80:]), dtype).reshape(
        header["rows"], header["cols"])
    displayed = stored * header["scale"] + header["offset"]
    return header, np.where(
        (stored == header["nodata"]) & bool(header["flags"] & 1), np.nan, displayed)


def _patched(payload: bytes, **fields) -> bytes:
    header = dict(zip(HEADER_FIELDS, GRID_HEADER.unpack_from(payload)))
    header.update(fields)
    return GRID_HEADER.pack(*header.values()) + payload[GRID_HEADER.size:]


# --- Encoder -----------------------------------------------------------------

@pytest.mark.parametrize("name", ["uint8", "uint8_scaled", "int16_signed", "empty"])
def test_golden_files_decode_to_the_shared_expected_values(name):
    """tests/api/test_binary_contracts.js decodes the same files in JavaScript."""
    expected = json.loads((FIXTURES / "expected.json").read_text())[name]
    payload = (FIXTURES / f"{name}.bin.gz").read_bytes()
    header, displayed = _decode(payload)
    assert header["magic"] == b"EWGRIDv1"
    assert header["valid_unix_ms"] == expected["validUnixMs"]
    assert (header["rows"], header["cols"]) == (expected["rows"], expected["cols"])
    for ours, theirs in (("scale", "scale"), ("offset", "offset"), ("first_lat", "first_lat"),
                         ("first_lon", "first_lon"), ("dlat", "dlat"), ("dlon", "dlon")):
        assert header[ours] == expected[theirs]
    if expected["rows"]:
        np.testing.assert_array_equal(
            displayed, np.array(expected["displayed"], dtype=float))
    assert check_grid(payload, valid_unix_ms=expected["validUnixMs"]) == read_grid_header(payload)


@pytest.mark.parametrize("dtype,low,high", [("uint8", 0, 255), ("int16", -32768, 32767)])
def test_arrays_slices_and_lists_encode_alike(dtype, low, high):
    full = np.random.default_rng(1).integers(low, high, (40, 50), dtype=dtype, endpoint=True)
    crop = full[5:25:2, 10:30]  # not contiguous in memory
    payload = encode_grid(crop, dtype=dtype, **GEOMETRY)
    assert payload == encode_grid(crop.tolist(), dtype=dtype, **GEOMETRY)
    assert check_grid(payload, valid_unix_ms=CYCLE_MS).rows == 10
    np.testing.assert_array_equal(_decode(payload)[1], crop)


def test_cycle_time_and_header_layout():
    assert cycle_unix_ms(CYCLE) == CYCLE_MS
    assert GRID_HEADER.size == 80
    assert GRID_HEADER.format == "<8sQBBHi6d2I"


@pytest.mark.parametrize("empty", [[], np.zeros((0, 0), np.uint8), np.zeros((0, 9), np.uint8)])
def test_a_quiet_scan_is_the_header_alone(empty):
    payload = encode_grid(empty, **GEOMETRY)
    assert len(payload) == 80
    header = check_grid(payload, valid_unix_ms=CYCLE_MS)
    assert (header.rows, header.cols) == (0, 0)


@pytest.mark.parametrize("values,extra", [
    (VALUES.astype(np.int16), {}),
    (VALUES.astype(np.float32), {"dtype": "int16"}),
    (np.arange(4, dtype=np.uint8), {}),
    ([[1, 2], [3]], {}),
    ([[256]], {}),
    ([[0.5]], {}),
    (VALUES, {"dtype": "float32"}),
    (VALUES, {"nodata": 256}),
    (VALUES, {"scale": 0.0}),
    (VALUES, {"scale": "1"}),
    (VALUES, {"offset": float("nan")}),
    (VALUES, {"dlat": 0.0}),
    (VALUES, {"dlon": -0.01}),
    (VALUES, {"first_lat": 90.5}),
    (VALUES, {"first_lat": -89.99}),
    (VALUES, {"first_lon": 230.0}),
    (VALUES, {"first_lon": 179.98}),
    (VALUES, {"cycle_id": "2026-08-05T12:00:00Z"}),
])
def test_the_encoder_refuses_what_core_would_reject(values, extra):
    with pytest.raises(GridError):
        encode_grid(values, **{**GEOMETRY, **extra})


def test_a_grid_may_end_exactly_on_the_antimeridian():
    values = np.zeros((1, 3601), np.uint8)
    payload = encode_grid(values, **{**GEOMETRY, "first_lon": -180.0, "dlon": 0.1})
    assert check_grid(payload, valid_unix_ms=CYCLE_MS).cols == 3601


# --- Rejected files ----------------------------------------------------------

def _rejected_files():
    good = encode_grid(VALUES, **GEOMETRY)
    empty = encode_grid([], **GEOMETRY)
    head, body = good[:80], good[80:]
    corrupt = bytearray(good)
    corrupt[-6] ^= 0xFF  # inside the gzip checksum
    bomb = _patched(head + gzip.compress(bytes(64 * 1024 * 1024)), rows=3, cols=4)
    return {
        "nothing": (b"", 400),
        "short header": (good[:79], 400),
        "bad magic": (_patched(good, magic=b"EWGRIDv2"), 400),
        "StormProb magic": (_patched(good, magic=b"EWSPv2U1"), 400),
        "wrong time": (_patched(good, valid_unix_ms=CYCLE_MS + 1), 400),
        "previous scan": (_patched(good, valid_unix_ms=CYCLE_MS - 120_000), 400),
        "unknown dtype": (_patched(good, dtype=3), 400),
        "unknown flag": (_patched(good, flags=2), 400),
        "reserved in use": (_patched(good, reserved=1), 400),
        "zero scale": (_patched(good, scale=0.0), 400),
        "infinite scale": (_patched(good, scale=float("inf")), 400),
        "nan offset": (_patched(good, offset=float("nan")), 400),
        "nan latitude": (_patched(good, first_lat=float("nan")), 400),
        "zero spacing": (_patched(good, dlon=0.0), 400),
        "0-360 longitude": (_patched(good, first_lon=260.0), 400),
        "crosses 180": (_patched(good, first_lon=179.98), 400),
        "beyond the pole": (_patched(good, first_lat=-89.99), 400),
        "only rows is 0": (_patched(good, rows=0), 400),
        "too few values": (_patched(good, rows=4), 400),
        "too many values": (_patched(good, rows=2), 400),
        "inflates far past its header": (bomb, 400),
        "wrong value size": (_patched(good, dtype=2), 400),
        "no body": (head, 400),
        "not gzip": (head + VALUES.tobytes(), 400),
        "raw zlib body": (head + zlib.compress(VALUES.tobytes()), 400),
        "truncated body": (good[:-1], 400),
        "bad checksum": (bytes(corrupt), 400),
        "trailing byte": (good + b"\0", 400),
        "second gzip stream": (good + body, 400),
        "empty grid with a body": (empty + body, 400),
        "values too large": (_patched(good, rows=8192, cols=4097), 413),
        "file too large": (good + bytes(MAX_GRID_FILE_BYTES), 413),
    }


REJECTED = _rejected_files()


@pytest.mark.parametrize("name", REJECTED)
def test_the_sdk_check_rejects(name):
    payload, status = REJECTED[name]
    with pytest.raises(GridError) as excinfo:
        check_grid(payload, valid_unix_ms=CYCLE_MS)
    assert (excinfo.value.limit is not None) is (status == 413)


def _manifest(tmp_path=Path("/tmp"), *, module_id="hailnet", grids=("prob",), **extra):
    return ModuleManifest(
        module_id=module_id, name="HailNet", version="1.0.0", api_version="1",
        enabled=True, required=False, scope="stormcells",
        entrypoint=("{python}", "main.py"), timeout_seconds=10, after=(), requires=(),
        writes=(ModuleWrite("stormcells.current", "/features/*/modules/HailNet"),),
        directory=tmp_path, manifest_path=tmp_path / "module.toml",
        grids=tuple(GridDeclaration(grid, grid) for grid in grids), **extra)


def _catalog():
    return CTAMCycleCatalog(
        CYCLE, "2026-08-05T12:00:00+00:00", False, 1,
        (CatalogFile("stormcells:current", "stormcells", None, None, "current", "",
                     True, True, READY, None, None, "application/json", None),))


@pytest.fixture(scope="module")
def shared_server():
    manifests = {"hailnet": _manifest()}
    service = CTAMReadService(
        catalog=_catalog(), cells=[], manifests=manifests,
        transactions=CTAMTransactionService(cells=[], manifests=manifests))
    with LoopbackCTAMServer(service, tokens={"hailnet": "token"}) as server:
        yield server


def _put(server, grid_id, payload):
    return urlopen(Request(
        f"{server.url}/grids/{grid_id}", data=payload, method="PUT",
        headers={"Authorization": "Bearer token", "Content-Type": "application/octet-stream"}))


@pytest.mark.parametrize("name", REJECTED)
def test_core_rejects_at_upload(shared_server, name):
    """Sent without the SDK, because a module need not use it."""
    payload, status = REJECTED[name]
    with pytest.raises(HTTPError) as excinfo:
        _put(shared_server, "prob", payload)
    assert excinfo.value.code == status
    [error] = json.loads(excinfo.value.read())["errors"]
    assert error["code"] == ("request_too_large" if status == 413 else "invalid_grid")
    assert shared_server.service.transactions.transactions["hailnet"].staged_grids == {}


@pytest.mark.parametrize("grid_id", ["other", "..", "prob%2F..", "%2e%2e%2fprob", "Prob"])
def test_core_rejects_an_undeclared_grid(shared_server, grid_id):
    with pytest.raises(HTTPError) as excinfo:
        _put(shared_server, grid_id, encode_grid(VALUES, **GEOMETRY))
    assert excinfo.value.code == 403
    assert json.loads(excinfo.value.read())["errors"][0]["code"] == "grid_not_declared"


# --- Upload ------------------------------------------------------------------

@pytest.fixture
def client(tmp_path):
    manifests = {"hailnet": _manifest(tmp_path, grids=("prob", "change", "third"))}
    cells = [{"id": "7"}]
    service = CTAMReadService(
        catalog=_catalog(), cells=cells, manifests=manifests,
        transactions=CTAMTransactionService(cells=cells, manifests=manifests))
    with LoopbackCTAMServer(service, tokens={"hailnet": "token"}) as server:
        client = CTAMClient(server.url, "token")
        client.host = service.transactions
        yield client


def test_a_grid_larger_than_an_ordinary_request_uploads_and_commits(client):
    noise = np.random.default_rng(2).integers(0, 255, (1500, 2000), dtype=np.uint8)
    payload = encode_grid(noise, **GEOMETRY)
    assert len(payload) > 1_048_576
    assert "publish_grids" in client.cycle()["allowed_operations"]
    assert client.register_grid("prob", payload) == {
        "grid_id": "prob", "bytes": len(payload), "rows": 1500, "cols": 2000}
    staged = client.transaction()["staged"]
    assert (staged["grids"], staged["grid_bytes"]) == (1, len(payload))
    assert client.host.committed_grids() == {}  # private until the commit
    client.commit_transaction()
    assert client.host.committed_grids() == {"hailnet": {"prob": payload}}
    with pytest.raises(CTAMAPIError) as excinfo:
        client.register_grid("prob", payload)
    assert excinfo.value.status == 409


def test_other_routes_keep_the_ordinary_body_limit(client):
    with pytest.raises(CTAMAPIError) as excinfo:
        client.stage_alert({"blob": "x" * 1_100_000})
    assert excinfo.value.status == 413
    assert excinfo.value.payload["errors"][0]["limit"] == 1_048_576


def test_an_upload_replaces_the_staged_file_and_abandon_drops_it(client):
    first, second = encode_grid(VALUES, **GEOMETRY), encode_grid([], **GEOMETRY)
    client.register_grid("prob", first)
    client.register_grid("prob", second)
    assert client.transaction()["staged"]["grid_bytes"] == len(second)
    assert client.abandon_transaction()["staged"]["grids"] == 0
    assert client.host.committed_grids() == {}


def test_a_module_cannot_exceed_its_total(tmp_path, monkeypatch):
    service = CTAMTransactionService(
        cells=[], manifests={"hailnet": _manifest(tmp_path, grids=("a", "b"))})
    payload = encode_grid(VALUES, **GEOMETRY)
    service.transactions["hailnet"].staged_grids["a"] = bytes(MAX_GRID_TOTAL_BYTES - len(payload))
    service.stage_grid("hailnet", "b", payload, valid_unix_ms=CYCLE_MS)  # exactly at the limit
    service.transactions["hailnet"].staged_grids["a"] += b"\0"
    with pytest.raises(APIError) as excinfo:
        service.stage_grid("hailnet", "b", payload, valid_unix_ms=CYCLE_MS)
    assert (excinfo.value.status, excinfo.value.limit) == (413, MAX_GRID_TOTAL_BYTES)


def test_a_contract_violation_revokes_staged_grids(tmp_path):
    service = CTAMTransactionService(cells=[], manifests={"hailnet": _manifest(tmp_path)})
    checkpoint = service.checkpoint()
    service.stage_grid("hailnet", "prob", encode_grid(VALUES, **GEOMETRY), valid_unix_ms=CYCLE_MS)
    service.commit("hailnet")
    service.revoke_after_contract_violation("hailnet", checkpoint)
    assert service.committed_grids() == {}


def test_sdk_skips_a_bad_grid_and_cell_data_still_commits(client, caplog):
    client.patch_stormcell(7, revision=0, operations=[
        {"op": "add", "path": "/modules/HailNet", "value": {"prob": 40}}])
    stale = encode_grid(VALUES, **{**GEOMETRY, "cycle_id": "20260805-115800"})
    with caplog.at_level(logging.WARNING):
        assert client.register_grid("prob", stale) is None
        assert client.register_grid("undeclared", encode_grid(VALUES, **GEOMETRY)) is None
    assert "time of this cycle" in caplog.text and "not declared" in caplog.text
    client.commit_transaction()
    assert client.host.cells["7"]["modules"]["HailNet"] == {"prob": 40}


def test_sdk_skips_grids_on_a_core_without_grid_support(client, monkeypatch, caplog):
    cycle = client.cycle()
    cycle["allowed_operations"].remove("publish_grids")
    monkeypatch.setattr(client, "cycle", lambda: cycle)
    monkeypatch.setattr(client, "_request", lambda *_a, **_k: pytest.fail("must not upload"))
    with caplog.at_level(logging.WARNING):
        assert client.register_grid("prob", encode_grid(VALUES, **GEOMETRY)) is None
    assert "does not accept grids" in caplog.text


# --- Manifest ----------------------------------------------------------------

BASE = """\
schema_version = 1
id = "hailnet"
name = "HailNet"
version = "1.0.0"
api_version = "1"
entrypoint = ["{python}", "main.py"]
requires = []
"""


def _parse(tmp_path, body):
    folder = tmp_path / "hailnet"
    folder.mkdir(exist_ok=True)
    (folder / "main.py").write_text("")
    (folder / "module.toml").write_text(BASE + body)
    return parse_manifest(folder / "module.toml")


def _grid(grid_id, description='"A grid"'):
    return f'\n[[grids]]\nid = "{grid_id}"\ndescription = {description}\n'


def test_grid_declarations_parse(tmp_path):
    ids = [f"g-{index}" for index in range(MAX_GRIDS_PER_MODULE)]
    manifest = _parse(tmp_path, "".join(map(_grid, ids)))
    assert [grid.grid_id for grid in manifest.grids] == ids
    assert _parse(tmp_path, _grid("a" * 64)).grids[0].description == "A grid"


@pytest.mark.parametrize("body,reason", [
    ("".join(_grid(f"g{i}") for i in range(MAX_GRIDS_PER_MODULE + 1)), "at most 4"),
    (_grid("a") * 2, "duplicated"),
    (_grid("Upper"), r"grids\[0\]\.id"),
    (_grid("a" * 65), r"grids\[0\]\.id"),
    (_grid("a/b"), r"grids\[0\]\.id"),
    (_grid(".."), r"grids\[0\]\.id"),
    ('\n[[grids]]\ndescription = "x"\n', r"grids\[0\]\.id"),
    ('\n[[grids]]\nid = "a"\n', "description"),
    (_grid("a", '""'), "description"),
    (_grid("a", '"bad\\u0001"'), "control"),
    (_grid("a") + 'units = "%"\n', "unknown field"),
    ('\n[grids]\nid = "a"\ndescription = "x"\n', "array of TOML tables"),
])
def test_bad_grid_declarations_make_the_module_invalid(tmp_path, body, reason):
    with pytest.raises(ManifestError, match=reason):
        _parse(tmp_path, body)


def test_core_requires_layer_grids_to_be_declared(tmp_path):
    document = {"schema": 1, "title": "HailNet", "layers": [
        {"id": "a", "kind": "grid", "grid": "prob", "label": "A", "units": "%"},
        {"id": "b", "kind": "grid", "grid": "other", "label": "B", "units": "%"}]}
    assert description_problems(_manifest(tmp_path), document) == [
        "ui.layers[1].grid is not declared in [[grids]]"]


# --- Storage -----------------------------------------------------------------

KEY = ("hailnet", "prob")


def _publish(root, cycle_id=CYCLE, grids=None, *, declared=(KEY,), max_age=360, warnings=None):
    collected = [] if warnings is None else warnings
    grid_store.publish_grids(
        root, cycle_id, grids or {}, declared=declared, max_age_minutes=max_age,
        warn=collected.append)
    if warnings is None:
        assert collected == []


def _timestamps(root, key=KEY):
    return json.loads((root.joinpath(*key) / "index.json").read_text())["timestamps"]


def test_a_declared_grid_without_files_has_an_empty_index(tmp_path):
    _publish(tmp_path)
    assert _timestamps(tmp_path) == []


def test_the_index_lists_exactly_the_files_on_disk(tmp_path):
    _publish(tmp_path, "20260805-115800", {KEY: b"old"})
    _publish(tmp_path, CYCLE, {KEY: b"new"})
    folder = tmp_path.joinpath(*KEY)
    (folder / ".20260805-120200.bin.gz.abc.part").write_bytes(b"partial write")
    (folder / "notes.txt").write_text("not a scan")
    assert (folder / f"{CYCLE}.bin.gz").read_bytes() == b"new"
    (folder / "20260805-115800.bin.gz").unlink()
    _publish(tmp_path, "20260805-120400")
    assert _timestamps(tmp_path) == [CYCLE]


def _age(path, minutes):
    old = time.time() - minutes * 60
    os.utime(path, (old, old))


def test_grids_expire_and_leave_the_index_first(tmp_path, monkeypatch):
    _publish(tmp_path, "20260805-055800", {KEY: b"old"})
    _publish(tmp_path, CYCLE, {KEY: b"new"})
    old = tmp_path.joinpath(*KEY) / "20260805-055800.bin.gz"
    _age(old, 361)
    _publish(tmp_path, max_age=None)
    assert old.exists()  # historical runs keep everything

    write = grid_store.atomic_write_json

    def check_file_still_there(*args, **kwargs):
        assert old.exists()
        return write(*args, **kwargs)

    monkeypatch.setattr(grid_store, "atomic_write_json", check_file_still_there)
    _publish(tmp_path)
    assert not old.exists()
    assert _timestamps(tmp_path) == [CYCLE]


def test_a_removed_grid_loses_its_index_and_then_its_files(tmp_path):
    _publish(tmp_path, CYCLE, {KEY: b"data"})
    folder = tmp_path.joinpath(*KEY)
    _publish(tmp_path, declared=())
    assert not (folder / "index.json").exists()
    assert (folder / f"{CYCLE}.bin.gz").exists()
    _age(folder / f"{CYCLE}.bin.gz", 361)
    _publish(tmp_path, declared=())
    assert not folder.exists()


def test_an_unknown_declaration_set_changes_no_listing(tmp_path):
    _publish(tmp_path, CYCLE, {KEY: b"data"})
    _publish(tmp_path, declared=None)
    assert _timestamps(tmp_path) == [CYCLE]


def test_one_failed_grid_does_not_affect_the_others(tmp_path):
    (tmp_path / "broken").write_text("a file where a directory belongs")
    warnings = []
    _publish(tmp_path, CYCLE, {("broken", "prob"): b"x", KEY: b"data"},
             declared=(("broken", "prob"), KEY), warnings=warnings)
    assert _timestamps(tmp_path) == [CYCLE]
    assert warnings and all("broken/prob" in warning for warning in warnings)


def test_cleanup_never_leaves_the_grid_root(tmp_path):
    outside = tmp_path / "outside"
    (outside / "prob").mkdir(parents=True)
    victim = outside / "prob" / "20200101-000000.bin.gz"
    victim.write_bytes(b"keep")
    _age(victim, 9999)
    root = tmp_path / "grids"
    root.mkdir()
    (root / "linked").symlink_to(outside)
    (root / "hailnet").mkdir()
    (root / "hailnet" / "prob").symlink_to(outside / "prob")
    _publish(root, declared=())
    assert victim.exists()


# --- Time budget -------------------------------------------------------------

def _run_result(module_id, seconds):
    return ModuleRunResult(module_id, "completed", seconds, 0, "", "")


def test_a_slow_module_set_only_logs_a_warning(caplog):
    with caplog.at_level(logging.WARNING):
        ExternalModuleRunner._warn_over_budget([_run_result("a", MODULE_TIME_BUDGET_SECONDS)])
        assert caplog.records == []
        ExternalModuleRunner._warn_over_budget([_run_result("a", 8.0), _run_result("b", 25.5)])
    [record] = caplog.records
    assert "took 33.5s, over the 30s budget" in record.getMessage()
    assert "b=25.5s, a=8.0s" in record.getMessage()


def test_modules_over_the_budget_still_run_and_complete(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr("EdgeWARN.ctam.runner.MODULE_TIME_BUDGET_SECONDS", 0)
    program = '''import os
from urllib.request import Request, urlopen
urlopen(Request(os.environ["CTAM_API_URL"] + "/transaction/commit", data=b"{}", method="POST",
                headers={"Authorization": "Bearer " + os.environ["CTAM_API_TOKEN"]}))
'''
    manifests = {}
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "main.py").write_text(program)
        manifests[name] = _manifest(tmp_path / name, module_id=name)
    runner = ExternalModuleRunner(catalog=_catalog(), cells=[], manifests=manifests)
    with caplog.at_level(logging.WARNING):
        assert [result.state for result in runner.run()] == ["completed", "completed"]
    assert len([r for r in caplog.records if "over the 0s budget" in r.getMessage()]) == 1


def test_header_check_reports_the_uncompressed_limit():
    payload = _patched(encode_grid(VALUES, **GEOMETRY), rows=8192, cols=4096)
    assert read_grid_header(payload).rows * 4096 == MAX_GRID_VALUE_BYTES
