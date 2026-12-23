"""Lifecycle and HTTP transport for the private loopback CTAM API."""

from __future__ import annotations

import json
import logging
import secrets
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

from ..limits import (
    API_VERSION,
    MAX_GRID_FILE_BYTES,
    MAX_REQUEST_BODY_BYTES,
    STREAM_CHUNK_BYTES,
    SUPPORTED_API_VERSIONS,
)
from .models import APIError
from .service import CTAMReadService

_PREFIX = "/internal/ctam/v1"
_LOG = logging.getLogger(__name__)
_MAX_DISCARDED_BYTES = 4 * MAX_GRID_FILE_BYTES
_DISCARD_TIMEOUT_SECONDS = 2


def _handle_health(handler, module_id, _query):
    return handler.server.ctam_service.health()


def _handle_cycle(handler, module_id, _query):
    return handler.server.ctam_service.cycle(module_id)


def _handle_files(handler, module_id, _query):
    return handler.server.ctam_service.files(module_id)


def _handle_requirements(handler, module_id, _query):
    return handler.server.ctam_service.requirements(module_id)


def _handle_stormcells(handler, module_id, _query):
    return handler.server.ctam_service.stormcells(module_id)


def _handle_transaction(handler, module_id, _query):
    return handler.server.ctam_service.transaction(module_id)


def _handle_validate_transaction(handler, module_id, _query):
    return handler.server.ctam_service.validate_transaction(module_id)


def _handle_commit_transaction(handler, module_id, _query):
    return handler.server.ctam_service.commit_transaction(
        module_id, idempotency_key=handler.headers.get("Idempotency-Key"))


def _handle_abandon_transaction(handler, module_id, _query):
    return handler.server.ctam_service.abandon_transaction(module_id)


def _handle_stage_alert(handler, module_id, _query):
    return handler.server.ctam_service.stage_alert(module_id, handler._body())


def _handle_stage_stormcell(handler, module_id, route, _query):
    body = handler._body()
    return handler.server.ctam_service.stage_stormcell(
        module_id, unquote(route.rsplit("/", 1)[1]),
        revision=body.get("revision"), operations=body.get("operations"))


def _handle_stormcell(handler, module_id, route, _query):
    return handler.server.ctam_service.stormcell(
        module_id, unquote(route.rsplit("/", 1)[1]))


def _handle_stage_route(handler, module_id, route, _query):
    raw_route_id = route[len("/routes/"):]
    if not raw_route_id or "/" in raw_route_id:
        raise APIError("not_found", "route was not found", 404)
    route_id = unquote(raw_route_id)
    if "/" in route_id or "\\" in route_id or unquote(route_id) != route_id:
        raise APIError("invalid_patch", "route id must be one safe decoded path segment", 400)
    return handler.server.ctam_service.stage_route(module_id, route_id, handler._body())


def _handle_stage_grid(handler, module_id, route, _query):
    # The declared-grid lookup rejects any id that is not a plain segment.
    return handler.server.ctam_service.stage_grid(
        module_id, unquote(route[len("/grids/"):]), handler._raw_body())


def _handle_stage_history(handler, module_id, route, _query):
    cell_part, timestamp = route[len("/cells/"):].split("/entries/", 1)
    body = handler._body()
    return handler.server.ctam_service.stage_history(
        module_id, unquote(cell_part), unquote(timestamp),
        revision=body.get("revision"), operations=body.get("operations"))


def _handle_history(handler, module_id, route, query):
    return handler.server.ctam_service.history(
        module_id, unquote(route.rsplit("/", 1)[1]),
        limit=int(query.get("limit", ["5"])[0]), since=query.get("since", [None])[0])


def _handle_file_content(handler, module_id, route, _query):
    file_id = unquote(route[len("/files/"):-len("/content")])
    return handler._send_content(module_id, file_id)


def _handle_file_descriptor(handler, module_id, route, _query):
    return handler.server.ctam_service.descriptor(
        module_id, unquote(route[len("/files/"):]))


# Exact routes keyed by (method, route). Callables receive the request handler,
# the authenticated module id, and the parsed query string.
_EXACT_ROUTES = {
    ("GET", "/health"): _handle_health,
    ("GET", "/cycle"): _handle_cycle,
    ("GET", "/files"): _handle_files,
    ("GET", "/requirements"): _handle_requirements,
    ("POST", "/requirements/check"): _handle_requirements,
    ("GET", "/stormcells"): _handle_stormcells,
    ("GET", "/transaction"): _handle_transaction,
    ("POST", "/transaction/validate"): _handle_validate_transaction,
    ("POST", "/transaction/commit"): _handle_commit_transaction,
    ("DELETE", "/transaction"): _handle_abandon_transaction,
    ("POST", "/alerts"): _handle_stage_alert,
}

# Prefix routes checked in order; the first (method, predicate, route) match wins.
_PREFIX_ROUTES = (
    ("PATCH", lambda route: route.startswith("/stormcells/"), _handle_stage_stormcell),
    ("GET", lambda route: route.startswith("/stormcells/"), _handle_stormcell),
    ("PUT", lambda route: route.startswith("/routes/"), _handle_stage_route),
    ("PUT", lambda route: route.startswith("/grids/"), _handle_stage_grid),
    ("PATCH", lambda route: route.startswith("/cells/") and "/entries/" in route,
     _handle_stage_history),
    ("GET", lambda route: route.startswith("/cells/"), _handle_history),
    ("GET", lambda route: route.startswith("/files/") and route.endswith("/content"),
     _handle_file_content),
    ("GET", lambda route: route.startswith("/files/"), _handle_file_descriptor),
)


class _CTAMHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying the cycle service and module tokens."""

    def __init__(self, address, *, service: CTAMReadService, tokens: dict[str, str]) -> None:
        super().__init__(address, _CTAMRequestHandler)
        self.ctam_service = service
        self.ctam_tokens = tokens


class _CTAMRequestHandler(BaseHTTPRequestHandler):
    server_version = "EdgeWARNCTAM/1"
    _body_refused = False

    @property
    def _service(self) -> CTAMReadService:
        return self.server.ctam_service

    def log_message(self, _format, *_args):
        return  # Authorization headers and module payloads are never logged.

    def _envelope(self, module_id, request_id, data, errors):
        return {
            "api_version": API_VERSION,
            "cycle_id": self._service.catalog.cycle_id if module_id else None,
            "module_id": module_id,
            "request_id": request_id,
            "data": data,
            "errors": errors,
        }

    def _send_json(self, status, payload):
        encoded = json.dumps(payload, allow_nan=False, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _raw_body(self):
        return self.rfile.read(int(self.headers.get("Content-Length", "0")))

    def _body(self):
        raw = self._raw_body()
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise APIError("invalid_patch", "request body must be JSON", 400) from exc

    def _auth(self, request_id):
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            raise APIError("authentication_failed", "a valid bearer token is required", 401)
        token = header[7:]
        for module_id, expected in self.server.ctam_tokens.items():
            if secrets.compare_digest(token, expected):
                return module_id
        raise APIError("authentication_failed", "a valid bearer token is required", 401)

    def _validate_request(self):
        requested_version = self.headers.get("X-CTAM-API-Version")
        if requested_version is not None and requested_version not in SUPPORTED_API_VERSIONS:
            raise APIError("unsupported_version", "requested CTAM API version is unsupported", 426)
        split = urlsplit(self.path)
        if not split.path.startswith(_PREFIX):
            raise APIError("not_found", "route was not found", 404)
        route = split.path[len(_PREFIX):]
        # Only a grid file may be larger than an ordinary request.
        limit = (MAX_GRID_FILE_BYTES if self.command == "PUT" and route.startswith("/grids/")
                 else MAX_REQUEST_BODY_BYTES)
        content_length = int(self.headers.get("Content-Length", "0"))
        if content_length < 0:
            raise APIError("invalid_patch", "Content-Length is invalid", 400)
        if content_length > limit:
            self._body_refused = True
            raise APIError(
                "request_too_large", "request body exceeds the CTAM API limit",
                413, limit=limit)
        return route, parse_qs(split.query)

    def _discard_body(self):
        """Read past a refused body, so that the client gets to see the error.

        Closing a socket with unread data resets the connection, and a client that
        is still sending then reports a broken pipe instead of the response.
        """
        remaining = min(int(self.headers.get("Content-Length", "0")), _MAX_DISCARDED_BYTES)
        self.connection.settimeout(_DISCARD_TIMEOUT_SECONDS)
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(STREAM_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass  # The response is already sent; the client may simply be gone.

    def _dispatch(self, module_id, route, query):
        handler = _EXACT_ROUTES.get((self.command, route))
        if handler is not None:
            return handler(self, module_id, query)
        for method, matches, prefix_handler in _PREFIX_ROUTES:
            if self.command == method and matches(route):
                return prefix_handler(self, module_id, route, query)
        raise APIError("not_found", "route was not found", 404)

    def _handle(self):
        request_id = secrets.token_urlsafe(12).replace("-", "_")
        module_id = None
        status = 500
        try:
            module_id = self._auth(request_id)
            route, query = self._validate_request()
            result = self._dispatch(module_id, route, query)
            if isinstance(result, _ContentResponse):
                status = result.status
                return
            status = 200
            self._send_json(status, self._envelope(module_id, request_id, result, []))
        except APIError as error:
            status = error.status
            self._send_json(status, self._envelope(module_id, request_id, None, [error.as_dict()]))
            if self._body_refused:
                self._discard_body()
        except (TypeError, ValueError):
            error = APIError("invalid_patch", "request parameters are invalid", 400)
            status = error.status
            self._send_json(status, self._envelope(module_id, request_id, None, [error.as_dict()]))
        except Exception:
            error = APIError("internal_error", "internal CTAM API error", 500)
            status = error.status
            self._send_json(status, self._envelope(module_id, request_id, None, [error.as_dict()]))
        finally:
            # Never log headers, query values, payloads, host paths, or
            # exception text: any of them could contain module secrets.
            _LOG.info(
                "ctam_api_request cycle_id=%s module_id=%s request_id=%s method=%s status=%s",
                self._service.catalog.cycle_id, module_id, request_id, self.command, status,
            )

    def _send_content(self, module_id, file_id):
        path, media_type, size = self._service.content(module_id, file_id)
        start, end, status = 0, size - 1, HTTPStatus.OK
        raw_range = self.headers.get("Range")
        if raw_range:
            start, end, status = self._parse_range(raw_range, size, file_id)
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", media_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with path.open("rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining:
                chunk = handle.read(min(STREAM_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)
        return _ContentResponse(int(status))

    def _parse_range(self, raw_range, size, file_id):
        if not raw_range.startswith("bytes=") or "," in raw_range:
            raise APIError("invalid_patch", "only one byte range is supported", 416, file_id)
        left, _, right = raw_range[6:].partition("-")
        if not left and not right:
            raise APIError("invalid_patch", "byte range is invalid", 416, file_id)
        if left:
            start = int(left)
        else:
            start = max(0, size - int(right))
        if right:
            end = int(right)
        else:
            end = size - 1
        if start < 0 or start >= size or end < start:
            raise APIError("invalid_patch", "byte range is unsatisfiable", 416, file_id)
        return start, min(end, size - 1), HTTPStatus.PARTIAL_CONTENT

    do_GET = _handle
    do_POST = _handle
    do_PUT = _handle
    do_PATCH = _handle
    do_DELETE = _handle


class _ContentResponse:
    """Marker returned after a streamed file response has been sent."""

    __slots__ = ("status",)

    def __init__(self, status: int) -> None:
        self.status = status


class LoopbackCTAMServer:
    """Start a short-lived server bound exclusively to ``127.0.0.1``."""

    def __init__(self, service: CTAMReadService, *, tokens: dict[str, str] | None = None) -> None:
        self.service = service
        self.tokens = dict(tokens or {module_id: secrets.token_urlsafe(32) for module_id in service._manifests})
        self._httpd: _CTAMHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def token_for(self, module_id: str) -> str:
        return self.tokens[module_id]

    @property
    def url(self) -> str:
        if self._httpd is None:
            raise RuntimeError("CTAM API server is not running")
        return f"http://127.0.0.1:{self._httpd.server_port}{_PREFIX}"

    def start(self) -> "LoopbackCTAMServer":
        if self._httpd is not None:
            return self
        self._httpd = _CTAMHTTPServer(
            ("127.0.0.1", 0), service=self.service, tokens=self.tokens)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, name="ctam-api", daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *_args):
        self.close()
