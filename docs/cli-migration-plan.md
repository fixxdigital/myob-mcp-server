# MYOB CLI in a fresh repo (~/dev/myob-cli), callable from a Docker container

> **Status: approved after revision, not yet started** (planned 2026-07-18, revised same day per `docs/plan-review.md` adversarial review — accepted findings folded in below, rejected ones listed under Skipped).
> Pick-up order: Step 0 (branch + repo scaffold) → Step 1 (auth.py lock, in THIS repo) → Steps 2–5 (all in the new `~/dev/myob-cli` repo) → Verification.
> This file was written by the planning session; move it to `myob-cli/docs/plan.md` once that repo exists.

## Context

A Docker container on this same box (debian-server-odw) needs MYOB access. The MCP server is stdio-only — a container can't "point at" it over a network. Researched constraints (MYOB Business API docs, live-verified repo behavior):

- **Refresh tokens rotate on every refresh**; old-token invalidation is undocumented but presumed immediate → sharing one token pair across processes is the failure mode. Access tokens last 20 min; refresh tokens expire **7 days from issue** (rolling). Rate limiting returns **HTTP 403**, not 429. Only interactive auth-code flow exists (no M2M); a developer account gets **2 API keys**, so a second app is allowed.
- **User decisions:** container runs on the same box; CLI serves both scripts/cron and a containerized Claude agent; token strategy = **second MYOB developer app** (container gets its own config dir + token file — no sharing, no contention); **MCP server stays untouched as a server**; the CLI lives in a **new repo `~/dev/myob-cli`** that depends on `myob-mcp-server` as a library.
- **Exploration findings:** MCP coupling is thin. All 42 tools are plain async functions whose only MCP touchpoint is `app = ctx.request_context.lifespan_context`. `register_all_tools()` (tools/__init__.py:9) only calls `mcp.tool(description=...)` at runtime → a duck-typed registry reuses all 42 tools with **zero changes to the tool modules**. Config already supports a second app via `MYOB_MCP_CONFIG` env → **zero new config code**.
- **Hazards:** (1) token file has no locking — concurrent short-lived CLI invocations race the rotating refresh token; (2) OAuth uses `webbrowser.open` + localhost:33333 callback — needs a headless path (print URL, SSH-tunnel callback, already proven on this box); (3) `config/` dirs hold **live secrets** and must never enter a Docker build context or image.

## Repo split

| Repo | Changes |
|---|---|
| `myob-mcp-server` (this repo, branch `cli-support`) | Only the shared-core fix: locked token refresh in `auth.py` (+ callback-timeout param). Fixes the same latent race for the host MCP server itself. |
| `myob-cli` (new, `~/dev/myob-cli`) | Everything else: CLI package, Dockerfile, docs, this plan as `docs/plan.md`. Depends on `myob-mcp-server` by name — local path source for dev, explicit source copy for Docker (repo is private, avoids build-time git credentials). |

Coupling note (accepted): the CLI imports `myob_mcp` internals (`register_all_tools`, `app_lifespan`, `MyobAuth`). Same author, same box — keep it loose; pin to a commit only if it ever bites.

## Step 0 — Branch + repo scaffold

1. This repo: `git checkout -b cli-support`.
2. `git init ~/dev/myob-cli` (optionally `gh repo create fixxdigital/myob-cli --private --source ~/dev/myob-cli`). First commit includes this plan as `docs/plan.md`.

## Step 1 — `myob-mcp-server/src/myob_mcp/auth.py`: locked refresh (first — everything depends on refresh being safe)

Both the proactive path (`get_valid_token`, auth.py:142) and the reactive 401 path (api_client.py:122) route through `refresh_access_token()` (auth.py:106) — one guard fixes all callers.

- **Lock helper** on `MyobAuth`: open `<token_path>.lock` in `"a"` mode, `fcntl.flock(LOCK_EX)`, release in `finally`. Separate `.lock` file, not the token file (which gets truncated on write). Linux-only is fine (Debian host + Linux container; flock works across a same-kernel bind mount).
- **`refresh_access_token(force: bool = False)` wrapped in the lock.** Three callers, all covered: `force=False` for the proactive expiry path (`get_valid_token`, auth.py:142); `force=True` for the reactive 401 path (api_client.py:122) — a revoked token can still have a future `expires_at`, so the 401 path must never hit the freshness early-return (else it loops 4×401 → `Max retries exceeded`); `force=True` for the explicit `oauth_refresh` tool (tools/oauth.py:42) — a keepalive that silently no-ops on a fresh token doesn't reset the 7-day window, which is its whole job. Under the lock, re-read disk:
  1. If disk has a **different refresh token** than the one this process intended to use → **adopt the full disk record** (`self._tokens = disk`) — another process refreshed; our in-memory refresh token is dead. Adopted-token freshness satisfies both proactive and forced calls (the 401 was from the pre-rotation access token). Disk missing/unparseable → no adoption, proceed with memory.
  2. If tokens are fresh (`expires_at > now + 60`) and (`force=False` or adoption happened) → return them, **no network call**.
  3. Else → existing HTTP refresh + `_save_tokens`, still under the lock.
  - Semantics check: cron keepalive starts with memory == disk → no adoption → real refresh, 7-day window reset. Parallel invocations → exactly one HTTP refresh, loser adopts. Long-running MCP server whose token was rotated on disk → adopts instead of burning a dead refresh token. Same-process revoked-but-unexpired token → `force=True` refreshes anyway.
- **`_save_tokens()` atomic + private; every writer locked**: `_save_tokens` itself stays lock-free (flock on a second fd in the same process would self-block); instead its two callers hold the lock — `refresh_access_token` already wraps its whole read-adopt-refresh-write, and `exchange_code` (auth.py:102) wraps its save in the same lock helper. Write `path.with_suffix(".tmp")` opened `0o600` (predictable name is fine — every writer holds the lock), `flush()` + `os.fsync()`, then `os.replace()` — protects the unlocked startup `_load_tokens()` from half-written files and keeps refresh tokens out of umask-readable files.
- `# ponytail: flock blocks the event loop (~1-2s worst case); fine for single-client stdio server + single-task CLI, asyncio.to_thread if it ever matters.`
- **`run_oauth_callback_server()`** (auth.py:166): make optional args keyword-only — `async def run_oauth_callback_server(auth, *, port=33333, timeout=120)` — so the CLI's `timeout=600` can't positionally bind to `port` (120s is tight for SSH tunnel + MYOB login + 2FA). Also: only `event.set()` after a real OAuth callback (code or error param present); currently the `finally` at auth.py:246 fires on **any** connection — a Chrome preconnect socket that sends no bytes trips the 10s readline timeout and aborts the whole auth wait. Junk requests get a 404 and the server keeps listening.
- **Unit tests** (`tests/test_auth_lock.py`, mocked HTTP via `respx` or monkeypatched `httpx`): (a) two `MyobAuth` instances on one token file → exactly one refresh, loser adopts; (b) `force=True` refreshes despite future `expires_at`; (c) adoption skips the network call. Small file, no framework beyond pytest. The live race test in Verification stays as the final flock/cross-process check.

## Step 2 — `myob-cli/src/myob_cli/main.py` (new, ~150 lines — the whole CLI)

**Duck-typed registry** (validated against the installed mcp SDK — tool modules only call `mcp.tool(description=...)` at runtime):

```python
class _Registry:
    def __init__(self):
        self.tools = {}  # name -> (fn, description)
    def tool(self, name=None, description=None, **_):
        def deco(fn):
            self.tools[name or fn.__name__] = (fn, description or "")
            return fn
        return deco
```

`register_all_tools(_Registry())` → all 42 tools, tool modules untouched.

**Invocation** — reuse `app_lifespan` from `myob_mcp.server` (also gets `client.close()` and stderr-only logging for free):

```python
async def _invoke(fn, kwargs):
    async with app_lifespan(None) as app:
        ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=app))
        return await fn(ctx, **kwargs)
```

One `asyncio.run()` per CLI invocation.

**Commands** (argparse subcommands):

| Command | Behavior |
|---|---|
| `myob tools` | JSON array of `{name, description}` |
| `myob describe <tool>` | `{name, description, params:[{name,type,required,default}]}` via `inspect.signature(fn, eval_str=True)`, skipping `ctx` — `eval_str=True` is required: every module has `from __future__ import annotations`, so plain `signature()` returns type *strings* |
| `myob call <tool> [ARGS]` | ARGS = JSON object, `-` = stdin (needed for base64 attachments vs ARG_MAX), omitted = `{}` |
| `myob auth [--timeout 600]` | Headless: print authorize URL to **stderr** with instructions, run `run_oauth_callback_server(auth, timeout=args.timeout)` (keyword — positional would bind to `port`), print `get_token_status()` JSON to stdout. Bypasses the `oauth_authorize` tool's `webbrowser.open`. |

No `myob refresh` subcommand — `myob call oauth_refresh` already is the keepalive.

**Validation:** `inspect.signature(fn).bind(None, **kwargs)` before invoking; a `TypeError` there = usage error (exit 2, describe-output on stderr) — keeps `TypeError`s from inside tool bodies out of the usage-error bucket.

**Output/exit contract:**
- stdout: `json.dumps(result, indent=2, default=str)` — nothing else, ever.
- stderr on failure: **last line** is one JSON object `{"error", "type"}` (+ `"status_code"` for `MyobApiError`). Importing `myob_mcp.server` runs `logging.basicConfig` at INFO (server.py:17), so CLI `main()` sets the root logger to WARNING — stderr stays quiet in practice, but scripts should parse the last line, not the whole stream.
- Exit codes: **0** ok · **2** usage (unknown tool, bad JSON, bad kwargs, `ValueError` input validation — heuristic: tool bodies use `ValueError` for bad input by convention, so a programming bug raising it will be misfiled as exit 2; documented in README rather than adding a dedicated exception class to 42 tools) · **3** `AuthError` (re-auth / keepalive lapsed) · **4** `MyobApiError` (README note: MYOB rate limiting = `status_code: 403`) · **1** other.

## Step 3 — `myob-cli/pyproject.toml`

```toml
[project]
name = "myob-cli"
requires-python = ">=3.12"
dependencies = ["myob-mcp-server"]

[project.scripts]
myob = "myob_cli.main:main"

[tool.uv.sources]
myob-mcp-server = { path = "../myob-mcp-server", editable = true }
```

(hatchling build, same as the MCP repo. The uv path source serves local dev; Docker installs from an explicit build context instead.)

## Step 4 — `myob-cli/Dockerfile` + `.dockerignore`

`.dockerignore`: `config/`, `.env`, `.venv/`, `__pycache__/`, `.git/`, `*.egg-info/`.

`Dockerfile` — MCP source arrives via a **named build context**, and only `src/` + `pyproject.toml` are copied, so the MCP repo's `config/` (live host secrets) can never enter the image regardless of dockerignore semantics for named contexts:

```dockerfile
FROM python:3.13-slim
COPY --from=mcp pyproject.toml README.md /mcp/
COPY --from=mcp src /mcp/src
COPY . /cli
RUN pip install --no-cache-dir /mcp /cli && rm -rf /mcp /cli
ENV MYOB_MCP_CONFIG=/data/config.json
ENTRYPOINT ["myob"]
CMD ["tools"]
```

Build: `docker build --build-context mcp=$HOME/dev/myob-mcp-server -t myob-cli ~/dev/myob-cli`
Run: `docker run --rm -v <cfgdir>:/data --user $(id -u) myob-cli call oauth_status` — mount **rw** (refresh rewrites tokens); `--user` keeps host token files non-root.

## Step 5 — `myob-cli/README.md`

1. **CLI usage**: commands, exit codes, stdin mode; advise `top`/filter params for large lists (agent Bash output truncates; `request_paged` caps at 1000).
2. **Embedding in an existing container image**: replicate the two-context install (or `pip install` both repos from bind mounts); set `MYOB_MCP_CONFIG=/data/config.json`; bind-mount config dir rw.
3. **Second-app onboarding** (headless, flow already proven on this box):
   - Register app #2 in MYOB developer portal, redirect URI `http://localhost:33333/callback`.
   - `mkdir ~/dev/myob-cli/config` (gitignored; commit a `config.example.json`) with new client_id/secret, same 8 `sme-*` scopes, **no `prompt=consent`** (breaks AccountRight cloud files).
   - Laptop: `ssh -L 33333:localhost:33333 debian-server-odw` (tunnel open **before** auth).
   - Host: `MYOB_MCP_CONFIG=~/dev/myob-cli/config/config.json myob auth` → open printed URL on laptop → callback rides tunnel. Container thereafter only refreshes.
4. **Keepalive cron** (host-side; daily is safely inside the 7-day window). Setup: `mkdir -p ~/.local/state` first (the `>>` redirect fails before `myob` even starts if it's missing), and use the absolute venv path to `myob` (cron's PATH is minimal):
   `17 3 * * * MYOB_MCP_CONFIG=$HOME/dev/myob-cli/config/config.json $HOME/dev/myob-cli/.venv/bin/myob call oauth_refresh >> $HOME/.local/state/myob-refresh.log 2>&1`
5. This repo's README: one pointer line to `myob-cli`.

## Verification

1. **Registry**: `myob tools | jq length` → 42; `myob describe list_invoices` → params, no `ctx`.
2. **Read path**: `myob call oauth_status` then `myob call list_company_files` against the host config (exit 0, valid JSON) — proves the CLI works before the second app exists.
3. **Error contract**: unknown tool → exit 2; `myob call list_invoices '{"bogus":1}'` → exit 2 + signature on stderr; tokens moved aside → exit 3.
4. **Refresh race** (scratch copy of a valid config dir): `myob call oauth_refresh & myob call oauth_refresh & wait` → both exit 0, token file valid JSON, follow-up `list_company_files` succeeds (surviving refresh token is live). To see the "refreshed" vs "adopted" INFO lines, run with the log level lowered (e.g. `MYOB_CLI_DEBUG=1` or a `-v` flag — implementer's pick); the CLI's default WARNING level hides them.
5. **Container**: build as above; confirm **no secrets baked** (`docker run --rm --entrypoint sh myob-cli -c 'ls /; ls /data 2>&1'` — no `/mcp`, `/cli`, or config); unmounted run fails cleanly; with `-v $CFG:/data --user $(id -u)` run `call oauth_status` + `call list_company_files`; check host-side token file ownership after a forced refresh.
6. **Headless auth rehearsal**: full second-app auth flow once (needs user at laptop for the MYOB login).

## Skipped (deliberately)

- 42 argparse subcommands → generic `call` + `describe` (~150 lines total vs ~1000).
- Copying/vendoring the core into the CLI repo → divergence risk; library dependency instead.
- Publishing `myob-mcp-server` to PyPI or wiring git-URL deps (private repo, needs build-time credentials) → named build context instead.
- Token broker/sharing machinery → second app makes it unnecessary.
- `cache.py` untouched — useless in a short-lived process, harmless to keep.
- 403-rate-limit retry handling — existing client behavior unchanged; documented instead.
- (from review) JSON Schema generation for `describe` → `eval_str=True` gives real types; the consumer is an agent that reads Python types fine.
- (from review) Docker canary-secret build test → the named-context Dockerfile structurally copies only `src/` + `pyproject.toml`, so MCP-repo secrets can't enter any layer. (Noted: `rm -rf /mcp /cli` doesn't purge the COPY layers from image history — those layers hold source code only, fine for a private local image.)
- (from review) Dedicated input-validation exception class → `ValueError`-as-usage-error documented as a heuristic instead.
- (from review) `tempfile.NamedTemporaryFile` for token writes → predictable `.tmp` is safe once every writer holds the lock.
