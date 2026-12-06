#!/usr/bin/env bash
# Create the warehouse schema (if missing) and run the ETL from src into dw.
# Safe to run any number of times; each run is logged in dw.etl_run / dw.etl_row_count.
#
# Usage (Git Bash / macOS / Linux), after load_source.sh:
#   ./run_etl.sh
# The connection string is read from ../.env (DATABASE_URL_UNPOOLED, see ../.env.example).
# Set PSQL if psql is not on PATH, e.g.
#   export PSQL="/c/Program Files/PostgreSQL/18/bin/psql.exe"
set -euo pipefail
cd "$(dirname "$0")"
PSQL="${PSQL:-psql}"

DATABASE_URL="$(grep '^DATABASE_URL_UNPOOLED=' ../.env | cut -d= -f2- | tr -d '"')"
run() { "$PSQL" "$DATABASE_URL" -X -q -v ON_ERROR_STOP=1 "$@"; }

run -f ../Warehouse_Schema/dw_schema.sql
run -f etl.sql
