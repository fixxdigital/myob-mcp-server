"""Empty-body success responses in MyobApiClient.request.

Standalone + assert-based so it runs with no test framework:

    .venv/bin/python tests/test_api_client_empty_body.py

MYOB answers a successful DELETE with 200 and an empty body (not 204). The
client used to call resp.json() on it and raise JSONDecodeError, so a delete
that had worked was reported as a failure. HTTP is faked; nothing hits MYOB.
"""

from __future__ import annotations

import asyncio
import pathlib
import sys

import httpx

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from myob_mcp.api_client import MyobApiClient  # noqa: E402
from myob_mcp.cache import TTLCache  # noqa: E402
from myob_mcp.config import MyobConfig  # noqa: E402


class _FakeAuth:
    _tokens = {"business_id": "cf"}

    async def get_valid_token(self) -> str:
        return "tok"


def _client(status: int, body: bytes) -> MyobApiClient:
    c = MyobApiClient(MyobConfig(client_id="id", client_secret="s"), _FakeAuth(), TTLCache())
    transport = httpx.MockTransport(lambda req: httpx.Response(status, content=body))
    c._client = httpx.AsyncClient(transport=transport)
    return c


async def main() -> None:
    # 200 + empty body (MYOB's real DELETE response) -> success, None
    assert await _client(200, b"").request("DELETE", "/Purchase/SupplierPayment/x") is None
    # 200 + whitespace-only body -> still treated as empty
    assert await _client(200, b"  \r\n").request("DELETE", "/x") is None
    # 204 still works
    assert await _client(204, b"").request("DELETE", "/x") is None
    # normal JSON bodies still parse
    assert await _client(200, b'{"UID": "u"}').request("GET", "/x") == {"UID": "u"}
    print("ok")


asyncio.run(main())
