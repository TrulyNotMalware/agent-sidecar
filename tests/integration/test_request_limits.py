"""Request body limits against a real server: before the bearer check, in the error shape.

FastAPI reads a JSON body whole before any dependency runs, so the limit is all that
stands between an unauthenticated caller and the sidecar's memory. The in-process
client does not enforce Content-Length; uvicorn does.
"""

import json
import socket

import pytest

from sidecar.models import MAX_REQUEST_BODY_BYTES

from .harness import StartSidecar, precondition

pytestmark = pytest.mark.integration


def _response(sock: socket.socket) -> tuple[int, object]:
    raw = b""
    while chunk := sock.recv(65536):
        raw += chunk
    head, _, body = raw.partition(b"\r\n\r\n")
    if b"transfer-encoding: chunked" in head.lower():
        size, _, rest = body.partition(b"\r\n")
        body = rest[: int(size, 16)]
    return int(head.split()[1]), json.loads(body)


def test_a_body_announced_too_large_gets_413_without_being_sent(
    start_sidecar: StartSidecar,
) -> None:
    srv = start_sidecar(mode="normal")

    with socket.create_connection(("127.0.0.1", srv.port), timeout=10) as sock:
        # Headers only: the answer must come without the server waiting for the body.
        sock.sendall(
            (
                "POST /v1/converse HTTP/1.1\r\nHost: localhost\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {MAX_REQUEST_BODY_BYTES + 1}\r\nConnection: close\r\n\r\n"
            ).encode()
        )
        status, body = _response(sock)

    assert status == 413
    assert body == {"code": "bad_request", "message": "Content Too Large"}


def test_a_chunked_body_over_the_limit_gets_413_before_the_bearer_check(
    start_sidecar: StartSidecar,
) -> None:
    srv = start_sidecar(mode="normal")
    chunk = b"a" * (1 << 20)
    precondition(MAX_REQUEST_BODY_BYTES % len(chunk) == 0, "chunks must add up to the limit")

    with socket.create_connection(("127.0.0.1", srv.port), timeout=10) as sock:
        sock.sendall(
            b"POST /v1/converse HTTP/1.1\r\nHost: localhost\r\n"
            b"Content-Type: application/json\r\nTransfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n"
        )
        for _ in range(MAX_REQUEST_BODY_BYTES // len(chunk)):
            sock.sendall(b"%x\r\n%s\r\n" % (len(chunk), chunk))
        # One byte over, with the terminator in the same write: the server has read
        # everything when it answers, so its close is a FIN — not a reset that would
        # discard the response before this side reads it.
        sock.sendall(b"1\r\na\r\n0\r\n\r\n")
        status, body = _response(sock)

    assert status == 413
    assert body == {"code": "bad_request", "message": "Content Too Large"}
