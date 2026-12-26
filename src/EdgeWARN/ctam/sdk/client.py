"""stdlib-only client; deliberately imports no EdgeWARN implementation code."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from .grid import GridError, check_grid, cycle_unix_ms
from .ui_description import UI_ROUTE_ID, ui_description_problems

_LOG = logging.getLogger(__name__)
# Core refused this one item. The transaction is still open, so a module can go
# on to commit its cell data.
_ITEM_REJECTED = frozenset({400, 403, 413})


def _summary(problems):
    return "; ".join(problems[:5]) + ("; ..." if len(problems) > 5 else "")


class CTAMAPIError(RuntimeError):
    def __init__(self, status: int, payload: dict):
        self.status, self.payload = status, payload
        super().__init__(payload.get("errors", [{}])[0].get("message", "CTAM API request failed"))


class CTAMClient:
    def __init__(self, url: str, token: str):
        self.url, self.token = url.rstrip("/"), token

    @classmethod
    def from_environment(cls):
        return cls(os.environ["CTAM_API_URL"], os.environ["CTAM_API_TOKEN"])

    def _request(self, path: str, *, headers=None, raw=False, method=None, payload=None,
                 body=None):
        data = body if body is not None else (json.dumps(payload, allow_nan=False, separators=(",", ":")).encode()
                if payload is not None else None)
        request_headers = {
            "Authorization": f"Bearer {self.token}",
            "X-CTAM-API-Version": "1",
        }
        if data:
            request_headers["Content-Type"] = (
                "application/octet-stream" if body is not None else "application/json")
        request_headers.update(headers or {})
        request = Request(self.url + path, data=data, method=method, headers=request_headers)
        try:
            with urlopen(request, timeout=30) as response:
                return response.read() if raw else json.loads(response.read())["data"]
        except HTTPError as error:
            try:
                payload = json.loads(error.read())
            except Exception:
                payload = {"errors": [{"message": "CTAM API request failed"}]}
            raise CTAMAPIError(error.code, payload) from error

    def health(self):
        return self._request("/health")

    def cycle(self):
        return self._request("/cycle")

    def files(self):
        return self._request("/files")["files"]

    def file(self, file_id):
        return self._request("/files/" + quote(file_id, safe=""))

    def requirements(self):
        return self._request("/requirements")

    def check_requirements(self):
        request = Request(
            self.url + "/requirements/check", method="POST",
            headers={
                "Authorization": f"Bearer {self.token}",
                "X-CTAM-API-Version": "1",
                "Content-Length": "0",
            })
        with urlopen(request, timeout=30) as response:
            return json.loads(response.read())["data"]

    def stormcells(self):
        return self._request("/stormcells")

    def stormcell(self, cell_id):
        return self._request("/stormcells/" + quote(str(cell_id), safe=""))

    def history(self, cell_id, *, limit=None, since=None):
        query = {
            key: value
            for key, value in {"limit": limit, "since": since}.items()
            if value is not None
        }
        suffix = "?" + urlencode(query) if query else ""
        return self._request("/cells/" + quote(str(cell_id), safe="") + suffix)

    def content(self, file_id, *, byte_range=None):
        headers = {"Range": f"bytes={byte_range}"} if byte_range else None
        return self._request(
            "/files/" + quote(file_id, safe="") + "/content",
            headers=headers, raw=True)

    def materialize(self, file_id, *, directory=None) -> Path:
        target_dir = Path(directory) if directory else Path(tempfile.mkdtemp(prefix="ctam-module-"))
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / "artifact"
        target.write_bytes(self.content(file_id))
        return target

    def patch_stormcell(self, cell_id, *, revision, operations):
        return self._request(
            "/stormcells/" + quote(str(cell_id), safe=""), method="PATCH",
            payload={"revision": revision, "operations": operations})

    def patch_history(self, cell_id, timestamp, *, revision, operations):
        return self._request(
            "/cells/" + quote(str(cell_id), safe="") + "/entries/"
            + quote(str(timestamp), safe=""),
            method="PATCH",
            payload={"revision": revision, "operations": operations})

    def transaction(self):
        return self._request("/transaction")

    def abandon_transaction(self):
        return self._request("/transaction", method="DELETE")

    def validate_transaction(self):
        return self._request("/transaction/validate", method="POST", payload={})

    def commit_transaction(self, *, idempotency_key=None):
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._request(
            "/transaction/commit", method="POST", payload={}, headers=headers)

    def stage_alert(self, payload):
        return self._request("/alerts", method="POST", payload=payload)

    def register_route(self, route_id, payload):
        if route_id == UI_ROUTE_ID:
            # Upload anyway: this module may predate the reserved id. A display
            # description belongs in register_ui(), which skips an invalid one.
            problems = ui_description_problems(payload)
            if problems:
                _LOG.warning(
                    "route 'ui' is reserved for a display description and a later "
                    "Core will reject this payload: %s", _summary(problems))
        return self._request(
            "/routes/" + quote(str(route_id), safe=""), method="PUT", payload=payload)

    def register_ui(self, description):
        """Check the display description, then stage it on the ``ui`` route.

        Returns ``None`` instead of raising when the description is invalid or
        Core refuses it: the reason is logged, that item is skipped, and the
        module can still commit its cell data.
        """
        problems = ui_description_problems(description)
        if problems:
            _LOG.warning("display description not uploaded: %s", _summary(problems))
            return None
        try:
            return self.register_route(UI_ROUTE_ID, description)
        except (TypeError, ValueError) as error:
            _LOG.warning("display description not uploaded: %s", error)
        except CTAMAPIError as error:
            if error.status not in _ITEM_REJECTED:
                raise
            _LOG.warning("display description refused by Core: %s", error)
        return None

    def register_grid(self, grid_id, payload):
        """Check one ``encode_grid()`` file, then stage it for a declared grid.

        Returns ``None`` instead of raising when this Core has no grid support,
        the file is invalid, or Core refuses it: the reason is logged, that grid
        is skipped, and the module can still commit its other data.
        """
        cycle = self.cycle()
        if "publish_grids" not in cycle["allowed_operations"]:
            _LOG.warning("grid %r not uploaded: this Core does not accept grids", grid_id)
            return None
        try:
            check_grid(payload, valid_unix_ms=cycle_unix_ms(cycle["cycle_id"]))
        except GridError as error:
            _LOG.warning("grid %r not uploaded: %s", grid_id, error)
            return None
        try:
            return self._request(
                "/grids/" + quote(str(grid_id), safe=""), method="PUT", body=payload)
        except CTAMAPIError as error:
            if error.status not in _ITEM_REJECTED:
                raise
            _LOG.warning("grid %r refused by Core: %s", grid_id, error)
        return None
