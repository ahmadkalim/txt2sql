# Security Policy

## Reporting a vulnerability

Email the maintainers privately (do not open a public issue) with a reproduction and the affected
version. We aim to acknowledge within 2 business days and to ship a fix or mitigation within 30 days
for confirmed high-severity issues.

## Supported versions

| Version | Supported |
|---|---|
| 2.1.x | Yes |
| < 2.1 | No |

## Security model (what the product guarantees)

1. **Zero-data egress.** Raw rows never leave the machine for a cloud model. Three independent
   layers enforce this: prompt scrubbing (`memory_logger.scrub_prompt_data`), a shape-based
   pre-flight classifier (`leak_guard.classify_payload`), and a hard assertion before any HTTP
   client is constructed (`providers._assert_zero_data_egress`). Blocked attempts are logged with
   masked samples only. The system prompt is server-authored (instructions, DDL, scrubbed history,
   reference SQL), so prose-shaped findings there are advisory; record-shaped findings still block
   everywhere. A withheld cloud call retries on the on-device model, and a turn always ends in an
   answer rather than a bare error.
2. **Read-only production data.** Attached databases are opened `READ_ONLY`; user SQL is parsed with
   `sqlglot`, restricted to a single `SELECT`, denied external-file/system functions, and executed
   with `enable_external_access = false` and a query timeout.
3. **Tenant separation.** Each user gets an isolated in-memory DuckDB workspace and `staging.*`
   schema. Optional row-level policies are injected into the SQL AST (joins, CTEs and UNION branches
   included), never string-patched.
4. **Identity.** PBKDF2-HMAC-SHA256 (310k iterations) passwords, HMAC-SHA256 session tokens with
   revocation via `token_version`, hashed API keys, account lockout, optional TOTP MFA, and OIDC
   single sign-on with PKCE/state/nonce validation.
5. **Auditability.** Authentication, authorization, configuration, data-access (table names + SQL
   hash + row count, never values) and leak incidents are recorded. `AUDIT_STRICT=1` makes audit
   write failures fail the request instead of being swallowed.

## Deployment hardening checklist

- [ ] Set `AUTH_REQUIRED=1` before exposing the console. The shipped default (`0`) has no sign-in
      screen and serves every request as the built-in local administrator — local use only.
- [ ] Terminate TLS at a reverse proxy and set `ALLOWED_ORIGINS` to your exact origin.
- [ ] Set `AUTH_SECRET` to 32+ random bytes; keep it in a secret manager, not in the repo.
- [ ] Set `AUTH_ADMIN_PASSWORD` (or run bootstrap from loopback); **never** expose an
      uninitialised instance with `ALLOW_OPEN_BOOTSTRAP=1`.
- [ ] Require MFA for admins and enable SSO (`SSO_ISSUER`, `SSO_CLIENT_ID`, `SSO_REDIRECT_URI`).
- [ ] Keep `AUDIT_STORE_PROMPTS=0` (default) and set `LOG_RETENTION_DAYS` to your data-retention policy.
- [ ] Set `RESTRICTED_TABLES` for tables that only admins may read; define row scopes per user.
- [ ] Run a single uvicorn worker (or sticky sessions) — see `docs/ADR-001-scaling-state.md`.
- [ ] Put the state directory (`console_state.db`, `runtime_state.db`, logs) on encrypted storage.
- [ ] Monitor `/api/health`, `/api/ready`, `/api/telemetry` and `logs/leak_incidents.jsonl`.

## Known limitations

- DuckDB workspaces are in-process; horizontal scaling requires sticky sessions (ADR-001).
- Local password auth has no self-service email reset; admins reset passwords via
  `POST /api/users/{id}/password`.
- Log files are not encrypted by the application; use encrypted volumes or ship them to a SIEM.
