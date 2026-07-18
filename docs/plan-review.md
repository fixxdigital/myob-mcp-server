# Adversarial review: CLI migration plan

The architecture is sound, but the plan should not be executed unchanged. There are two correctness bugs in the proposed refresh design, plus several verification and operational gaps.

## Findings

### 1. High — reactive 401 recovery will stop working

The plan makes `refresh_access_token()` return without refreshing whenever the access token appears fresh ([cli-migration-plan.md line 37](cli-migration-plan.md#L37)). But the API client explicitly calls that method after receiving a 401 ([api_client.py line 120](../src/myob_mcp/api_client.py#L120)).

A revoked, invalid, or prematurely rejected access token can still have a future `expires_at`. The proposed implementation would repeatedly reuse it, generate four 401s, and finally return `Max retries exceeded`.

Revise the API to distinguish intent, for example:

```python
refresh_access_token(force: bool = False)
```

- Proactive expiry path: `force=False`
- Reactive 401 path: `force=True`
- Explicit `oauth_refresh` keepalive: probably `force=True`

Even with `force=True`, a waiter must first detect whether another process already rotated the token while it waited. Compare the refresh token observed before acquiring the lock with the token reloaded under the lock. If it changed, adopt it; otherwise perform the forced refresh.

### 2. High — the callback timeout call is positionally ambiguous and likely wrong

The existing signature is:

```python
run_oauth_callback_server(auth, port=33333)
```

The plan says to add a timeout parameter, then call `run_oauth_callback_server(auth, timeout)` ([cli-migration-plan.md line 79](cli-migration-plan.md#L79)). If the natural backward-compatible signature is:

```python
run_oauth_callback_server(auth, port=33333, timeout=120)
```

then `600` becomes the listening port, not the timeout.

Make both optional arguments keyword-only:

```python
async def run_oauth_callback_server(
    auth: MyobAuth,
    *,
    port: int = 33333,
    timeout: float = 120,
) -> None:
```

Then call `run_oauth_callback_server(auth, timeout=args.timeout)`.

### 3. Medium — the concurrency protocol needs a written state model, not “dicts differ”

“Disk tokens differ from memory” is too broad ([cli-migration-plan.md line 36](cli-migration-plan.md#L36)). Differences in `business_id`, `scope`, formatting, or access-token metadata do not necessarily prove that another process completed a refresh.

The safety decision should primarily compare refresh-token identity:

- Capture the refresh token this process intended to use.
- Acquire the lock.
- Reload disk.
- If disk has a different refresh token, adopt the complete disk record and do not refresh.
- If the refresh token is unchanged:
  - return if fresh and this is a proactive request;
  - refresh if expired, explicitly requested, or recovering from 401.

Also define behavior when the disk file disappears or becomes invalid while an instance has valid tokens in memory.

### 4. Medium — atomic writes need security and collision details

`path.with_suffix(".tmp")` ([cli-migration-plan.md line 40](cli-migration-plan.md#L40)) can transform names unexpectedly and uses a predictable shared temporary file. The refresh lock prevents two refresh writers, but `exchange_code()` also calls `_save_tokens()` without that lock.

Prefer a unique temporary file in the same directory, restrictive permissions, flush, and replacement:

- `tempfile.NamedTemporaryFile(dir=path.parent, delete=False)`
- mode `0o600`
- `flush()` and ideally `os.fsync()`
- `os.replace(temp_name, path)`
- cleanup in `finally`

The token file and `.lock` file should not inherit a permissive umask. OAuth exchange should either use the same write lock or the plan should explicitly state that authentication must occur while all other processes are stopped.

### 5. Medium — there is no automated test plan for the riskiest change

The repository currently has no tests, and the proposed race test uses live rotating credentials. That is useful as a final integration check, but it is unsafe and hard to reproduce.

Before the live test, add unit/process tests covering:

- two independent `MyobAuth` instances starting from the same token;
- only one mocked HTTP refresh occurs;
- the waiter adopts the rotated token;
- forced 401 recovery refreshes despite a future `expires_at`;
- proactive refresh does not refresh a newly adopted token;
- refresh HTTP failure leaves the previous token file intact;
- malformed/truncated token files;
- timeout forwarding by keyword;
- token file permissions.

A process-level test matters because an in-process async test alone does not prove `flock` behavior.

### 6. Medium — the CLI’s claimed error contract is not fully enforceable as written

The plan classifies any tool-body `ValueError` as usage error ([cli-migration-plan.md line 88](cli-migration-plan.md#L88)). That can also conceal programming defects or malformed API data. Signature binding cleanly identifies bad kwargs, but arbitrary `ValueError` does not.

Either:

- introduce a dedicated input-validation exception in the shared package; or
- document that `ValueError` is heuristically classified as usage error.

Also, stderr will not contain only one JSON error line: importing `myob_mcp.server` configures INFO logging globally, and `app_lifespan` logs startup/shutdown. That is acceptable for human use, but scripts cannot treat all stderr as a single JSON document. State that the **last stderr line** is the structured error, or suppress ordinary logs in the CLI.

### 7. Medium — `describe` will expose string annotations, not a real input schema

Every module uses `from __future__ import annotations`, so `inspect.signature()` sees many annotations as strings. `default=str` makes them printable but does not make them reliably machine-consumable.

Use `typing.get_type_hints(fn)` and define the schema format for:

- unions and optionals;
- lists and dictionaries;
- enum-like values;
- defaults that are not JSON-native.

If this CLI is primarily for an agent, a JSON Schema per tool would be much more useful than Python type strings.

### 8. Low — the callback server terminates on the first TCP connection, even a malformed one

The existing handler sets the completion event unconditionally in `finally`. A port probe, malformed request, or irrelevant browser request can terminate authentication before the real callback arrives.

Since this flow is being promoted into a user-facing CLI, only signal completion after a valid OAuth success/error callback. Invalid requests should be answered but leave the server waiting.

### 9. Low — cron setup is incomplete

The redirection in the proposed cron entry fails before `myob` starts if `~/.local/state` does not exist ([cli-migration-plan.md line 137](cli-migration-plan.md#L137)). Add an installation step creating the directory, and use an absolute path to `myob` because cron’s `PATH` is often minimal.

Also consider a lock-aware cron wrapper if future commands perform operations near the scheduled refresh.

### 10. Low — the Docker verification proves absence poorly

Listing `/`, `/data`, `/mcp`, and `/cli` does not prove that secrets were not copied elsewhere or persisted in a layer. Add:

- a build using a deliberately seeded canary secret in excluded config;
- inspection of the final filesystem for that canary;
- an image-history/layer inspection if “never enters an image” is a hard security requirement.

The current Dockerfile’s selective named-context copies are a good control. The CLI context’s `.dockerignore` remains essential because `COPY . /cli` is broad.

## Overall verdict

Proceed with the repo split, generic registry, lifespan reuse, named Docker build context, separate MYOB app, and generic `call` interface. Before implementation, revise Step 1 around an explicit `force` refresh protocol and make the callback arguments keyword-only. Add automated concurrency tests before risking a live rotating token.

Change the plan’s status from “approved” to “needs revision,” because the reactive-401 regression is release-blocking.
