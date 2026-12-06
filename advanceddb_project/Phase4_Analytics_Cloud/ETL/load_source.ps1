# Load the Phase 2 OLTP tables and seed into the "src" schema of the cloud database.
# The ETL (run_etl.ps1) reads from src and writes the warehouse into the "dw" schema.
#
# WARNING: drops and recreates the src schema, so every run starts from the same data.
#
# Usage (Windows PowerShell):
#   .\load_source.ps1
# The connection string is read from ..\.env (DATABASE_URL_UNPOOLED, see ..\.env.example).
# Set $env:PSQL if psql is not on PATH (default: PostgreSQL 18's install folder).
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$psql = $env:PSQL
if (-not $psql) {
    $default = 'C:\Program Files\PostgreSQL\18\bin\psql.exe'
    if (Test-Path $default) { $psql = $default } else { $psql = 'psql' }
}
$phase2 = '..\..\Phase2_Implementation\SQL_Scripts'

$envLine = Select-String -Path '..\.env' -Pattern '^DATABASE_URL_UNPOOLED=' | Select-Object -First 1
if (-not $envLine) { throw 'DATABASE_URL_UNPOOLED is missing from ..\.env' }
$databaseUrl = $envLine.Line.Split('=', 2)[1].Trim('"')

function Invoke-Psql([string[]]$PsqlArgs) {
    # psql prints NOTICEs on stderr; Windows PowerShell would treat those as errors under
    # 'Stop', so judge success by psql's exit code (ON_ERROR_STOP makes it non-zero on failure).
    $ErrorActionPreference = 'Continue'
    & $psql $databaseUrl -X -q -v ON_ERROR_STOP=1 @PsqlArgs 2>&1 | ForEach-Object { "$_" }
    if ($LASTEXITCODE -ne 0) { throw "psql failed: $PsqlArgs" }
}

Invoke-Psql @('-c', 'SET client_min_messages = warning', '-c', 'DROP SCHEMA IF EXISTS src CASCADE', '-c', 'CREATE SCHEMA src')
foreach ($f in '01_tables.sql', '02_indexes.sql', '03_seed.sql') {
    Write-Host "== $f"
    Invoke-Psql @('-c', 'SET search_path TO src', '-f', (Join-Path $phase2 $f))
}
Write-Host 'src is loaded.'
