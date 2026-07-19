# Bug report — MYOB MCP server: concurrent token refresh dead-locks the event loop

**Component:** `myob-mcp-server` — `src/myob_mcp/auth.py` (`MyobAuth._lock` / `refresh_access_token`)
**Version:** source as of 2026-07-18 (the `_lock()` / adopt-from-disk refresh design)
**Severity:** High — indefinite hang; one wedged process blocks *every* server sharing the token-lock file
**Found:** 2026-07-19, during a live reconciliation session
**Status:** fixed locally (patch + regression test below); needs review + release

---

## Symptom

Every MYOB tool call hangs forever (never returns / gets pushed to the background) whenever the
access token has expired and two calls arrive close together. `oauth_status` returns instantly and
reports `authenticated: true` (it only reads state, it does not refresh), which makes it look like
auth is fine — but any real call that needs a fresh token hangs. Network to MYOB is healthy the
whole time.

## Root cause

`refresh_access_token()` holds a **cross-process** `fcntl.flock(LOCK_EX)` across the `await
httpx.post(...)` token call, and that flock is acquired **blocking, directly on the asyncio event
loop**. There is also **no in-process serialization** of refreshes. So when two tool calls hit one
server on an expired token:

1. Coroutine **A** enters `_lock()`, acquires the flock (fd #1), and parks at `await httpx.post`.
2. The loop is now free, so coroutine **B** enters `_lock()`, opens a *second* fd (#2) on the same
   lock file, and calls the **synchronous** `fcntl.flock(fd2, LOCK_EX)`.
3. flock ownership is per *open file description*, not per process — so B does **not** already own
   A's lock; B blocks. But B's blocking `flock` is a bare syscall on the single event loop, so it
   **freezes the entire loop**.
4. A can never resume to release its flock → permanent self-deadlock.
5. Because the flock is an OS lock on a shared inode, A's still-held lock blocks the refresh of
   **every other `myob-mcp-server` process** on the machine too (each session runs its own stdio
   server; they all share `config/oauth_tokens.json.lock`). One user's parallel calls freeze
   everyone's MYOB access.

The existing code comment on `_lock()` already flagged the hazard ("flock blocks the event loop …
`asyncio.to_thread` if it ever matters") — it matters: it's a hard deadlock, not a 1–2 s stall.

## Reproduction

1. Let the access token expire (or set `expires_at` in the past).
2. Fire **two** MYOB tool calls concurrently (e.g. `list_bank_transactions` + `list_accounts` in one
   batch) so both enter `refresh_access_token()` at once.
3. Both calls hang indefinitely.

## Diagnostic evidence (live capture)

- Wedged process main thread parked in kernel `wchan = locks_lock_inode_wait` (blocked acquiring a
  file lock), persistent across samples.
- The wedged process held the lock file open on **two fds simultaneously** (`/proc/<pid>/fd` → two
  links to `oauth_tokens.json.lock`) — i.e. two concurrent `_lock()` contexts in one process.
- A non-blocking `flock(LOCK_EX|LOCK_NB)` probe on the lock file returned `BlockingIOError` (held);
  after `SIGKILL`ing the wedged process the probe succeeded (free), and all other servers unblocked.
- Direct `POST` to the MYOB token endpoint returned in **0.24 s** — the network/token endpoint was
  never the problem.

## Fix (applied locally, tests pass)

Two changes in `auth.py`:

1. **In-process `asyncio.Lock` (`self._refresh_lock`)** around the whole refresh, with a fast-path
   freshness re-check after acquiring it — so two concurrent refreshes in one process **coalesce
   onto one** network call (the loser adopts the winner's just-written token) instead of both
   entering the cross-process lock. This alone removes the self-deadlock.
2. **Non-blocking cross-process flock** (`_lock` → async `_flock`): acquire with `LOCK_EX | LOCK_NB`
   in a poll loop with `await asyncio.sleep(0.1)`, bounded by a **30 s timeout** that raises
   `AuthError` instead of hanging. A peer holding the lock now never freezes this process's loop,
   and a genuinely stuck peer degrades to a clean, surfaced error rather than an infinite hang.

Semantics preserved: the rotating-refresh-token adopt-from-disk path, the `force=` keepalive
behaviour, and the atomic 0o600 token write are all unchanged. The three existing `test_auth_lock`
cases still pass; a new **case (d)** runs two concurrent same-instance refreshes under
`asyncio.wait_for(timeout=5)` and asserts exactly one network call — it hangs on the old code and
passes on the patched code.

The full diff (`src/myob_mcp/auth.py` + `tests/test_auth_lock.py`) is available in the working tree;
`git diff` in the repo shows it. Run the suite with:

```
.venv/bin/python tests/test_auth_lock.py
```

## Secondary observations (optional hardening)

- **`oauth_status` is misleading during this failure** — it reports `authenticated: true` on an
  expired token because it never attempts a refresh. Consider surfacing `expires_in_seconds: 0` more
  prominently, or a `needs_refresh` flag.
- **Every session spawns its own stdio server sharing one token file + lock.** The rotating refresh
  token means concurrent cross-process refreshes already contend; the adopt-from-disk logic handles
  correctness, but the shared blocking lock is what turned contention into a global hang. The
  non-blocking + timeout lock removes the global-hang failure mode.
- **No delete/rollback for a wedged process** — recovery required identifying the flock holder via
  `/proc/<pid>/wchan` + `fd`, then `SIGKILL`. A lock-acquire timeout (now added) makes this
  self-healing instead of manual.
