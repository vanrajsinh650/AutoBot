#!/usr/bin/env bash
# Called only inside isolated_review.sh. No existing server or database is used.
set -euo pipefail
test "$(ip -o link | wc -l)" = 1
test "$AUTOBOT_DB_PATH" = "$PWD/logs/isolated.db"
test ! -e "$PWD/pg"
bin=${PGBIN:?Set PGBIN to a local PostgreSQL bin directory}
export AUTOBOT_PG_DSN=postgresql://postgres@127.0.0.1:55432/postgres
"$bin/initdb" --auth=trust -U postgres --no-locale --encoding=UTF8 -D "$PWD/pg" >init.log
"$bin/pg_ctl" -D "$PWD/pg" -o "-k $PWD -h 127.0.0.1 -p 55432" -l "$PWD/server.log" -w start
trap '"$bin/pg_ctl" -D "$PWD/pg" -m fast -w stop' EXIT
python -m pytest -q -rs --tb=short tests/test_staging_live_postgres.py
