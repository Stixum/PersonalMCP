# Architecture

```
MCP client                     Lambda Function URL              S3
──────────                     ───────────────────              ──
POST /mcp        ──────────→   alias `live` → version N
Authorization: Bearer <t>      ├─ BearerAuthMiddleware  (401 on bad token)
                               ├─ GET short-circuit     (405, no SSE)
                               ├─ Mangum → ASGI
                               └─ FastMCP (stateless)   ──────→  10 × <stem>.md
                                    └─ ETag cache (warm)  ←────  304 or body
```

One Lambda, one bucket, no database, no VPC. Idle cost is the S3 storage of ten small
markdown files.

---

## Request path

**Transport.** Streamable HTTP, served by FastMCP in `stateless_http=True` mode. Stateless
is required: Lambda gives no session affinity, so any invocation must be able to serve any
request.

**`GET /mcp` returns 405 immediately.** FastMCP's SSE stream for server-initiated events
never closes, which on Lambda means a 30-second hang and a 502. Returning 405 tells
clients (including `mcp-remote`) that server-push is unsupported so they fall back to
POST-only. This is a routing shim in front of the ASGI app, before FastMCP sees the
request.

**DNS-rebinding protection is disabled.** It guards browser-based attacks against
localhost MCP servers. There is no localhost here, and leaving it on returns 421 for
non-localhost `Host` headers — i.e. every real request.

**Warm-invocation session manager reset.** FastMCP caches a `StreamableHTTPSessionManager`
on `mcp._session_manager`, and that manager's `.run()` is single-use. A warm Lambda reuses
the same Python process, so the handler sets `mcp._session_manager = None` before each
invocation to force a fresh manager and let `lifespan="auto"` succeed every time. Without
this, the second request to any warm container fails.

---

## Auth

`BearerAuthMiddleware` (see [auth.py](../auth.py)) wraps everything. It compares the
`Authorization: Bearer` value against `MCP_BEARER_TOKEN` using `hmac.compare_digest`, and
returns 401 before any MCP machinery runs. Only the ASGI `lifespan` scope skips this check.
Every other non-HTTP scope, such as a WebSocket, is refused even with a valid token.

Known and accepted properties of this model, for a single-operator server:

- **One token, all four tools.** There's no read-only credential. Anyone holding the token
  can rewrite the portfolio.
- **Rejection timing differs.** A missing token short-circuits faster than a wrong one.
  Constant-time rejection across all paths would mean always running `compare_digest`
  against a dummy. The leak is "was a token present," not token content.
- **No rate limiting and no rotation mechanism.** Rotation is: change the env var,
  redeploy, update clients.

If this ever serves more than one operator, all three need revisiting first.

---

## Content in S3, not in the deploy

The ten files live in S3 rather than in the Lambda zip. Editing context is an S3 write;
it takes effect on the next read with no redeploy. That's what makes
`update_context` / `update_subsection` viable as live tools — a self-updating portfolio
bundled into the artifact would require a deploy per edit.

It also means **S3 is the source of truth.** Any local copy is a snapshot that drifts the
moment a client writes through the MCP tools. Enable bucket versioning: `update_context`
replaces the whole file, and versioning is the only undo.

---

## Concurrent writes

Several clients write to the same files, so every write is conditional. The server reads
the object, builds the new text, and saves with `IfMatch` set to the ETag it read. If
another write got in between, S3 answers 412 (or 409) and the server reads again and
rebuilds, for up to six tries or 8 seconds. That keeps both of two overlapping edits to different headings,
and both of two overlapping appends.

`IfMatch` can't see that a *client* is holding an old copy, so reads carry a version that
the replacing writes must send back (see [Versions](tools.md#versions)). It is checked
again on every retry.

Some cases can't be settled. S3 may time out or answer 5xx after saving. boto3 also
re-sends a request by itself when a reply is lost, and if the file has changed again by
then, the server can't tell whether its own write was saved. It raises and says so, rather
than risk adding an entry twice or claiming a save that didn't happen.

That message only helps if it arrives before Lambda's 30-second timeout. So each S3 call
gets two tries, with 2 seconds for each connection step and 3 for an answer, and a save
starts no new call after 8 seconds. One stuck call takes 18 seconds at worst, which leaves
4 to spare.

Two rare cases are not covered, because the limits count per step: a reply that trickles in
a few bytes at a time, and several S3 addresses in a row that don't answer. Lambda can then
end the request first, and the client gets a bare error. Read before repeating.

`boto3` comes from the Lambda runtime, so the server checks at startup that it supports
`IfMatch`. If not, the new version never becomes `Active` and `deploy.sh` stops before
moving the alias.

---

## Caching

A module-level `_cache: dict[str, tuple[str, str]]` maps S3 key → `(etag, content)`. It
lives in the Python process, so it survives warm invocations and dies with the container.

Cached keys are re-fetched with `If-None-Match`. S3 returns 304 for unchanged objects
(~5ms) instead of the body (~30ms) — so the steady state is a conditional request, not a
blind trust of stale content. Every read asks S3 first, so a write by any client shows up in
the next read, whichever container answers it.

Writes pop their own key. The index path fetches all ten keys through a
`ThreadPoolExecutor` so the no-argument call is one round trip wide, not ten deep.

---

## Logs

Each tool call writes one line:

```
tool_call tool=get_personal_context file=current-projects size=5120 result=ok
```

`file` is one of the ten names, `index`, or `unknown`. `size` is the length in characters of the
text that was read, or that the client sent to be saved. `result` is `ok` or the kind of error,
such as `no-heading`, `old-version`, `bad-setting`, or `s3-SlowDown`. This line never holds
headings, content, error messages, or anything else the client sent, because they can be
personal. If writing it fails, the call goes on as if nothing happened.

The `mcp` library also writes warnings of its own, and those can hold what a client sent: the
name of a tool that doesn't exist, or parts of a request with the wrong shape.

---

## Cold start

Three choices, in order of impact:

1. **SnapStart**, which requires the Function URL to target a *published version* — so it
   points at alias `live`, and `live` points at a version.
2. **arm64/Graviton**, with dependencies installed for `manylinux2014_aarch64`.
3. **A small zip** — `boto3` is not bundled (the Lambda runtime provides it), and
   `__pycache__` is stripped at package time.

The SnapStart constraint drives the whole deploy sequence:

```
check git → build zip → update $LATEST → publish version N → wait for N to be Active → point alias live → N
```

Only `main` as it is on GitHub can be deployed: the script stops if the folder has
uncommitted changes or is at another commit, and it puts the commit in the version's
description.

If version N doesn't reach `Active` (it fails, or times out after about 5 minutes), the script
exits non-zero with the reason and leaves the alias alone, so the live version is unchanged.

`update-function-code` alone changes `$LATEST` only. The Function URL targets the alias,
so **the URL keeps serving the previous snapshot** until the alias moves. Always deploy
via [`deploy.sh`](../deploy.sh), never with a bare `update-function-code`.

`deploy.sh` then polls the live URL with an unauthenticated POST until it gets a 401 —
a sign that the alias points at a working auth middleware. The old version answers 401 too,
and alias routing takes 10–15 seconds to propagate, so the last step is one signed-in read
by hand. A 504 during that window means it's still routing to a container
that isn't up yet. If it never gets a 401, the script exits non-zero, prunes nothing and
prints how to roll back. The alias has already moved at that point, so a failed
check means the bad version may be live until you run it.

The script also asks the live version before it moves the alias. If that one doesn't answer
401, an earlier deploy may have gone wrong, and the last good version may be an older one.
Then the script prunes nothing, and on a failed check it lists the older versions as well.

---

## Failure modes worth knowing

| Symptom | Cause |
|---|---|
| 502 after ~30s on a `GET` | SSE stream never closing — the 405 shim exists to prevent this |
| 421 on every request | DNS-rebinding protection re-enabled |
| Second request to a warm container fails | `mcp._session_manager` not reset |
| Deploy "succeeds," behavior unchanged | `$LATEST` updated but alias not re-pointed |
| 504 for ~15s right after deploy | Normal alias-routing propagation |

---

## Testing

```bash
source .venv/bin/activate
python -m pytest tests/ -v
```

Tests over the tool surface, auth, and the deploy script: cache hit/invalidation, index construction,
heading slicing, and every `update_subsection` guard (exact-match-only, ambiguity,
heading mismatch, wrong level, spacing normalization, round-trip idempotence).
`test_lost_edits.py` runs overlapping and out-of-date writes against an in-memory S3, and
`test_handler.py` calls the Lambda entry point. S3 is mocked; there's no live-AWS
integration test.

GitHub runs them on every pull request and on `main`, on the pinned package versions and on
arm64. It then builds the zip with `deploy.sh --build-only` and starts it with only `boto3`
next to it (`tests/start_package.py`), which catches a file or package missing from the zip.
