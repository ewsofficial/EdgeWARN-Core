from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import pytest

import util.file as fs
from EdgeWARN.ctam.discovery import STATE_DISCOVERED, DiscoveredModule, DiscoveryResult
from EdgeWARN.ctam.manifest import ModuleManifest, ModuleRequirement, ModuleWrite, PublicRoute, Selector
from EdgeWARN.ctam.readiness import CatalogFile, CTAMCycleCatalog, READY
from EdgeWARN.ctam.run import _run_external_modules
from EdgeWARN.ctam.runner import ExternalModuleRunner
from tests.core.ctam.test_readiness import STATUS_SCHEMA, check_schema


def _manifest(tmp_path: Path, module_id: str, program: str, *, timeout=1):
    folder = tmp_path / module_id; folder.mkdir(); (folder / "main.py").write_text(program)
    return ModuleManifest(
        module_id=module_id, name="Runner" + module_id, version="1.0.0", api_version="1",
        enabled=True, required=False, scope="stormcells", entrypoint=("{python}", "main.py"),
        timeout_seconds=timeout, after=(),
        requires=(ModuleRequirement(Selector("stormcells.current", "stormcells", None, None, "current"), True, None, None),),
        writes=(ModuleWrite("stormcells.current", "/features/*/modules/Runner" + module_id),),
        directory=folder, manifest_path=folder / "module.toml",
    )


def _catalog():
    return CTAMCycleCatalog("20260805-120000", "2026-08-05T12:00:00+00:00", False, 1, (CatalogFile("stormcells:current", "stormcells", None, None, "current", "", True, True, READY, None, None, "application/json", None),))


def test_runner_isolates_noncommitting_crashing_and_timed_out_modules(tmp_path):
    manifests = {
        "no_commit": _manifest(tmp_path, "no_commit", "print('hello')"),
        "crash": _manifest(tmp_path, "crash", "raise RuntimeError('boom')"),
        "hang": _manifest(tmp_path, "hang", "import time; time.sleep(5)", timeout=1),
    }
    results = ExternalModuleRunner(catalog=_catalog(), cells=[{"id": "7"}], manifests=manifests).run()
    assert [item.state for item in results] == ["failed", "failed", "timed_out"]
    assert results[0].reason == "module exited without committing"


COMMIT = '''import json, os, sys, time
from urllib.request import Request, urlopen
def call(method, path, body):
    urlopen(Request(os.environ["CTAM_API_URL"]+path, data=json.dumps(body).encode(), method=method,
                    headers={"Authorization":"Bearer "+os.environ["CTAM_API_TOKEN"]}))
call("PATCH", "/stormcells/7", {"revision":0,"operations":[{"op":"add","path":"/modules/Runnerlate","value":1}]})
call("PUT", "/routes/summary", {"ok":True})
call("POST", "/transaction/commit", {})
'''


@pytest.mark.parametrize("end, state", [("sys.exit(1)", "failed"), ("time.sleep(30)", "timed_out")])
def test_runner_revokes_work_committed_before_a_failure(tmp_path, end, state):
    manifest = replace(_manifest(tmp_path, "late", COMMIT + end, timeout=2),
                       public_routes=(PublicRoute("summary", "Summary"),))
    runner = ExternalModuleRunner(catalog=_catalog(), cells=[{"id": "7"}], manifests={"late": manifest})
    assert runner.run()[0].state == state
    assert runner.transactions.cells["7"] == {"id": "7"}
    assert runner.transactions.committed_routes() == {}


@pytest.mark.skipif(os.name != "posix", reason="needs process groups")
def test_runner_kills_children_a_module_leaves_behind(tmp_path):
    program = '''import subprocess, sys
print(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid)
'''
    manifest = _manifest(tmp_path, "parent", program, timeout=5)
    result = ExternalModuleRunner(catalog=_catalog(), cells=[{"id": "7"}], manifests={"parent": manifest}).run()[0]
    child = int(result.stdout)
    deadline = time.monotonic() + 5
    while _is_running(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _is_running(child)


def _is_running(pid):
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
    return bool(state.strip()) and not state.startswith("Z")


def test_runner_exposes_predecessor_working_revision_to_committing_module(tmp_path):
    program = '''import json, os
from urllib.request import Request, urlopen
base=os.environ["CTAM_API_URL"]; headers={"Authorization":"Bearer "+os.environ["CTAM_API_TOKEN"],"X-CTAM-API-Version":"1","Content-Type":"application/json"}
cell=json.loads(urlopen(Request(base+"/stormcells/7",headers=headers)).read())["data"]
body=json.dumps({"revision":cell["revision"],"operations":[{"op":"add","path":"/modules/Runnerok","value":{"ran":True}}]}).encode()
urlopen(Request(base+"/stormcells/7",data=body,method="PATCH",headers=headers))
urlopen(Request(base+"/transaction/commit",data=b"{}",method="POST",headers=headers))
'''
    manifest = _manifest(tmp_path, "ok", program)
    runner = ExternalModuleRunner(catalog=_catalog(), cells=[{"id": "7"}], manifests={"ok": manifest})
    assert runner.run()[0].state == "completed"
    assert runner.transactions.cells["7"]["modules"]["Runnerok"] == {"ran": True}


def test_runner_drains_and_bounds_noisy_child_output(tmp_path):
    manifest = _manifest(tmp_path, "noisy", "print('x' * 200000)")
    result = ExternalModuleRunner(catalog=_catalog(), cells=[{"id": "7"}], manifests={"noisy": manifest}).run()[0]
    assert result.state == "failed"
    assert result.stdout.endswith("[output truncated]")
    assert len(result.stdout.encode()) <= 65_536 + len("\n[output truncated]")


def _run_cycle(tmp_path, monkeypatch, *manifests):
    """One production pass over external modules; returns its result and status record."""
    monkeypatch.setattr(fs, "DATA_DIR", tmp_path / "data")
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps({"features": []}))
    discovered = DiscoveryResult(tmp_path, True, tuple(
        DiscoveredModule(item.module_id, item.directory, item, STATE_DISCOVERED, None)
        for item in manifests))
    result = _run_external_modules(
        [{"id": "7"}], "20260805-120000", str(snapshot), None, frozen_discovery=discovered)
    status = tmp_path / "data" / "ctam" / "cycles" / "20260805-120000" / "status.json"
    return result, json.loads(status.read_text())


def test_a_failed_required_module_does_not_discard_other_modules(tmp_path, monkeypatch):
    good = replace(_manifest(tmp_path, "late", COMMIT, timeout=5),
                   public_routes=(PublicRoute("summary", "Summary"),))
    required = replace(_manifest(tmp_path, "must", "raise SystemExit(3)"), required=True)
    (cells, _, results, routes, _), status = _run_cycle(tmp_path, monkeypatch, good, required)
    assert [item.state for item in results] == ["completed", "failed"]
    assert cells[0]["modules"] == {"Runnerlate": 1}
    assert routes == {"late": {"summary": {"ok": True}}}
    assert status["state"] == "failed"


def test_status_record_says_why_a_module_failed(tmp_path, monkeypatch):
    _, status = _run_cycle(tmp_path, monkeypatch, _manifest(tmp_path, "bad", "raise SystemExit(3)"))
    entry = status["modules"]["bad"]
    assert (entry["state"], entry["error"]) == ("failed", "module exited nonzero")
    assert entry["duration_ms"] > 0
    check_schema(STATUS_SCHEMA, status, "status record")
