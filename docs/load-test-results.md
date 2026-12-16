# Phase 9 Load Test Results

## Summary

- **Date:** 2026-12-16
- **Tool:** Locust 2.47.0, `locustfile.py` at the repository root
- **Scenario:** 50 concurrent virtual tenants, spawned at 10 users/second, 60 seconds
- **Host:** local Docker Desktop on Windows (`postgres`, `redis`, `keycloak`), single `uvicorn` process on `127.0.0.1:8000`
- **Workload:** every virtual tenant logs in to Keycloak as its own user (`loaduser001`..`loaduser050`), opens a Streamable HTTP MCP session, and runs a mixed read/write tool workload with its own per-user rate limit.
- **Result:** **1,451 requests, 0 failures, 0 cross-tenant leaks** (exit code 0).

Machine-readable summary: `docs/load-test-results.json`
Locust HTML report: `docs/load-test-report.html`

## Overall metrics

| Metric | Value |
|---|---|
| Concurrent users | 50 |
| Total requests | 1,451 |
| Failures | 0 (0.00%) |
| Throughput | 24.40 req/s |
| Average response time | 108 ms |
| Median response time | 43 ms |
| p95 response time | 200 ms |
| Max response time | 2,380 ms |
| MCP handshake requests | 100 (`initialize` + `notifications/initialized`) |
| Tool-call requests | 1,351 |
| Tool-call p95 (worst endpoint) | 230 ms (`get_note`) |

The 1,351 tool calls had a weighted average latency of about 63 ms, derived from the Locust per-endpoint averages below.

## Per-endpoint results

| Endpoint | Requests | Failures | Average (ms) | Median (ms) | p95 (ms) | Max (ms) |
|---|---:|---:|---:|---:|---:|---:|
| `mcp:initialize` | 50 | 0 | 1,198 | 250 | 2,400 | 2,380 |
| `mcp:notifications/initialized` | 50 | 0 | 231 | 68 | 2,100 | 2,184 |
| `mcp:create_note` | 228 | 0 | 73 | 51 | 140 | 2,162 |
| `mcp:list_notes` | 323 | 0 | 51 | 41 | 96 | 345 |
| `mcp:get_note` | 140 | 0 | 95 | 46 | 230 | 2,207 |
| `mcp:delete_note` | 76 | 0 | 72 | 36 | 130 | 2,177 |
| `mcp:add_task` | 142 | 0 | 79 | 47 | 170 | 2,209 |
| `mcp:list_tasks` | 142 | 0 | 49 | 38 | 97 | 343 |
| `mcp:complete_task` | 142 | 0 | 42 | 37 | 70 | 205 |
| `mcp:get_my_activity` | 81 | 0 | 65 | 51 | 130 | 407 |
| `mcp:ping` | 77 | 0 | 51 | 33 | 130 | 327 |
| **Aggregated** | **1,451** | **0** | **108** | **43** | **200** | **2,380** |

Note: Locust reports approximate percentiles in the HTML/console table; max values are taken from the same report.

## Isolation verification under load

`locustfile.py` tracks simulated tenants and notes registered during the run, then performs active cross-tenant probes while the 50 users are running.

| Isolation check | Count | Leaks |
|---|---:|---:|
| Simulated tenants | 50 | 0 |
| Notes registered for cross-tenant probes | 228 | 0 |
| Foreign note get/delete probes (must return `Not found`) | 216 | 0 |
| `list_notes` ownership checks (only own tenant marker allowed) | 323 | 0 |
| `list_tasks` ownership checks (marker present only on own task) | 142 | 0 |
| **Total cross-tenant leaks** | - | **0** |

Each virtual user's note/task titles contain a unique tenant marker derived from its username. List results are checked for the absence of any other tenant's marker. Foreign probes pick a note created by a different simulated tenant and require `get_note` and `delete_note` to return the same generic `Not found` response as a missing ID. A leak also sets the process exit code to `1`, so CI or a manual run fails loudly.

## Observed bottlenecks and limits

1. **MCP handshake dominates tail latency.** `initialize` averaged 1,198 ms with a p95 around 2.4 s, and `notifications/initialized` had a p95 around 2.1 s. The ramp creates 10 new authenticated users per second; each user's first request performs just-in-time user provisioning in PostgreSQL and creates a Redis-backed session while holding a streaming HTTP connection open. Steady-state tool calls are much faster (medians 33-68 ms, p95 at or below 230 ms).
2. **Occasional ~2.2 s tool-call tail spikes.** Roughly 1% of calls to `create_note`, `get_note`, `delete_note`, and `add_task` hit a ~2.2 s tail. There were no errors and no rate-limit responses. Server audit rows for these tool calls mostly show handler durations of 1-38 ms, so the tail is outside the tool/database path; likely contributors are HTTP/SSE response completion, connection reuse, or local Docker/Windows scheduling. This was not root-caused in this run; server-side request spans or `py-spy` profiling should be used before optimizing.
3. **Rate limiter was not saturated.** The workload waits 2.5-4.5 s between requests per user and defaults to a 20-token burst / 60-token-per-minute refill (writes cost 2). This keeps 50 tenants under their individual limits so steady-state throughput is measured without intended `429` responses; a separate burst scenario is needed to stress the rate limiter under concurrency.
4. **Single-process local benchmark.** Results are from one app process and one local Postgres, Redis, and Keycloak container on Windows Docker Desktop. They are useful as a regression baseline for the 50-user target, not as a production capacity claim. Multi-instance app scaling and remote latency were not tested.
5. **Test data accumulates.** Load users and their notes/tasks remain in the local database after a run; use unique load-test users per run or reset the local volumes when a clean database is required.

## How to reproduce

From the repository root, with local services running (`docker compose up -d postgres redis keycloak`), migrations applied (`alembic upgrade head`), and the server running on `127.0.0.1:8000`:

```bash
# 1. Create or reset the 50 Keycloak load-test users.
python scripts/setup_load_users.py --count 50

# 2. Run the headless 50-user Locust scenario.
LOAD_TEST_REPORT_PATH=docs/load-test-results.json \
locust -f locustfile.py --headless -u 50 -r 10 -t 60s \
  --host http://127.0.0.1:8000 \
  --html docs/load-test-report.html --only-summary
```

On Windows PowerShell:

```powershell
$env:LOAD_TEST_REPORT_PATH="docs/load-test-results.json"
.\.venv\Scripts\locust.exe -f locustfile.py --headless -u 50 -r 10 -t 60s `
  --host http://127.0.0.1:8000 `
  --html docs/load-test-report.html --only-summary
```

Set `KEYCLOAK_ADMIN_PASSWORD` in `.env` before running the setup script; it uses the Keycloak Admin API to create users with shared password `loadtest123` (overridable with `LOAD_TEST_PASSWORD`).
