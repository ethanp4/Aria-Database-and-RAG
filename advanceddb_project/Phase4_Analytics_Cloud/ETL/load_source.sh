#!/usr/bin/env bash
# Load the Phase 2 OLTP tables and seed into the "src" schema of the cloud database.
# The ETL (run_etl.sh) reads from src and writes the warehouse into the "dw" schema.
#
# WARNING: drops and recreates the src schema, so every run starts from the same data.
#
# Usage (Git Bash / macOS / Linux), from any folder:
#   ./load_source.sh
# The connection string is read from ../.env (DATABASE_URL_UNPOOLED, see ../.env.example).
# Set PSQL if psql is not on PATH, e.g.
#   export PSQL="/c/Program Files/PostgreSQL/18/bin/psql.exe"
set -euo pipefail
cd "$(dirname "$0")"
PSQL="${PSQL:-psql}"
PHASE2=../../Phase2_Implementation/SQL_Scripts

DATABASE_URL="$(grep '^DATABASE_URL_UNPOOLED=' ../.env | cut -d= -f2- | tr -d '"')"
run() { "$PSQL" "$DATABASE_URL" -X -q -v ON_ERROR_STOP=1 "$@"; }

run -c 'SET client_min_messages = warning' -c 'DROP SCHEMA IF EXISTS src CASCADE' -c 'CREATE SCHEMA src'
for f in 01_tables.sql 02_indexes.sql 03_seed.sql; do
  echo "== $f"
  run -c 'SET search_path TO src' -f "$PHASE2/$f"
done
echo "src is loaded."
