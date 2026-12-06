# Restore drill: back up, break, restore, verify

Goal: show we can recover the cloud warehouse from our own backup, and measure the RPO
(how much data we lost) and the RTO (how long recovery took).

- Database: Neon project `sweet-boat-25453384`, branch `production`, database `neondb`
  (PostgreSQL 18.7, AWS us-west-2)
- Backup tool: pgAdmin 4 (its bundled `pg_dump` / `pg_restore` 18, the same major version
  as the server)
- Baseline: [`baseline.txt`](baseline.txt), the output of [`check_query.sql`](check_query.sql)
  after the first load

Write every time down from the same clock. The easiest way is `SELECT now();` in the pgAdmin
Query Tool, which gives the server time in UTC.

## 0. Connect pgAdmin to Neon (once)

Register a new server in pgAdmin:

| Field | Value |
|---|---|
| Host | the host part of `DATABASE_URL_UNPOOLED` in `../.env` (the one **without** `-pooler`) |
| Port | 5432 |
| Maintenance database | `neondb` |
| Username / password | from the same URL (`postgresql://<user>:<password>@<host>/neondb`) |
| SSL mode (Parameters tab) | `require` |

Don't let pgAdmin save the password if others use the machine. Don't screenshot the
password or the full URL.

## 1. Confirm the starting state

Open the Query Tool on `neondb`, run `check_query.sql`, and compare it with `baseline.txt`.
All 9 rows must match. Screenshot the result.

## 2. Back up

1. Right-click `neondb` → **Backup...**
2. Filename: `aria_dw_<yyyymmdd_hhmm>.backup`, saved **outside the repo**
   (for example `Documents\aria_backups\`). Backups hold data and never go in git.
3. Format: **Custom**. Encoding: UTF8.
4. Data Options tab → Do not save: **Owner** and **Privileges**. Neon roles differ between
   projects, so this keeps the restore free of permission errors.
5. Click **Backup** and wait for "Successfully completed".
6. Record **T_backup** = the time the backup started. `pg_dump` takes a consistent snapshot at
   that moment, so this is the recovery point.
7. Screenshot the completed backup in the Processes tab. Note the file size.

## 3. Write something after the backup (so the RPO is measurable)

Run the ETL once more from a terminal:

```powershell
.\ETL\run_etl.ps1
```

This adds 1 row to `dw.etl_run` and 7 rows to `dw.etl_row_count`. The warehouse data itself
stays identical. These 8 rows were written after the backup, so the restore will lose them.
That is exactly what an RPO measures. Record the new run id:

```sql
SELECT max(run_id) FROM dw.etl_run;
```

## 4. Break the cloud copy

In the Query Tool:

```sql
SELECT now();                     -- T_failure
DROP TABLE dw.fact_order_line;
```

Run `check_query.sql` again. It should fail with
`relation "dw.fact_order_line" does not exist`. Screenshot the error.

## 5. Restore

1. Right-click `neondb` → **Restore...**
2. Format: **Custom or tar**. Filename: the `.backup` file from step 2.
3. Data Options tab → Do not save: **Owner** and **Privileges**.
4. Query Options tab → **Clean before restore** and **Include IF EXISTS clause** on. This drops
   and recreates every object from the backup, so the result is exactly the backup.
5. Click **Restore** and wait for "Successfully completed".
6. Record **T_restored** = the time it finished.

## 6. Verify

Run `check_query.sql` in the pgAdmin Query Tool and screenshot it. Then save the same output
as `after_restore.txt` next to `baseline.txt` with psql, from the Phase 4 folder:

```powershell
$url = ((Select-String -Path .env -Pattern '^DATABASE_URL_UNPOOLED=').Line -split '=', 2)[1].Trim('"')
& 'C:\Program Files\PostgreSQL\18\bin\psql.exe' $url -X -f .\Cloud_Deployment\check_query.sql -o .\Cloud_Deployment\after_restore.txt
```

All 9 rows must match the baseline:

```powershell
Compare-Object (Get-Content .\Cloud_Deployment\baseline.txt | Select-Object -Skip 4) (Get-Content .\Cloud_Deployment\after_restore.txt)
```

No output means they match. (`-Skip 4` skips the baseline's comment header and blank line.)
Screenshot the matching result.

Count the rows lost:

```sql
SELECT max(run_id) FROM dw.etl_run;   -- back to the run id from before step 3
```

## 7. RTO / RPO log

| Item | Value |
|---|---|
| Backup file and size | |
| T_backup (UTC) | |
| Last write before failure (step 3, UTC) | |
| T_failure (UTC) | |
| T_restored (UTC) | |
| Check query matches baseline? | yes / no |
| **Achieved RPO** = T_failure - T_backup | |
| **Rows lost** (written after the backup) | 8 expected: 1 `etl_run` + 7 `etl_row_count` |
| **Achieved RTO** = T_restored - T_failure | |
| Restore method | pgAdmin Restore, custom format, clean + if exists |
| Notes / problems hit | |

Neon also keeps its own history (the Free plan restore window is 6 hours), so a branch could
be restored to just before the `DROP` with almost no data lost. The drill deliberately uses our
own pgAdmin backup, because that is the copy we control and keep outside Neon.
