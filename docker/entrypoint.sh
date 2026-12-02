#!/bin/bash
# =============================================================================
# SHATTERED KANDOR Entrypoint
# Waits for PostgreSQL and starts the application
# =============================================================================

set -e
umask 077

echo "=============================================="
echo "  SHATTERED KANDOR - Starting Up"
echo "=============================================="

# -----------------------------------------------------------------------------
# Wait for PostgreSQL
# -----------------------------------------------------------------------------
if [ -z "${DATABASE_URL:-}" ] && [ -n "${PGHOST:-}" ]; then
    DATABASE_URL=$(python -c 'from arkham_frame.database_url import database_url; print(database_url(""))')
    export DATABASE_URL
fi
if [ -n "$DATABASE_URL" ]; then
    echo "Waiting for PostgreSQL..."

    # Extract host and port from DATABASE_URL
    # Format: postgresql://user:pass@host:port/db
    DB_HOST=$(python -c 'import os, urllib.parse; print(urllib.parse.urlsplit(os.environ["DATABASE_URL"]).hostname or "localhost")')
    DB_PORT=$(python -c 'import os, urllib.parse; print(urllib.parse.urlsplit(os.environ["DATABASE_URL"]).port or 5432)')

    # Default port if not specified
    DB_PORT=${DB_PORT:-5432}

    # Wait up to 60 seconds for PostgreSQL
    for i in {1..60}; do
        if pg_isready -h "$DB_HOST" -p "$DB_PORT" > /dev/null 2>&1; then
            echo "PostgreSQL is ready!"
            break
        fi
        echo "Waiting for PostgreSQL ($i/60)..."
        sleep 1
    done

    if ! pg_isready -h "$DB_HOST" -p "$DB_PORT" > /dev/null 2>&1; then
        echo "PostgreSQL did not become ready" >&2
        exit 1
    fi

    # -------------------------------------------------------------------------
    # Run database migrations (idempotent - safe to run multiple times)
    # -------------------------------------------------------------------------
    echo "Running database migrations..."

    # Check if cleanup_stale_workers function exists (a reliable indicator that
    # the full 001_consolidation.sql migration has run, not just partial schemas)
    MIGRATION_COMPLETE=$(psql "$DATABASE_URL" -tAc "SELECT 1 FROM pg_proc WHERE proname = 'cleanup_stale_workers' AND pronamespace = 'arkham_jobs'::regnamespace" 2>/dev/null || echo "0")

    if [ "$MIGRATION_COMPLETE" != "1" ]; then
        echo "  Running database migrations..."
        if [ -f "/app/migrations/001_consolidation.sql" ]; then
            psql "$DATABASE_URL" -f /app/migrations/001_consolidation.sql 2>&1 | grep -E "^(NOTICE|ERROR)" || true
            echo "  Database migrations complete."
        else
            echo "  Warning: Migration file not found, skipping..."
        fi
    else
        echo "  Database already initialized."
    fi
fi

# -----------------------------------------------------------------------------
# Display configuration
# -----------------------------------------------------------------------------
echo ""
echo "Configuration:"
echo "  DATABASE_URL: ${DATABASE_URL:+[configured]}"
if [ -n "${LLM_ENDPOINT:-${LM_STUDIO_URL:-}}" ]; then echo "  LLM endpoint configured"; fi
echo "  EMBED_MODEL: ${EMBED_MODEL:-[not set - semantic search disabled]}"
echo "  ARKHAM_SERVE_SHELL: ${ARKHAM_SERVE_SHELL:-false}"
echo ""

# -----------------------------------------------------------------------------
# Start the application
# -----------------------------------------------------------------------------
if [ ! -w /app/data_silo ]; then
    echo "Data volume needs ownership for UID 10001. See STARTUP.md, Upgrading existing Docker installations." >&2
    exit 1
fi
echo "Starting ArkhamFrame..."
echo ""

exec python -m uvicorn arkham_frame.main:app \
    --host 0.0.0.0 \
    --port 8100 \
    --no-proxy-headers \
    --no-access-log \
    --log-level info
