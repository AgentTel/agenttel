"""Status codes as every store reads them, for the tests: ClickHouse's columns, Postgres and memory alike."""

from __future__ import annotations

# A span's (http_status, grpc_status) for the attributes it was sent with, as ClickHouse's columns hold them:
# 0 and -1 are no status. A status is the first of its keys holding a whole number in the column's range, as a
# number or as text.
STATUS_CASES = [
    ({"http.response.status_code": 503}, (503, -1)),
    ({"http.response.status_code": 503.0}, (503, -1)),
    ({"http.response.status_code": "503"}, (503, -1)),
    ({"http.response.status_code": "503.0"}, (503, -1)),
    ({"http.status_code": 503}, (503, -1)),
    ({"http.status_code": 503.0}, (503, -1)),
    ({"http.status_code": "503"}, (503, -1)),
    ({"http.status_code": "503.0"}, (503, -1)),
    ({"http.response.status_code": "502", "http.status_code": 500}, (502, -1)),  # the newer key, whatever its type
    ({"http.response.status_code": "unknown", "http.status_code": 500}, (500, -1)),
    ({"http.response.status_code": True, "http.status_code": "500"}, (500, -1)),
    ({"http.response.status_code": "unknown"}, (0, -1)),
    ({"http.response.status_code": "503 Service Unavailable"}, (0, -1)),
    ({"http.response.status_code": " 503"}, (0, -1)),
    ({"http.response.status_code": "-503"}, (0, -1)),
    ({"http.response.status_code": "5e2"}, (0, -1)),
    ({"http.response.status_code": 503.5}, (0, -1)),
    ({"http.response.status_code": -1}, (0, -1)),
    ({"http.response.status_code": 70_000}, (0, -1)),
    ({"http.response.status_code": True}, (0, -1)),
    ({"rpc.grpc.status_code": 14}, (0, 14)),
    ({"rpc.grpc.status_code": "14"}, (0, 14)),
    ({"rpc.grpc.status_code": 0}, (0, 0)),  # OK is a status
    ({"rpc.grpc.status_code": "UNAVAILABLE"}, (0, -1)),
    ({"rpc.grpc.status_code": -1}, (0, -1)),
    ({"http.response.status_code": 200, "rpc.grpc.status_code": 0}, (200, 0)),
    ({"http.status_code": 200, "rpc.grpc.status_code": 14.0}, (200, 14)),
    ({"http.response.status_code": "0503"}, (503, -1)),
    ({"http.response.status_code": [503]}, (0, -1)),  # an array is kept as its JSON text: no code
    ({"http.method": "GET"}, (0, -1)),
]


def codes(columns: tuple[int, int]) -> tuple[int | None, int | None]:
    """A case's columns as ``traces.status_codes`` gives them: None for no status."""
    http, grpc = columns
    return (http or None, None if grpc < 0 else grpc)
