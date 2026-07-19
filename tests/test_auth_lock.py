"""Locked-refresh behaviour for MyobAuth (Step 1 of the CLI migration plan).

Standalone + assert-based so it runs with no test framework:

    .venv/bin/python tests/test_auth_lock.py

HTTP is faked (the plan allows monkeypatched httpx), so nothing hits MYOB. The
live cross-process flock race is exercised separately in the plan's Verification
step. flock blocks the event loop, so two same-process refreshes are driven
sequentially here — that still exercises the disk re-read + adoption path, which
is the whole point of case (a)/(c).
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import sys
import tempfile
import time
import types

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from myob_mcp import auth as authmod  # noqa: E402
from myob_mcp.auth import MyobAuth  # noqa: E402
from myob_mcp.config import MyobConfig  # noqa: E402


class _FakeResp:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self._payload = payload
        self.status_code = status
        self.text = json.dumps(payload)

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    calls = 0  # class-level: counts refreshes across every instance

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *_exc) -> bool:
        return False

    async def post(self, url, data=None, timeout=None) -> _FakeResp:
        # Yield once mid-refresh so a concurrent same-process refresh gets a
        # chance to interleave — this is what exposed the event-loop-freeze
        # deadlock and now proves the coalescing fix (case d).
        await asyncio.sleep(0)
        type(self).calls += 1
        n = type(self).calls
        return _FakeResp(
            {
                "access_token": f"access-{n}",
                "refresh_token": f"refresh-{n}",
                "expires_in": 1200,
                "scope": "sme-company-file",
            }
        )


authmod.httpx = types.SimpleNamespace(AsyncClient=_FakeClient)


def _auth(path: pathlib.Path, refresh: str, expires_at: float) -> MyobAuth:
    """Build an auth whose in-memory token is (refresh, expires_at)."""
    cfg = MyobConfig(client_id="id", client_secret="secret", token_path=str(path))
    a = MyobAuth(cfg)
    a._tokens = {
        "access_token": "old",
        "refresh_token": refresh,
        "expires_at": expires_at,
        "scope": "sme-company-file",
    }
    return a


def _seed_disk(path: pathlib.Path, refresh: str, expires_at: float) -> None:
    path.write_text(
        json.dumps(
            {
                "access_token": "old",
                "refresh_token": refresh,
                "expires_at": expires_at,
                "scope": "sme-company-file",
            }
        )
    )


async def _case_a_one_refresh_loser_adopts() -> None:
    """Two instances on one file: exactly one HTTP refresh, the loser adopts."""
    _FakeClient.calls = 0
    with tempfile.TemporaryDirectory() as d:
        path = pathlib.Path(d) / "oauth_tokens.json"
        stale = time.time() - 1  # both start expired -> both want to refresh
        _seed_disk(path, "refresh-0", stale)
        a1 = _auth(path, "refresh-0", stale)
        a2 = _auth(path, "refresh-0", stale)

        t1 = await a1.refresh_access_token()  # winner: real refresh -> refresh-1
        t2 = await a2.refresh_access_token()  # loser: disk moved -> adopts refresh-1

        assert _FakeClient.calls == 1, f"expected 1 refresh, got {_FakeClient.calls}"
        assert t1["refresh_token"] == "refresh-1", t1
        assert t2["refresh_token"] == "refresh-1", t2  # adopted, not a 2nd refresh
        assert json.loads(path.read_text())["refresh_token"] == "refresh-1"


async def _case_b_force_refreshes_fresh() -> None:
    """force=True refreshes a token with a future expires_at; force=False no-ops."""
    _FakeClient.calls = 0
    with tempfile.TemporaryDirectory() as d:
        path = pathlib.Path(d) / "oauth_tokens.json"
        future = time.time() + 3600
        _seed_disk(path, "refresh-0", future)
        a = _auth(path, "refresh-0", future)

        await a.refresh_access_token(force=True)
        assert _FakeClient.calls == 1, "force=True must hit the network on a fresh token"

        await a.refresh_access_token(force=False)
        assert _FakeClient.calls == 1, "force=False must not refresh a fresh token"


async def _case_c_adoption_skips_network() -> None:
    """A forced refresh that adopts a fresh peer token makes no network call."""
    _FakeClient.calls = 0
    with tempfile.TemporaryDirectory() as d:
        path = pathlib.Path(d) / "oauth_tokens.json"
        # In-memory token is stale; disk holds a *different*, fresh token.
        _seed_disk(path, "refresh-peer", time.time() + 3600)
        a = _auth(path, "refresh-mine", time.time() - 1)

        t = await a.refresh_access_token(force=True)
        assert _FakeClient.calls == 0, "adoption of a fresh token must skip the network"
        assert t["refresh_token"] == "refresh-peer", t


async def _case_d_concurrent_same_instance_coalesces() -> None:
    """Two concurrent refreshes on ONE instance coalesce to a single network
    call and never dead-lock.

    This is the regression guard for the event-loop-freeze bug: with the old
    blocking ``fcntl.flock(LOCK_EX)`` run on the loop, coroutine A took the lock
    and parked at ``await post`` while coroutine B's blocking flock froze the
    loop — A could never resume, and this gather hung forever. The in-process
    ``_refresh_lock`` + non-blocking ``_flock`` make B queue and then adopt A's
    fresh token instead.
    """
    _FakeClient.calls = 0
    with tempfile.TemporaryDirectory() as d:
        path = pathlib.Path(d) / "oauth_tokens.json"
        stale = time.time() - 1  # expired -> both coroutines want to refresh
        _seed_disk(path, "refresh-0", stale)
        a = _auth(path, "refresh-0", stale)

        results = await asyncio.wait_for(
            asyncio.gather(
                a.refresh_access_token(),
                a.refresh_access_token(),
            ),
            timeout=5.0,  # a hang here = the deadlock has regressed
        )

        assert _FakeClient.calls == 1, f"expected 1 refresh, got {_FakeClient.calls}"
        assert (
            results[0]["refresh_token"] == results[1]["refresh_token"] == "refresh-1"
        ), results
        assert json.loads(path.read_text())["refresh_token"] == "refresh-1"


async def _main() -> None:
    for case in (
        _case_a_one_refresh_loser_adopts,
        _case_b_force_refreshes_fresh,
        _case_c_adoption_skips_network,
        _case_d_concurrent_same_instance_coalesces,
    ):
        await case()
        print(f"ok  {case.__name__}")
    print("all auth-lock cases passed")


if __name__ == "__main__":
    asyncio.run(_main())
