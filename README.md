# SQL & Analytics Console v2.1

Zero-data-firewall SQL analytics, local ML forecasting and deterministic report reconciliation,
built with FastAPI, DuckDB and SQLGlot — with enterprise identity, row-level security and audit.

---

## What it guarantees

| Guarantee | How it is enforced |
|---|---|
| **No raw data reaches a cloud LLM** | Prompt scrubbing → shape-based pre-flight classifier (`leak_guard`) → hard assertion before the HTTP client is constructed (`providers._assert_zero_data_egress`). Blocked payloads are logged with masked samples. The server's own prompt text is scored advisory-only (it is authored here, never user rows), and a withheld cloud call retries automatically on the on-device model, so a turn is answered instead of ending in a bare error. |
| **Production data is read-only** | Databases attached `READ_ONLY`; single-statement `SELECT` only; external-file/system functions denied; `enable_external_access = false`; per-query timeout and row cap. |
| **Users cannot see each other's work** | Isolated in-memory DuckDB workspace + private `staging.*` schema per user; session history keyed by user. |
| **Row-level security** | Per-user `scope` policies are injected into the SQL AST, so joins, CTEs and `UNION` branches are all filtered. Empty allow-list = no rows. |
| **Every privileged action is auditable** | Login, MFA, user/role/scope changes, config changes, data access (tables + SQL hash + row count — never values), blocked leaks. |
| **Identity is enterprise-grade** (opt-in: `AUTH_REQUIRED=1`) | OIDC SSO (Entra ID / Okta / Keycloak / Auth0) with PKCE + state + nonce, TOTP MFA, account lockout, token revocation on password change. |

---

## Quick start

```bash
pip install -r requirements.txt
python -m uvicorn app:app --host 127.0.0.1 --port 8000
```

**Sign-in is off by default for now.** The console opens straight into the workspace as the built-in
`local-operator` administrator; no login screen is shown. Everything else (RBAC, row scopes, audit,
API keys) still works, and the full identity stack is unchanged behind the switch:

```bash
# Turn sign-in back on (password + MFA + optional OIDC SSO):
export AUTH_REQUIRED=1
export AUTH_SECRET="$(python -c 'import secrets;print(secrets.token_hex(32))')"
export AUTH_ADMIN_USER=admin AUTH_ADMIN_PASSWORD='a-strong-password'
```

With `AUTH_REQUIRED=1` and no `AUTH_ADMIN_PASSWORD`, the first visit shows a one-time
**Initialize Organization Admin** screen. Bootstrap is loopback-only unless
`ALLOW_OPEN_BOOTSTRAP=1`, so an exposed instance can never be claimed by a stranger.

### Docker

```bash
docker build -t sql-console .
docker run -p 8000:8000 \
  -e AUTH_SECRET=... -e AUTH_ADMIN_PASSWORD=... \
  -v "$PWD/state:/app/state" -v "$PWD/data:/data:ro" \
  sql-console
```

The image installs hash-pinned dependencies, runs as a non-root user and has a healthcheck.
Mount `/app/state` so users, sessions and audit survive a restart.

---

## Configuration

### Core

| Variable | Default | Purpose |
|---|---|---|
| `AUTH_REQUIRED` | `0` | `1` requires sign-in to use the console; `0` runs as the built-in local administrator. |
| `AUTH_SECRET` | random, persisted in state DB | HMAC key for session tokens. Set it explicitly in production. |
| `AUTH_ADMIN_USER` / `AUTH_ADMIN_PASSWORD` | – / – | Non-interactive admin bootstrap. |
| `ALLOW_OPEN_BOOTSTRAP` | `0` | Allow first-visit admin claim from a non-loopback address. Keep `0`. |
| `AUTH_TOKEN_TTL_SECONDS` | `43200` | Session lifetime. |
| `AUTH_MAX_FAILED_LOGINS` / `AUTH_LOCKOUT_SECONDS` | `5` / `900` | Brute-force lockout. |
| `ALLOWED_ORIGINS` | `http://localhost:8000,http://127.0.0.1:8000` | CORS allow-list; also used for same-origin (CSRF) checks. |
| `MAX_UPLOAD_BYTES` | `52428800` | Upload cap (413 beyond it). |
| `DEFAULT_DB_PATH` | bundled sample | Database attached read-only at startup. |
| `RESTRICTED_TABLES` | – | Comma-separated tables only admins may read. |
| `LOG_LEVEL` | `INFO` | JSON log level. |
| `LOG_RETENTION_DAYS` | `30` | Audit/log retention; older files purged at startup. |
| `AUDIT_STORE_PROMPTS` | `0` | `1` stores full LLM prompts/responses; default stores lengths + SHA-256 only. |
| `AUDIT_STRICT` | `0` | `1` fails the request if an audit write fails. |

### Single sign-on (OIDC)

```bash
SSO_ISSUER=https://login.microsoftonline.com/<tenant>/v2.0
SSO_CLIENT_ID=<app registration client id>
SSO_CLIENT_SECRET=<client secret>            # omit for public clients with PKCE
SSO_REDIRECT_URI=https://console.example.com/api/auth/sso/callback
SSO_SCOPES="openid profile email"
SSO_ROLE_CLAIM=groups
SSO_ADMIN_GROUP=<group object id>
SSO_ANALYST_GROUP=<group object id>
SSO_DEFAULT_ROLE=viewer
SSO_LABEL="Microsoft Entra ID"
```

Users are provisioned just-in-time on first sign-in; role follows the configured group claim.
ID tokens are verified against the IdP JWKS (issuer, audience, expiry, nonce).

### Multi-factor authentication

Each user enrolls from **Settings → My Security** (secret + `otpauth://` URI for any authenticator
app). Once activated, login requires a 6-digit code; codes are replay-protected. Admins can reset a
lost authenticator with `POST /api/users/{id}/mfa/reset`.

---

## Row-level security

Assign a scope per user (admin UI → **Scope**, or `PATCH /api/users/{id}`):

```json
{"fact_sales_line": {"column": "branch_id", "values": [10, 11]}}
```

Every query touching `fact_sales_line` — including joins, CTEs and UNIONs — is rewritten to
`... WHERE branch_id IN (10, 11)`. An empty `values` list returns no rows rather than everything.
Admins bypass row policies. `RESTRICTED_TABLES` hides entire tables from non-admins.

---

## Architecture

```
Browser (vanilla JS, single page)
  │  same-origin cookies, SSE for chat
  ▼
FastAPI  ── security headers · request-id · JSON logs · CSRF origin check
  ├── auth (PBKDF2 · HMAC sessions · lockout · TOTP · RBAC)      ── console_state.db
  ├── sso  (OIDC code+PKCE, JWKS-verified ID token)              ── runtime_state.db
  ├── chat → scrub pasted data → leak-guard → LLM router → AST guardrail + RLS → DuckDB
  ├── ds_pipeline (local forecasting) · staging_reconciler (deterministic reconciliation)
  └── audit (query metadata, config, auth events)
  ▼
DuckDB: read-only `prod` + per-user in-memory `staging`
```

### Scaling

Coordination state (users, sessions, rate limits, SSO handshakes, audit) is shared through SQLite
with WAL and `BEGIN IMMEDIATE`, so it is correct across `--workers N` and across restarts.
DuckDB workspaces are process-local: run one worker, or scale out behind a proxy with sticky
sessions. Details and the upgrade path: [`docs/ADR-001-scaling-state.md`](docs/ADR-001-scaling-state.md).

---

## API surface (authenticated unless noted)

| Method | Path | Role |
|---|---|---|
| `GET` | `/api/health`, `/api/ready` | public |
| `POST` | `/api/auth/bootstrap` \| `/api/auth/login` \| `/api/auth/logout` | public / session |
| `GET` | `/api/auth/sso/login`, `/api/auth/sso/callback` | public (when configured) |
| `POST` | `/api/auth/password`, `/api/auth/mfa/enroll` \| `activate` \| `disable` | any user |
| `POST` | `/api/chat` | any user (60/min) |
| `POST` | `/api/query` | any user (60/min) — synchronous JSON: question in, SQL + rows out |
| `GET/POST` | `/api/catalog`, `/api/databases`, `/api/staging` | any user / analyst+ |
| `POST` | `/api/staging/sql`, `/api/staging/upload`, `/api/ds/predict` | analyst, admin |
| `GET/POST/PATCH` | `/api/users`, `/api/users/{id}` | admin |
| `POST` | `/api/users/{id}/password`, `/api/users/{id}/mfa/reset` | admin |
| `GET` | `/api/audit`, `/api/telemetry`, `/api/settings` | admin (telemetry: analyst+) |

---

## Quality gates

```bash
python -m unittest test_v2.py -v     # 43 core behaviour + security tests
pytest -q tests                      # 21 HTTP integration tests
ruff check .                         # lint
mypy                                 # types on the security-critical modules
pip-audit -r requirements.txt        # dependency CVE scan
```

CI runs all of the above on Python 3.11 and 3.12 (`.github/workflows/ci.yml`).

---

## Known limitations

- DuckDB staging workspaces are per process (see ADR-001).
- No self-service password reset by email; an admin resets passwords.
- Log files are not encrypted by the app — use encrypted volumes or ship to a SIEM.
- The bundled `data/` databases are synthetic samples, not production data.

See [`SECURITY.md`](SECURITY.md) for the security model, reporting process and deployment checklist.
