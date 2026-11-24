# Authentication Architecture Decisions

- Keycloak is the auth server.
- A pre-registered client comes first. DCR comes later for Claude compatibility. CIMD is optional.
- The audience comes from an audience mapper, and this must be re-checked after a Keycloak upgrade.
