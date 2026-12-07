# Create the warehouse schema (if missing) and run the ETL from src into dw.
# Safe to run any number of times; each run is logged in dw.etl_run / dw.etl_row_count.
#
# Usage (Windows PowerShell), after load_source.ps1:
#   .\run_etl.ps1
# The connection string is read from ..\.env (DATABASE_URL_UNPOOLED, see ..\.env.example).
# Set $env:PSQL if psql is not on PATH (default: PostgreSQL 18's install folder).
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$psql = $env:PSQL
if (-not $psql) {
    $default = 'C:\Program Files\PostgreSQL\18\bin\psql.exe'
    if (Test-Path $default) { $psql = $default } else { $psql = 'psql' }
}

$envLine = Select-String -Path '..\.env' -Pattern '^DATABASE_URL_UNPOOLED=' | Select-Object -First 1
if (-not $envLine) { throw 'DATABASE_URL_UNPOOLED is missing from ..\.env' }
$databaseUrl = $envLine.Line.Split('=', 2)[1].Trim('"')

foreach ($f in '..\Warehouse_Schema\dw_schema.sql', 'etl.sql') {
    # see load_source.ps1 for why stderr is not treated as an error
    $ErrorActionPreference = 'Continue'
    & $psql $databaseUrl -X -q -v ON_ERROR_STOP=1 -f $f 2>&1 | ForEach-Object { "$_" }
    if ($LASTEXITCODE -ne 0) { throw "psql failed on $f" }
}
