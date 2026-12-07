# ADR-001: Shared state vs. per-process DuckDB workspaces

**Status:** Accepted (v2.1)
**Context:** The console must serve 100+ organisational users. Two kinds of state exist:
coordination state (users, sessions, audit, rate limits, SSO handshakes) and analytical state
(a user's in-memory DuckDB connection and `staging.*` tables).

## Decision

1. **Coordination state is shared and durable.** Users, revoked tokens, audit events, sessions,
   rate-limit windows and OIDC handshakes live in SQLite (WAL, `BEGIN IMMEDIATE`) next to the app.
   `runtime_state.db` holds rate limits and OIDC state; `console_state.db` holds identity and audit.
   These are safe across `uvicorn --workers N` on one host and survive restarts.
2. **Analytical state stays per process.** Each worker keeps its own in-memory DuckDB connection per
   user. Production databases are attached read-only from disk, so reads are unaffected; only the
   mutable `staging.*` workspace is process-local.
3. **Consequence:** run `--workers 1` for full staging/forecast functionality, or scale out behind a
   proxy with **sticky sessions** and accept that a worker restart drops staged tables. Auth,
   sessions, quotas and audit remain correct in either topology.

## Rejected alternatives

- **PostgreSQL for coordination state** — correct at larger scale, but adds an external dependency
  the deployment cannot assume today. The `state_store` API is intentionally narrow so it can be
  swapped for a Postgres/Redis implementation without touching call sites.
- **Redis rate limiting** — same reasoning; also loses durability unless AOF is configured.
- **Shared DuckDB file for staging** — DuckDB allows a single writer; sharing the file across
  workers would serialise or corrupt writes.

## Upgrade path

When traffic exceeds one host: move `state_store` to Postgres (same table shapes), front the app
with sticky sessions or a session-affinity proxy, and persist staging tables to Parquet per user on
eviction. None of these require changes to the SQL guardrail, RLS, or zero-data firewall.
