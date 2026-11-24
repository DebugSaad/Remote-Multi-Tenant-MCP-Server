# Authentication & Authorization Security Audit

This document lists the potential security issues found in the current authentication layer (`Phase 3`), written in plain language along with how to fix each one.

---

## 1. Revoked Admin Role Stays Forever (Sticky Admin)

- **Where:** `src/mcp_server/auth/users.py` (the `INSERT ... ON CONFLICT DO UPDATE` SQL query)
- **What is the issue?**
  If someone is made an `admin` in Keycloak and logs in once, the database saves their role as `admin`. If you later remove their `admin` role in Keycloak, the database query sees the new role is `user` and keeps their old `admin` role anyway.
- **How to fix it:**
  Change the SQL update so it always overwrites the database role with the role from the latest Keycloak token (`role = EXCLUDED.role`), instead of keeping the old `admin` value.

---

## 2. Token Scope (`mcp`) Is Not Checked

- **Where:** `src/mcp_server/auth/token_validator.py` (`validate_token`)
- **What is the issue?**
  When a user is blocked with `401`, the server tells clients they need `scope="mcp"`. However, when the server checks a token, it only checks signature, expiry, issuer, and audience—it never checks if the token actually contains the `mcp` scope. Any token from the same Keycloak realm and audience is accepted, even if it was meant for something else.
- **How to fix it:**
  After `jwt.decode` passes, check that `settings.mcp_scope` is present in the token's `scope` string (for example: `settings.mcp_scope in str(claims.get("scope", "")).split()`).

---

## 3. Sessions Are Not Tied to a Specific User Yet

- **Where:** `src/mcp_server/auth/middleware.py`
- **What is the issue?**
  The server checks that a caller has a valid Bearer token on every request, which is good. However, it does not check if the `mcp-session-id` header actually belongs to that user. If User B guesses or steals User A's session ID and uses User B's own valid token, User B can attach to User A's active MCP session.
- **How to fix it:**
  Store `{session_id: user_id}` in Redis when a session is created (planned in **Phase 6** under `T-SES-3`), and reject any request where the token's `user_id` does not match the session's owner.

---

## 4. Public Route Check Uses Prefix Matching

- **Where:** `src/mcp_server/auth/middleware.py` (`PUBLIC_PREFIXES` and `path.startswith(...)`)
- **What is the issue?**
  Because the middleware checks `path.startswith("/health")`, any future route that happens to start with `/health` (like `/health-admin` or `/healthz/debug`) would automatically skip authentication.
- **How to fix it:**
  Use an exact list of public paths instead of `startswith`:
  `path in {"/health", "/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"}`.

---

## 5. Error Details Leak in Fallback `401` Response

- **Where:** `src/mcp_server/auth/middleware.py` (the `except Exception as exc:` block)
- **What is the issue?**
  If an unexpected error happens while checking a token, the server puts `{exc}` directly into the JSON error message sent back to the caller. That can reveal internal library names or server details to an attacker.
- **How to fix it:**
  Log the detailed exception on the server only, and return a simple, generic `"Token verification failed"` message to the client.

---

## 6. DNS Rebinding Protection Is Turned Off

- **Where:** `src/mcp_server/main.py` (`TransportSecuritySettings(enable_dns_rebinding_protection=False)`)
- **What is the issue?**
  Turning off DNS rebinding protection makes it easier for a malicious website in a user's browser to try sending requests to `localhost:8000` using a forged `Host` header.
- **How to fix it:**
  Only disable this in local development (`settings.app_env == "development"`). In production, turn it on and list only your real domain names in `allowed_hosts`.
