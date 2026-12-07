FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    BIND_HOST=0.0.0.0 \
    PORT=8000 \
    STATE_DIR=/app/state \
    CONSOLE_STATE_DB=/app/state/console_state.db \
    STATE_DB_PATH=/app/state/runtime_state.db

WORKDIR /app

RUN useradd -m -u 10001 consoleuser

COPY requirements.lock ./
# Locked + hashed: the build fails if a transitive dependency is swapped.
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

COPY app.py auth.py db_engine.py ds_pipeline.py leak_guard.py memory_logger.py \
     providers.py result_interpreter.py staging_reconciler.py \
     rls.py sso.py state_store.py totp.py observability.py ./
COPY static/ ./static/
COPY docs/ ./docs/

RUN mkdir -p /app/logs /app/uploads /app/state && chown -R consoleuser:consoleuser /app

USER consoleuser
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)" || exit 1

# Single worker by design: DuckDB staging workspaces are process-local (docs/ADR-001).
# Identity, sessions, rate limits and audit are shared via SQLite in /app/state, so a
# restart or a sticky-session scale-out does not lose security state.
CMD ["python", "-m", "uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers", "--forwarded-allow-ips", "*"]
