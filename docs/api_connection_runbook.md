# API Connection Runbook

## Symptom

User-facing messages may look like:

- `Cannot connect to API`
- `The socket connection was closed unexpectedly`
- `UPLINK BROKEN`
- `无法连接到 127.0.0.1:8999`

## Most Likely Causes

1. The GSD Web Console API is not running on `127.0.0.1:8999`.
2. The service started and then exited or was killed.
3. A client is using the health endpoint `/api/engine/status`, but the endpoint is missing or returning non-200.
4. Less commonly, a long background GSD task is overloading the process and responses become slow.

This is usually not a Playwright/Lightpanda problem. Lightpanda only needs the API to be reachable when rendering `/graph`.

## Verified Fix

`src/api/console_app.py` must expose:

```text
GET /api/engine/status
```

Expected response when idle:

```json
{
  "status": "STANDBY",
  "active_tasks": 0,
  "last_error": "",
  "updated_at": 0
}
```

When `/api/run` starts background work, status should move to `RUNNING` and later back to `STANDBY`.

Regression coverage lives in:

```text
tests/test_console_app_smoke.py
```

## Quick Diagnosis

Run these from `GSD-VIBE-CODING-public/`:

```bash
lsof -nP -iTCP:8999 -sTCP:LISTEN
curl -sS http://127.0.0.1:8999/health
curl -sS -H "Authorization: Bearer $GSD_CONSOLE_TOKEN" \
  http://127.0.0.1:8999/api/engine/status
curl -sS -H "Authorization: Bearer $GSD_CONSOLE_TOKEN" \
  http://127.0.0.1:8999/graph | head
```

Interpretation:

- No `lsof` output means the API is not running.
- `401` on `/api/engine/status` means the console token is missing or invalid.
- `404` on `/api/engine/status` means the status endpoint regressed.
- `200` on `/api/engine/status` but frontend still fails means inspect browser console or `/api/events` SSE next.

## Start The API

```bash
cd /path/to/GSD-VIBE-CODING-public
PYTHONPATH=src .venv/bin/uvicorn api.console_app:app --app-dir src --host 127.0.0.1 --port 8999
```

Then verify:

```bash
curl -sS -H "Authorization: Bearer $GSD_CONSOLE_TOKEN" \
  http://127.0.0.1:8999/api/engine/status
```

## Lightpanda Check

The graph endpoint is authenticated. Open <http://127.0.0.1:8999>, enter
`GSD_CONSOLE_TOKEN`, and then visit <http://127.0.0.1:8999/graph> in the same
browser session. A bare Lightpanda fetch without the authenticated cookie should
receive `401` and must not be treated as a console failure.

## Tests

```bash
.venv/bin/python -m pytest "tests/test_console_app_smoke.py" "src/tests/test_harness_integration.py" -q
```

Expected when the API is not persistently running:

- console smoke tests pass
- Lightpanda integration test may skip when no authenticated browser session is available

Expected when the API is running:

- authenticated API smoke tests should pass; the standalone Lightpanda check may still skip

## Note For AI Agents

When a user reports `Cannot connect to API` or socket-close errors:

1. Do not assume an LLM provider problem first.
2. First check whether `127.0.0.1:8999` is listening.
3. Check `/api/engine/status` before `/api/run`.
4. If `/api/engine/status` is missing, restore it in `src/api/console_app.py` and add/keep a smoke test.
5. Do not run `git add -A`, clean sandboxes, or delete logs while diagnosing.
6. If `/api/engine/status` is healthy but model calls fail, then inspect LLM errors separately (`429`, `500`, timeout, credential issues).
