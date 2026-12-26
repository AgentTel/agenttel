"""OTLP/HTTP body decoding and response encoding.

OpenTelemetry SDKs default to OTLP/HTTP with protobuf bodies, often gzip
compressed; some send OTLP/JSON. The ingest handlers validate one set of
Pydantic models (``models/otlp.py``, which follow OTLP/JSON), so ``OtlpRoute``
turns any protobuf or gzip body into OTLP/JSON before the handler sees it,
and answers in the request's encoding:

    request ─▶ ingest key (verify_ingest_api_key) ─▶ 401/429 with the body unread
            ─▶ body read up to MAX_BODY_BYTES ─────▶ 413 past it, as declared or as read
            ─▶ JSON, uncompressed ───────────────────────────────────▶ handler (unchanged)
            ─▶ protobuf and/or gzip ──decode_otlp_request──▶ OTLP/JSON ──▶ handler
                                                                             │
               protobuf reply ◀──encode_otlp_response── JSON reply ◀─────────┘

FastAPI reads a route's body before it resolves the route's dependencies, so the key is checked
here, before that, and the route's own Depends(verify_ingest_api_key) gets the context found
here. Every route of an ``OtlpRoute`` router is an ingest route, /api/ingest/spans included.
Handlers keep their typed body, so OpenAPI keeps documenting the JSON schema.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import zlib
from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import Response
from fastapi.routing import APIRoute
from google.protobuf.json_format import MessageToDict
from google.protobuf.message import DecodeError, Message
from opentelemetry.proto.collector.logs.v1 import logs_service_pb2
from opentelemetry.proto.collector.metrics.v1 import metrics_service_pb2
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2

from agenttel_server.middleware.ingest_auth import INGEST_KEY_HEADER, verify_ingest_api_key

PROTOBUF = "application/x-protobuf"
JSON = "application/json"

# Largest body accepted, as sent and after decompression (which also bounds a gzip bomb).
MAX_BODY_BYTES = 16 * 1024 * 1024

# Bytes fields holding trace/span ids: OTLP/JSON writes them as hex, while
# MessageToDict writes every bytes field as base64.
_ID_FIELDS = frozenset({"traceId", "spanId", "parentSpanId"})

# Each OTLP/HTTP path: its request and response messages.
OTLP_SIGNALS: dict[str, tuple[type[Message], type[Message]]] = {
    "/v1/traces": (
        trace_service_pb2.ExportTraceServiceRequest,
        trace_service_pb2.ExportTraceServiceResponse,
    ),
    "/v1/metrics": (
        metrics_service_pb2.ExportMetricsServiceRequest,
        metrics_service_pb2.ExportMetricsServiceResponse,
    ),
    "/v1/logs": (
        logs_service_pb2.ExportLogsServiceRequest,
        logs_service_pb2.ExportLogsServiceResponse,
    ),
}

# openapi_extra for an OTLP route: protobuf as a second request media type.
PROTOBUF_BODY_DOC: dict[str, Any] = {
    "requestBody": {
        "content": {PROTOBUF: {"schema": {"type": "string", "format": "binary"}}},
    },
}


def _media_type(request: Request) -> str:
    """The Content-Type without parameters; JSON when absent (FastAPI's default)."""
    raw = request.headers.get("content-type", "")
    return raw.split(";", 1)[0].strip().lower() or JSON


def is_protobuf(request: Request) -> bool:
    return _media_type(request) == PROTOBUF


def _content_encoding(request: Request) -> str:
    return request.headers.get("content-encoding", "").strip().lower()


def _gunzip(body: bytes) -> bytes:
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = decompressor.decompress(body, MAX_BODY_BYTES + 1)
    except zlib.error as exc:
        raise HTTPException(status_code=400, detail=f"Invalid gzip body: {exc}") from exc
    if len(out) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Decompressed body exceeds 16 MB")
    if not decompressor.eof:
        raise HTTPException(status_code=400, detail="Invalid gzip body: truncated stream")
    return out


def _ids_to_hex(node: Any) -> None:
    """Rewrite base64 trace/span ids to lowercase hex, in place, at any depth."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _ID_FIELDS and isinstance(value, str):
                # Not base64: leave it for validation to judge.
                with contextlib.suppress(binascii.Error, ValueError):
                    node[key] = base64.b64decode(value, validate=True).hex()
            else:
                _ids_to_hex(value)
    elif isinstance(node, list):
        for item in node:
            _ids_to_hex(item)


def _too_large() -> HTTPException:
    return HTTPException(status_code=413, detail="Body exceeds 16 MB")


async def read_capped_body(request: Request) -> bytes:
    """The request's body, read no further than MAX_BODY_BYTES: 413 once it declares or sends more."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise _too_large()
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise _too_large()
    return bytes(body)


async def decode_otlp_request(
    request: Request, message_cls: type[Message], body: bytes | None = None,
) -> dict[str, Any]:
    """Decode an OTLP/HTTP body (protobuf or JSON, optionally gzip) to an OTLP/JSON dict.

    ``body`` is the body already read; None reads it, capped. Raises HTTPException: 415 for an
    unsupported content type or encoding, 413 when the body exceeds 16 MB, 400 when it can't be parsed.
    """
    if body is None:
        body = await read_capped_body(request)
    encoding = _content_encoding(request)
    if encoding == "gzip":
        body = _gunzip(body)
    elif encoding not in ("", "identity"):
        raise HTTPException(status_code=415, detail=f"Unsupported Content-Encoding: {encoding}")
    if len(body) > MAX_BODY_BYTES:
        raise _too_large()

    media_type = _media_type(request)
    if media_type == PROTOBUF:
        message = message_cls()
        try:
            message.ParseFromString(body)
        except DecodeError as exc:
            raise HTTPException(
                status_code=400, detail=f"Invalid protobuf {message_cls.__name__}: {exc}",
            ) from exc
        data = MessageToDict(message, use_integers_for_enums=True)
        _ids_to_hex(data)
        return data

    if media_type == JSON:
        try:
            data = json.loads(body or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}") from exc
        if not isinstance(data, dict):
            raise HTTPException(status_code=400, detail="Invalid JSON body: expected an object")
        return data

    raise HTTPException(
        status_code=415,
        detail=f"Unsupported Content-Type: {media_type}; use {PROTOBUF} or {JSON}",
    )


def encode_otlp_response(
    request: Request, response_cls: type[Message], json_response: Response,
) -> Response:
    """A successful reply to a protobuf request becomes an empty protobuf response."""
    if is_protobuf(request) and 200 <= json_response.status_code < 300:
        return Response(content=response_cls().SerializeToString(), media_type=PROTOBUF)
    return json_response


class _ReadBodyRequest(Request):
    """The same request, with its body already read."""

    def __init__(self, request: Request, body: bytes) -> None:
        super().__init__(request.scope, request.receive)
        self._read_body = body

    async def body(self) -> bytes:
        return self._read_body


class _JsonBodyRequest(Request):
    """The same request, presented as uncompressed OTLP/JSON."""

    def __init__(self, request: Request, body: bytes) -> None:
        headers = [
            (name, value) for name, value in request.scope["headers"]
            if name not in (b"content-type", b"content-encoding", b"content-length")
        ]
        headers += [(b"content-type", JSON.encode()), (b"content-length", str(len(body)).encode())]
        super().__init__({**request.scope, "headers": headers}, request.receive)
        self._json_body = body

    async def body(self) -> bytes:
        return self._json_body


class OtlpRoute(APIRoute):
    """Route class for ingest: the key checked first, the body capped, protobuf and gzip taken.

    Paths not in ``OTLP_SIGNALS`` and uncompressed JSON requests reach the handler with the body
    as sent; other content types get a 415 from ``decode_otlp_request``.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()
        signal = OTLP_SIGNALS.get(self.path)

        async def otlp_handler(request: Request) -> Response:
            request.state.ingest_context = await verify_ingest_api_key(
                request.headers.get(INGEST_KEY_HEADER), request,
            )
            body = await read_capped_body(request)
            if signal is None or (_media_type(request) == JSON and _content_encoding(request) in ("", "identity")):
                return await handler(_ReadBodyRequest(request, body))
            request_cls, response_cls = signal
            data = await decode_otlp_request(request, request_cls, body)
            json_request = _JsonBodyRequest(request, json.dumps(data).encode())
            return encode_otlp_response(request, response_cls, await handler(json_request))

        return otlp_handler
