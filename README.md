# Remote Multi-Tenant MCP Server

[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688.svg)](https://fastapi.tiangolo.com/)
[![MCP](https://img.shields.io/badge/MCP-Streamable%20HTTP-orange.svg)](https://modelcontextprotocol.io/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16%20(RLS)-336791.svg)](https://www.postgresql.org/)
[![Redis](https://img.shields.io/badge/Redis-7-DC382D.svg)](https://redis.io/)

A secure, centralized [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server that allows multiple users and teams to safely share tools from their AI assistants (Claude, Cursor, custom agents). Each user logs in through OAuth 2.1, works strictly with their own private data, and enjoys guaranteed isolation, fair rate limits, and audit tracking.

> **Analogy:** Think of it as a company library with membership cards: one building, many members, each with a private locker, a visit limit, and an audit logbook at the door.

---

## 1. What Is This Project?

Traditional MCP servers run locally on individual developer laptops over `stdio`. While suitable for personal experiments, local servers fail in team and enterprise settings:
- **No Shared Tooling:** Every team member must manually install, configure, and maintain local servers.
- **Credential Leak Risk:** Database passwords, service tokens, and API keys are scattered across personal machines.
- **Zero Accountability:** Organizations have no central visibility into which tools AI agents run or what data they manipulate.
- **No Data Isolation:** Local servers lack native multi-tenant boundaries.

This project delivers a **hosted, multi-tenant Remote MCP Server** accessible over standard **Streamable HTTP**. Instead of runningRun these in order. You’re checking each result, not just running commands.

docker compose config prints the final file. If it errors about a missing variable, your .env is missing a key.
docker compose down -v wipes any old volume, so the init script runs on a clean database.
docker compose up -d, then docker compose ps. Both services should show healthy.
docker compose logs postgres should show your init script running, with no errors. If you see “bad interpreter” or “required file not found”, the script has Windows (CRLF) line endings. Re-save it as LF.
docker compose exec postgres psql -U <your superuser> -c "\du" should list app_user and app_admin with no Superuser or Bypass RLS attributes.
Test the app role’s password: run docker compose exec -e PGPASSWORD=<app_user password> postgres psql -h 127.0.0.1 -U app_user -d <db> -c "select current_user;". The -h 127.0.0.1 matters. Without it, psql uses the local socket, which doesn’t check the password, so a wrong password would still pass.
Redis auth: docker compose exec redis redis-cli ping should be refused with NOAUTH. With -a <password> it should return PONG. tools locally, users connect their AI assistants to one remote URL, authenticate via standard OAuth 2.1 with PKCE, and execute tools securely in the cloud.

---

## 2. Core Use Cases

### Use Case 1: Shared Team Tools Without Credential Sprawl
A company deploys one central MCP server. Team members add a single server link to Claude or Cursor. Nobody stores database passwords or backend tokens on their laptops; the server delegates identity to the central identity provider (Keycloak / OAuth).

### Use Case 2: Strict Multi-Tenant Private Notes & Tasks
Multiple users (e.g., Ali and Sara) use the same server to take notes and organize tasks via their AI assistants:
- Ali asks Claude: *"Save a note about project roadmap."*
- Sara asks Cursor: *"List my recent notes."*
- **Guarantee:** Sara never sees Ali's notes. Even if a user's client maliciously crafts requests with another user's note ID, the server returns "Not Found" through multi-layer isolation.

### Use Case 3: Enterprise Compliance & Audit Trail
IT and security teams require oversight over agent actions:
- Every tool invocation records user identity, tool name, execution duration, and status in an immutable audit log.
- Users can review their own history via `get_my_activity`.
- Admins can inspect system-wide activity, disable abusive accounts, or revoke tokens without affecting other tenants.

### Use Case 4: Fair Usage & Rate-Limiting Protection
An automated agent or power user might trigger hundreds of rapid tool calls:
- The server applies a **Token Bucket rate limiter per user** (e.g., 20 burst, 60 requests/min, writes cost 2 tokens).
- If one user exceeds their quota, they receive an HTTP `429 Too Many Requests` with a clear `Retry-After` header. Other users remain completely unaffected.
- If Redis is unavailable, write tools fail closed with `503` while read tools fail open (configurable) so a cache outage does not block read-only work.

### Use Case 5: Resilient Long-Running Streams & Resumption
When an AI assistant triggers a tool that streams data:
- The server streams events via Server-Sent Events (SSE) with incrementing event IDs.
- If the user's internet connection drops mid-stream, the AI client reconnects using the `Last-Event-ID` header. The server replays missed events from a Redis buffer so the stream finishes without losing work.

---

## 3. End-to-End System Flows

### Flow 1: Connection & OAuth 2.1 PKCE Authentication (Once per Client)
The client automatically discovers authentication metadata and guides the user through sign-in without the MCP server ever seeing the user's password:

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant Client as AI Client (Claude / Cursor)
    participant Server as MCP Gateway (/mcp)
    participant Auth as Auth Server (Keycloak)

    Client->>Server: 1. Initial request without token
    Server-->>Client: 401 Unauthorized + WWW-Authenticate header
    Client->>Server: 2. GET /.well-known/oauth-protected-resource
    Server-->>Client: Auth server metadata & endpoints
    Client->>Auth: 3. Client ID: pre-registered (v1), DCR fallback, CIMD optional
    Auth-->>Client: Client credentials
    Client->>Auth: 4. Open Login Page (PKCE Challenge)
    User->>Auth: 5. User signs in & approves consent
    Auth-->>Client: Authorization Code
    Client->>Auth: 6. Exchange Code + PKCE Verifier
    Auth-->>Client: Short-lived Access Token (JWT) + Refresh Token
```

---

### Flow 2: Authenticated Tool Execution Pipeline (Every Request)
Every incoming tool call passes through an 8-step pipeline before touching database rows:

```mermaid
sequenceDiagram
    autonumber
    participant Client as AI Client
    participant GW as Gateway (/mcp)
    participant Redis as Redis 7
    participant Service as Domain Service & Repo
    participant PG as PostgreSQL 16 (RLS)

    Client->>GW: POST /mcp (tools/call: create_note) + Bearer JWT
    
    rect rgb(240, 248, 255)
    note over GW: Step 1-3: Validation, Verification & Active Check
    GW->>GW: 1. Validate payload size (<= 1MB) & JSON-RPC shape
    GW->>GW: 2. Verify JWT signature (via JWKS), expiry, and audience
    GW->>GW: 3. Extract user_id ('sub'), verify user is_active == True
    end

    rect rgb(255, 250, 240)
    note over GW, Redis: Step 4-5: Rate Limiting & Session Management
    GW->>Redis: 4. Atomic Lua script (Token bucket check & consume)
    alt Rate Limit Exceeded
        Redis-->>GW: Rejected (tokens < cost)
        GW-->>Client: 429 Too Many Requests (Retry-After: N)
    else Allowed
        Redis-->>GW: Allowed
    end
    GW->>Redis: 5. Touch session (sliding TTL 30m, store Mcp-Session-Id)
    end

    rect rgb(245, 255, 245)
    note over GW, PG: Step 6: Tool Dispatch with Two-Layer Isolation
    GW->>Service: 6. Dispatch create_note(user_id, validated_input)
    Service->>PG: BEGIN transaction
    Service->>PG: SET LOCAL app.current_user_id = '<user_uuid>'
    Service->>PG: INSERT INTO notes (owner_id, title, content) VALUES (...)
    PG-->>Service: Row inserted (Row-Level Security enforced)
    Service->>PG: COMMIT
    end

    rect rgb(255, 245, 245)
    note over GW, PG: Step 7-8: Auditing & Response Delivery
    GW->>PG: 7. INSERT INTO audit_log (user_id, tool_name, status, duration_ms)
    GW-->>Client: 8. JSON Result / SSE Stream (with Mcp-Session-Id)
    end
```

---

### Flow 3: Connection Interruption & Stream Resumption
If a network disconnect occurs during a streamed response:
1. The server buffers recent stream events in Redis (`events:{session_id}`) with a capped length and short TTL.
2. The AI client reconnects and provides `Last-Event-ID: <id>` and `Mcp-Session-Id: <session_id>`.
3. The gateway verifies session ownership matches the bearer token, retrieves only the missing events from Redis, and resumes streaming to the client without re-executing the tool.

---

## 4. Multi-Tenancy & Data Isolation Model

To guarantee zero cross-tenant data leaks, the architecture implements **defense-in-depth**:

| Layer | Mechanism | How It Works |
|---|---|---|
| **Layer 1: Application** | Required Parameter Filtering | Every repository query requires `user_id` extracted exclusively from the validated JWT token (`sub`). No tool schema accepts a user or owner ID from the AI client. |
| **Layer 2: Database** | PostgreSQL Row-Level Security (RLS) | Tables (`notes`, `tasks`, `audit_log`) enforce `FORCE ROW LEVEL SECURITY`. Every transaction sets `SET LOCAL app.current_user_id = '<uuid>'`. If the variable is missing or mismatched, PostgreSQL returns 0 rows. |
| **Separation of Roles** | Dedicated DB Roles | Normal requests connect via `app_user` (`NOBYPASSRLS`). Administrative auditing uses a separate `app_admin` pool with strict read-only policies. |
| **Anti-Enumeration** | Identical "Not Found" Responses | Accessing or attempting to alter another tenant's record returns a generic "Not Found" error rather than "Forbidden", preventing user enumeration. |

---

## 5. Tool Catalog (Version 1)

| Tool | Purpose | Inputs | Returns |
|---|---|---|---|
| `create_note` | Save a private note | `title` (1–200 chars), `content` (up to 10k chars) | Note ID |
| `list_notes` | List or search user's notes | `query` (optional), `limit` (default 20) | Array of note summaries |
| `get_note` | Retrieve full note by ID | `id` (UUID) | Full note content |
| `delete_note` | Delete a note by ID | `id` (UUID) | Confirmation |
| `add_task` | Track a task with optional due date | `title`, `due_date` (optional ISO date) | Task ID |
| `list_tasks` | List user tasks | `status` (open / done), `limit` | Array of tasks |
| `complete_task` | Mark a task as done | `id` (UUID) | Confirmation |
| `get_my_activity` | Review own recent tool executions | `limit` (1–50, default 20) | Array of `{tool_name, status, duration_ms, created_at}` |

### Audit & Observability (Phase 7)

Every tool execution writes exactly one `audit_log` row through the `app_user` connection with `app.current_user_id` set, so the existing RLS policy decides ownership. Rows are written for `success`, `error`, and `rate_limited` outcomes and contain only the internal user UUID, tool name, status, duration, and timestamp. Tokens, request bodies, and note or task content are never stored or logged.

| Endpoint | Purpose |
|---|---|
| `GET /health` | Liveness plus separate PostgreSQL and Redis checks (`200` healthy, `503` degraded) |
| `GET /metrics` | Prometheus text exposition, reachable from `METRICS_ALLOWED_NETWORKS` only |
| `get_my_activity` | Users read their own newest audit rows; RLS is the final boundary |

Prometheus metrics (never labelled by user ID):

| Metric | Type | Labels |
|---|---|---|
| `mcp_requests_total` | Counter | `tool`, `status` |
| `mcp_request_duration_seconds` | Histogram | `tool` |
| `mcp_rate_limited_total` | Counter | none |
| `mcp_auth_failures_total` | Counter | `reason` |
| `mcp_active_sessions` | Gauge | none |
| `mcp_db_pool_in_use` | Gauge | none |

Logs are single-line JSON with `request_id`, internal `user_id`, `tool`, `status`, and `duration_ms`. Set `LOG_JSON=false` for plain text. The request ID comes from `X-Request-ID` when supplied and is always echoed in the response.

Start the local observability stack with `docker compose up -d prometheus grafana`. Prometheus scrapes `host.docker.internal:8000/metrics`; Grafana is on `127.0.0.1:3000` with the `MCP Server Overview` dashboard provisioned from `infra/grafana`. Set `GRAFANA_ADMIN_PASSWORD` in `.env` first. The scrape target must be reachable from the Docker bridge, so run the app with a reachable `APP_HOST` (for example `0.0.0.0`) or change `infra/prometheus/prometheus.yml`.

### Admin API (Phase 8)

Admin routes use the same Bearer authentication as `/mcp`, then require the resolved database role `admin`. A valid non-admin token receives a generic `403` before the dedicated `app_admin` pool is opened.

| Endpoint | Purpose |
|---|---|
| `GET /admin/users` | List users with total calls and last activity (`limit`, `offset`, `search`) |
| `GET /admin/users/{user_id}` | Read one user and usage summary |
| `GET /admin/users/{user_id}/activity` | Read that user's audit rows |
| `GET /admin/audit` | Read system-wide audit rows (`user_id`, `tool`, `status`, `limit`, `offset`) |
| `POST /admin/users/{user_id}/disable` | Set `is_active = false`, delete Redis sessions, and log out Keycloak sessions |
| `POST /admin/users/{user_id}/enable` | Re-enable a disabled account |
| `POST /admin/users/{user_id}/revoke` | Revoke Redis sessions and Keycloak sessions without disabling the account |

The `app_admin` role is subject to Row-Level Security. A narrow policy allows it to read all `audit_log` rows; it has no access to `notes` or `tasks` and cannot insert, update, or delete audit rows. Disabling takes effect on the user's next request because `is_active` is checked after every token validation. Already-issued access tokens remain cryptographically valid until their short lifetime ends, but they are rejected immediately; the Keycloak logout also prevents refresh.

Admin endpoints fail closed with `503` when Redis or the Keycloak Admin API is unavailable. Set `KEYCLOAK_ADMIN_PASSWORD` so the server can call the Keycloak Admin API.

---

## 6. Getting Started

### 1. Prerequisites
- [Docker Desktop](https://www.docker.com/products/docker-desktop/) (v24+)
- [Python 3.12+](https://www.python.org/)

### 2. Configure Environment
```bash
cp .env.example .env
```
Ensure all required passwords in `.env` are set (`POSTGRES_PASSWORD`, `APP_USER_PASSWORD`, `APP_ADMIN_PASSWORD`, `REDIS_PASSWORD`, `KEYCLOAK_ADMIN_PASSWORD`, `GRAFANA_ADMIN_PASSWORD`). The `KEYCLOAK_ADMIN_PASSWORD` value is also used by `scripts/setup_keycloak.py` and the server's Keycloak Admin API client.

### 3. Start Local Services
```bash
docker compose up -d postgres redis keycloak
```
Verify that the containers report `(healthy)`:
```bash
docker compose ps
```
- PostgreSQL is bound to `127.0.0.1:5433` (configured with `app_user` and `app_admin` roles).
- Redis is bound to `127.0.0.1:6379` (password protected, 128MB LRU memory cap).
- Keycloak is bound to `127.0.0.1:8080` (realm `mcp`, public client `mcp-inspector`).
- Prometheus and Grafana are optional: `docker compose up -d prometheus grafana` (see the observability section above).

### 4. Install Dependencies
```bash
python -m venv .venv
# On Windows:
.venv\Scripts\Activate.ps1
# On Linux/macOS:
source .venv/bin/activate

pip install -r requirements.txt
```

### 5. Apply Database Migrations
```bash
alembic upgrade head
```

### 6. Configure the Keycloak Realm
With Keycloak healthy, create the documented realm, client, `admin` role, and demo users (`ali` as a regular tenant and `sara` as an admin, both with password `password123`):
```bash
python scripts/setup_keycloak.py
```
The script reads `KEYCLOAK_ADMIN_PASSWORD` from `.env` and exports the realm configuration to `infra/keycloak/mcp-realm.json`. To start from a clean database and Keycloak volume, run `docker compose down -v` first and bring services up again.

### 7. Run the Server
```bash
python -m uvicorn src.mcp_server.main:app --host 127.0.0.1 --port 8000
```
Check `http://127.0.0.1:8000/health`; it should report PostgreSQL and Redis as `ok`.

### 8. Run the End-to-End Demo
With the server running in another terminal:
```bash
python scripts/e2e_demo.py
```
The demo logs in as two independent tenants (`ali` and `sara`), opens MCP sessions, exercises notes/tasks CRUD, attempts cross-tenant reads/deletes/updates, checks per-user audit activity, performs admin inspection/disable/enable/revoke, scrapes `/metrics`, and prints `DEMO PASSED`. Use `--skip-admin-mutations` for a read-only admin demo or `--skip-metrics` when `/metrics` is restricted. Tokens can be passed directly with `--token-a`, `--token-b`, and `--admin-token`.

---

## 7. Testing & Release (Phase 9)

### Automated Test Suite
```bash
pytest -q --cov=src --cov-report=term-missing
```
- Verifies tools and validation, auth, RLS isolation, rate limiting, sessions/streaming, audit/observability, and admin endpoints against local PostgreSQL, Redis, and mocks for Keycloak edge cases.
- `.coveragerc` enables greenlet and thread concurrency tracking so async SQLAlchemy repository code is measured correctly.
- Latest local result: **116 passed**, **96% total coverage** (`1802` statements, `66` missed).

### Load Test (50 Concurrent Tenants)
```bash
python scripts/setup_load_users.py --count 50
# Bash:
LOAD_TEST_REPORT_PATH=docs/load-test-results.json \
locust -f locustfile.py --headless -u 50 -r 10 -t 60s \
  --host http://127.0.0.1:8000 --html docs/load-test-report.html
```
On PowerShell, set `$env:LOAD_TEST_REPORT_PATH="docs/load-test-results.json"` and run `.\.venv\Scripts\locust.exe` with the same flags.

Latest result: **1,451 requests, 0 failures, 0 cross-tenant leaks** over 60 seconds (50 users, 24.40 req/s, p95 200 ms). Full metrics, per-endpoint latency, isolation checks, and bottlenecks are in [`docs/load-test-results.md`](docs/load-test-results.md); the raw summary and HTML report are `docs/load-test-results.json` and `docs/load-test-report.html`.

### Release Checklist
1. Run `docker compose up -d postgres redis keycloak`, then `alembic upgrade head`.
2. Start the server and confirm `GET /health` returns `200` with both checks `ok`.
3. Run `python scripts/e2e_demo.py` and confirm `DEMO PASSED`.
4. Run the test suite with coverage and the 50-user load test; confirm zero leaks.
5. For a shared deployment, set real secrets only in environment variables, use HTTPS, and restrict `/metrics` and admin access.

---

## 8. Version 1 Roadmap

- [x] **Phase 0: Setup** — Docker Compose (Postgres RLS roles, Redis auth/capping), environment configuration, project documentation.
- [x] **Phase 1: Basic MCP Server** — Minimal FastAPI server with Streamable HTTP transport, dummy tool, and `/health`.
- [x] **Phase 2: Database and Tools** — Schema migrations, Pydantic validation, and domain tools (`notes`, `tasks`) with test user context.
- [x] **Phase 3: Authentication** — Keycloak OAuth 2.1 integration, PKCE flow, JWKS verification, and dynamic user provisioning.
- [x] **Phase 4: Data Isolation** — Application filter enforcement, PostgreSQL Row-Level Security (`FORCE RLS`), role hardening, and automated cross-tenant/RLS test suite.
- [x] **Phase 5: Rate Limiting** — Redis Token Bucket with atomic Lua script (20 burst, 60/min, 2 per write), `429 Retry-After` handling, per-user isolation, and tested block/recovery behavior.
- [x] **Phase 6: Sessions & Resumable Streaming** — Redis session store with owner validation, sliding TTL, cross-instance session adoption, capped event buffers, and SSE resume via `Last-Event-ID`.
- [x] **Phase 7: Audit & Observability** — Per-call audit rows for success/error/rate-limited outcomes, `get_my_activity`, Prometheus metrics, dependency health checks, JSON logs, and a provisioned Grafana dashboard.
- [x] **Phase 8: Admin Management** - Dedicated `app_admin` pool, user list and usage inspection, user disabling, and session/token revocation.
- [x] **Phase 9: Testing & Release** — Full test coverage, Locust 50-user load test (verifying 0 cross-tenant leaks), and end-to-end demo script.

---

## 9. License

Internal / MIT License. Designed for private, multi-user AI tool integration.
