"""Out-of-process execution for discovered external CTAM modules."""
from __future__ import annotations

import contextlib
import logging
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Mapping, Sequence

from common.config.overlay import inherited_process_path
from util.runtime.process_identity import set_parent_death_signal

from .api import CTAMReadService, LoopbackCTAMServer
from .limits import MODULE_TIME_BUDGET_SECONDS
from .manifest import ModuleManifest
from .readiness import CTAMCycleCatalog, evaluate_requirements
from .transaction import CTAMTransactionService

MAX_CAPTURE_BYTES = 65_536
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModuleRunResult:
    module_id: str
    state: str
    duration_seconds: float
    returncode: int | None
    stdout: str
    stderr: str
    reason: str | None = None


def _result(module_id: str, state: str, started: float, returncode: int | None,
            stdout: str, stderr: str, reason: str | None = None) -> ModuleRunResult:
    return ModuleRunResult(
        module_id=module_id,
        state=state,
        duration_seconds=time.monotonic() - started,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        reason=reason,
    )


class ExternalModuleRunner:
    """Run a fixed, discovered manifest list without a shell or broad cleanup."""

    def __init__(
        self,
        *,
        catalog: CTAMCycleCatalog,
        cells: Sequence[dict],
        manifests: Mapping[str, ModuleManifest],
        histories: Mapping[str, Sequence[dict]] | None = None,
    ) -> None:
        self.catalog = catalog
        self.manifests = dict(manifests)
        self.transactions = CTAMTransactionService(
            cells=cells, histories=histories, manifests=self.manifests)
        self.service = CTAMReadService(
            catalog=catalog, cells=cells, manifests=self.manifests,
            transactions=self.transactions)

    @staticmethod
    def _argv(manifest: ModuleManifest) -> list[str]:
        return [sys.executable if arg == "{python}" else arg for arg in manifest.entrypoint]

    @staticmethod
    def _capture(data: bytes | None) -> str:
        data = data or b""
        suffix = b"\n[output truncated]" if len(data) > MAX_CAPTURE_BYTES else b""
        return (data[:MAX_CAPTURE_BYTES] + suffix).decode("utf-8", "replace")

    @staticmethod
    def _communicate(
        process: subprocess.Popen, timeout: float
    ) -> tuple[bool, bytes, bytes]:
        """Wait for the process, terminating then killing it on timeout.

        Returns ``(timed_out, stdout, stderr)``.
        """
        try:
            stdout, stderr = process.communicate(timeout=timeout)
            return False, stdout, stderr
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                stdout, stderr = process.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    stdout, stderr = process.communicate(timeout=2)
                except subprocess.TimeoutExpired as exc:
                    stdout, stderr = exc.output or b"", exc.stderr or b""
                    if process.stdout:
                        process.stdout.close()
                    if process.stderr:
                        process.stderr.close()
            return True, stdout, stderr

    def _run_module(self, module_id: str, manifest: ModuleManifest, server) -> ModuleRunResult:
        started = time.monotonic()
        env = {
            "PATH": inherited_process_path(),
            "CTAM_API_URL": server.url,
            "CTAM_API_TOKEN": server.token_for(module_id),
            "CTAM_CYCLE_ID": self.catalog.cycle_id,
            "CTAM_MODULE_ID": module_id,
        }
        try:
            process = subprocess.Popen(
                self._argv(manifest), cwd=manifest.directory, env=env,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True,
                # The launcher signals Core's group, which no longer holds the module.
                preexec_fn=set_parent_death_signal if os.name == "posix" else None)
            try:
                timed_out, stdout, stderr = self._communicate(
                    process, manifest.timeout_seconds)
            finally:
                if os.name == "posix":
                    # Children that the module left behind must not outlive it.
                    with contextlib.suppress(OSError):
                        os.killpg(process.pid, signal.SIGKILL)
            captured_out, captured_err = self._capture(stdout), self._capture(stderr)
            if timed_out:
                return _result(
                    module_id, "timed_out", started, process.returncode,
                    captured_out, captured_err, "module exceeded manifest timeout")
            violations = self.service.contract_violations(module_id)
            if violations:
                return _result(
                    module_id, "failed", started, process.returncode,
                    captured_out, captured_err,
                    "undeclared input access: " + ", ".join(violations)
                    + "; add matching [[requires]] selectors and restart",
                )
            if process.returncode != 0:
                return _result(
                    module_id, "failed", started, process.returncode,
                    captured_out, captured_err, "module exited nonzero")
            if not self.transactions.transactions[module_id].sealed:
                return _result(
                    module_id, "failed", started, process.returncode,
                    captured_out, captured_err, "module exited without committing")
            return _result(
                module_id, "completed", started, process.returncode,
                captured_out, captured_err)
        except OSError as exc:
            return _result(
                module_id, "failed", started, None, "", "", f"launch failed: {exc}")

    def run(self) -> tuple[ModuleRunResult, ...]:
        results: list[ModuleRunResult] = []
        with LoopbackCTAMServer(self.service) as server:
            for module_id, manifest in self.manifests.items():
                evaluation = evaluate_requirements(manifest, self.catalog)
                if not evaluation["satisfied"]:
                    results.append(ModuleRunResult(
                        module_id=module_id,
                        state="skipped_missing_requirements",
                        duration_seconds=0.0,
                        returncode=None,
                        stdout="",
                        stderr="",
                        reason="declared requirements are not satisfied",
                    ))
                    continue
                checkpoint = self.transactions.checkpoint()
                result = self._run_module(module_id, manifest, server)
                if result.state != "completed":
                    # It may have committed before it failed, or still have a child.
                    self.transactions.revoke_after_contract_violation(module_id, checkpoint)
                results.append(result)
        self._warn_over_budget(results)
        return tuple(results)

    @staticmethod
    def _warn_over_budget(results: Sequence[ModuleRunResult]) -> None:
        """Report a slow module set. No module is stopped or skipped for it."""
        total = sum(result.duration_seconds for result in results)
        if total <= MODULE_TIME_BUDGET_SECONDS:
            return
        slowest = sorted(results, key=lambda result: result.duration_seconds, reverse=True)
        _LOG.warning(
            "CTAM external modules took %.1fs, over the %ds budget per cycle: %s",
            total, MODULE_TIME_BUDGET_SECONDS,
            ", ".join(f"{result.module_id}={result.duration_seconds:.1f}s" for result in slowest))
