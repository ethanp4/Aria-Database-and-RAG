# Aria Phase 4: data warehouse, analytics and cloud

Phase 4 turns the Phase 2 transactional data into a star-schema data warehouse, loads it
with a SQL ETL, runs it on Neon (serverless PostgreSQL), and proves we can restore it from
our own backup. A Plotly dashboard reads from the warehouse. **All data is synthetic.**

## What is in each folder

| Folder | Contents |
|---|---|
| `Warehouse_Schema/` | `dw_schema.sql` creates the warehouse (schema `dw`): 5 dimensions, 2 facts, the ETL run log. Grain and hierarchies are in its header. `warehouse_schema.png` is the diagram; `.mmd` is its Mermaid source. |
| `ETL/` | `load_source` loads the Phase 2 tables into schema `src`. `etl.sql` rebuilds `dw` from `src` in one transaction with built-in checks. `run_etl` runs the schema script and the ETL. Each script has a `.sh` and a `.ps1` version. `transformations.md` documents every transformation (what was wrong, what we did, how we checked it) and the row counts. |
| `Analytics_Dashboard/` | The Plotly dashboard, its screenshots and the explanation of each chart *(in progress)*. |
| `Cloud_Deployment/` | `check_query.sql` (row counts, one total, one known record) and its saved `baseline.txt`. `architecture.png` is the cloud architecture diagram (`.mmd` source). `restore_drill.md` is the backup / break / restore runbook with the RTO/RPO log. |
| `Technical_Report/` | The technical report *(in progress)*. |

## Warehouse at a glance

| Table | Grain / role | Rows |
|---|---|---:|
| `fact_order_line` | one product on one paid order | 884 |
| `fact_refund` | one refund request | 137 |
| `dim_date` | day → month → quarter → year | 365 |
| `dim_product` → `dim_category` | product → category | 200 / 6 |
| `dim_customer` | customer → city → region → country, plus one Guest member | 201 |
| `dim_carrier` | carrier, plus "Not shipped" | 5 |

![Warehouse schema](Warehouse_Schema/warehouse_schema.png)

## Tools and versions

| Tool | Version | Used for |
|---|---|---|
| Neon (serverless PostgreSQL) | PostgreSQL 18.7, AWS us-west-2 (Oregon) | the cloud warehouse |
| `psql` | 18.7 (PostgreSQL Windows installer) | running the load, ETL and check scripts |
| pgAdmin 4 | 9.19 | backup and restore drill |
| Neon CLI (`neon`) | 9.15.0 | linking the project and writing `.env` (optional) |
| Mermaid CLI (`@mermaid-js/mermaid-cli`) | 11.4.2 | rendering the diagrams (optional, PNGs are committed) |
| Python + Plotly | *(added with the dashboard)* | the dashboard |

The ETL is plain SQL

## Credentials

The scripts read the connection string from `Phase4_Analytics_Cloud/.env`, which git ignores.

Either:
- copy [`.env.example`](.env.example) to `.env` and paste the two connection strings from
  the Neon console (**Connect**, with and without connection pooling), or
- run the Neon CLI in this folder, which writes `.env` for you:
  ```powershell
  New-Item -ItemType File .env
  neon init -y --org-id <org-id> --project-id <project-id> --branch production --no-config
  ```

Scripts use `DATABASE_URL_UNPOOLED` (the direct connection), which `pg_dump` and long
transactions need. Teammates get the connection string from the project owner over a
private channel, or their own access through a Neon organization invite.

## Rebuild the warehouse and load it into the cloud

Needs `psql` 18. The scripts look for it in `C:\Program Files\PostgreSQL\18\bin` on Windows,
otherwise on `PATH`, or wherever `PSQL` points.

Windows PowerShell, from this folder:

```powershell
.\ETL\load_source.ps1
```
```powershell
.\ETL\run_etl.ps1
```

Git Bash / macOS / Linux:

```bash
./ETL/load_source.sh
./ETL/run_etl.sh
```

1. `load_source` drops and recreates schema `src` on Neon and loads the Phase 2 scripts
   (`../Phase2_Implementation/SQL_Scripts/01_tables.sql`, `02_indexes.sql`, `03_seed.sql`).
   About 10 seconds.
2. `run_etl` creates schema `dw` if it is missing, then runs `ETL/etl.sql`. That empties and
   reloads every warehouse table in one transaction, checks the result and prints the row
   counts. If a check fails, nothing changes. Under 1 second.

`run_etl` can be run any number of times. Each run gives the same rows and keys and is
logged in `dw.etl_run` / `dw.etl_row_count`. See `ETL/transformations.md` for how to compare
two runs.

To check the deployment against the baseline:

```powershell
& 'C:\Program Files\PostgreSQL\18\bin\psql.exe' ((Select-String -Path .env -Pattern '^DATABASE_URL_UNPOOLED=').Line -split '=', 2)[1].Trim('"') -X -f .\Cloud_Deployment\check_query.sql
```

The output must match `Cloud_Deployment/baseline.txt`.

## Cloud architecture

![Cloud architecture](Cloud_Deployment/architecture.png)

Backups made with pgAdmin are kept on the team laptop, outside the repo. Neon also keeps a
6-hour history window (Free plan) for point-in-time restore. The full drill is in
[`Cloud_Deployment/restore_drill.md`](Cloud_Deployment/restore_drill.md).

## Dashboard

*(Links and screenshots are added with the dashboard.)*
