#!/bin/bash
# ════════════════════════════════════════════════════════════════
#  AutoBot — Live Postgres integration test runner
#
#  Runs tests/test_staging_live_postgres.py against a real PostgreSQL
#  server. Manages a disposable, user-space PostgreSQL (no Docker, no
#  sudo required):
#    - initializes a throwaway data directory if missing;
#    - starts the server on loopback:$PGPORT if not already running;
#    - creates the staging database if missing;
#    - runs the live tests.
#
#  The server is left running afterwards; set STOP_PG_AFTER=1 to stop it.
#
#  Usage:
#    bash scripts/run_live_pg_test.sh
#    STOP_PG_AFTER=1 bash scripts/run_live_pg_test.sh
#
#  Env overrides:
#    PGDATA  (default /tmp/opencode/pgdata)
#    PGPORT  (default 55432)
#    PGBIN   (default ~/.local/share/mamba/envs/pg/bin)
#    PGUSER  (default autobot_staging)
#    PGDB    (default autobot_staging)
# ════════════════════════════════════════════════════════════════
set -e

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

PGDATA="${PGDATA:-/tmp/opencode/pgdata}"
PGPORT="${PGPORT:-55432}"
PGBIN="${PGBIN:-$HOME/.local/share/mamba/envs/pg/bin}"
PGUSER="${PGUSER:-autobot_staging}"
PGDB="${PGDB:-autobot_staging}"

# ── Locate the PostgreSQL binaries ──────────────────────────────
if [ ! -x "$PGBIN/pg_ctl" ]; then
  echo "❌ PostgreSQL binaries not found at: $PGBIN"
  echo ""
  echo "   This script expects a user-space PostgreSQL 16 (e.g. via micromamba)."
  echo "   To create one (no sudo):"
  echo ""
  echo "     curl -Ls https://micro.mamba.pm/api/micromamba/linux-64/latest | tar -xvj bin/micromamba"
  echo "     MAMBA_ROOT_PREFIX=\$HOME/.local/share/mamba ./bin/micromamba \\"
  echo "       create -y -n pg -c conda-forge postgresql=16"
  echo ""
  echo "   Or point PGBIN at any PostgreSQL 16 bin/ directory:"
  echo "     PGBIN=/path/to/pg/bin bash scripts/run_live_pg_test.sh"
  exit 1
fi
echo "✓ PostgreSQL: $("$PGBIN/postgres" --version)"

# ── Initialize the data directory if needed ──────────────────────
if [ ! -f "$PGDATA/PG_VERSION" ]; then
  echo "📦 Initializing throwaway data directory: $PGDATA"
  rm -rf "$PGDATA"
  "$PGBIN/initdb" -D "$PGDATA" -U "$PGUSER" >/dev/null
else
  echo "✓ Data directory: $PGDATA"
fi

# ── Start the server if not running ──────────────────────────────
if "$PGBIN/pg_isready" -h 127.0.0.1 -p "$PGPORT" >/dev/null 2>&1; then
  echo "✓ PostgreSQL already running on 127.0.0.1:$PGPORT"
else
  echo "🚀 Starting PostgreSQL on 127.0.0.1:$PGPORT"
  "$PGBIN/pg_ctl" -D "$PGDATA" -l "$PGDATA/server.log" \
    -o "-p $PGPORT -c listen_addresses=127.0.0.1" start >/dev/null
  for _ in $(seq 1 30); do
    "$PGBIN/pg_isready" -h 127.0.0.1 -p "$PGPORT" >/dev/null 2>&1 && break
    sleep 1
  done
fi

# ── Create the database if missing ───────────────────────────────
if ! "$PGBIN/psql" -h 127.0.0.1 -p "$PGPORT" -U "$PGUSER" -d postgres -tAc \
      "SELECT 1 FROM pg_database WHERE datname='$PGDB';" 2>/dev/null | grep -q 1; then
  echo "🗄  Creating database: $PGDB"
  "$PGBIN/psql" -h 127.0.0.1 -p "$PGPORT" -U "$PGUSER" -d postgres \
    -c "CREATE DATABASE $PGDB;" >/dev/null
fi

# ── Run the live tests ───────────────────────────────────────────
echo ""
echo "🧪 Running live Postgres integration tests..."
echo ""
set +e
AUTOBOT_PG_HOST=127.0.0.1 AUTOBOT_PG_PORT="$PGPORT" AUTOBOT_PG_DB="$PGDB" \
AUTOBOT_PG_USER="$PGUSER" AUTOBOT_PG_PASSWORD= \
  .venv/bin/python -m pytest tests/test_staging_live_postgres.py -v
TEST_RC=$?
set -e

# ── Optionally stop the server ───────────────────────────────────
if [ "${STOP_PG_AFTER:-0}" = "1" ]; then
  echo ""
  echo "🛑 Stopping PostgreSQL (STOP_PG_AFTER=1)"
  "$PGBIN/pg_ctl" -D "$PGDATA" stop -m fast >/dev/null
fi

exit $TEST_RC