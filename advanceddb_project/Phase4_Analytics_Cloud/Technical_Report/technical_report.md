# Aria Phase 4 Technical Report: Data warehouse, analytics and cloud deployment

Course project, Phase 4 · Team Aria · December 2026 · All data is synthetic.

## 1. Tools and setup

Aria sells diving and watersports gear online. In this phase we turned the Phase 2 database into a star-schema warehouse, built a dashboard on it, deployed it to the cloud and proved we can restore it from our own backup.

| Component | Version / detail |
|------|------------------|
| Cloud database | Neon serverless PostgreSQL **18.7**, Free plan, AWS **us-west-2 (Oregon)**, project `sweet-boat-25453384`, branch `production`, database `neondb` |
| ETL approach | Plain **SQL** (`ETL/etl.sql`), run with `psql` 18.7 by `run_etl.ps1` / `run_etl.sh`. A full reload in one transaction with built-in checks |
| BI tool | **Python + Plotly** 7.2.0 (Kaleido 1.5.2 for PNG export, psycopg2 2.9.13). `build_dashboard.py` writes a static HTML dashboard |
| Backup and restore | **pgAdmin 4** 9.19 with its bundled `pg_dump` / `pg_restore` 18 |

## 2. Data warehouse design

The warehouse lives in schema `dw` (`Warehouse_Schema/dw_schema.sql`). It is a star schema with one snowflaked arm (product → category): **2 fact tables and 5 dimension tables**, plus an ETL run log.

![Warehouse schema](../Warehouse_Schema/warehouse_schema.png)

**Grain**

- `fact_order_line`: one row is **one product on one paid order** (payment captured: `CONFIRMED`, `SHIPPED`, `DELIVERED` or `REFUNDED`). Measures: quantity, price paid, line revenue, allocated shipping and tax, delivery days.
- `fact_refund`: one row is **one refund request**, whatever its outcome. Measures: refund amount and days to resolve.

**Keys and relationships.** Each dimension has an integer surrogate primary key and keeps its source key as a unique column; `dim_date` uses `date_key` = yyyymmdd. Both facts reference `dim_date` and `dim_customer`; `fact_order_line` also references `dim_product` (→ `dim_category`) and `dim_carrier`. `order_id` is a degenerate dimension on both facts that links a refund to its order. Special members **Guest** (`customer_key = 0`) and **Not shipped** (`carrier_key = 0`) keep every foreign key NOT NULL.

**Hierarchies.** `dim_date`: day → month → quarter → year. `dim_product`: product → category. `dim_customer`: customer → city → region (province/state) → country.

## 3. ETL summary

`load_source` copies the Phase 2 tables into schema `src` on Neon; `etl.sql` then reloads every `dw` table in **one transaction**, logged in `dw.etl_run` / `dw.etl_row_count`. If any check fails, the run rolls back and the previous load stays. Detail, including T5 (revenue uses the price snapshotted at checkout), is in `ETL/transformations.md`.

| # | What was wrong | What we did | How we checked it |
|--|----------|----------|----------|
| T1 | Guest orders have no account, and staff accounts share the customer table | One Guest member for guest orders; only `user` accounts become customers | Guest lines in fact = guest lines on paid orders in `src` (43 orders); 10 staff/admin left out |
| T2 | `orders` holds failed, cancelled and out-of-stock checkouts | Only orders with a captured payment are loaded | Distinct orders in fact = paid orders in `src`: 434 loaded, 46 left out |
| T3 | Shipping and tax are per order, but the grain is per line | Allocated by share of subtotal; the last line takes the rounding remainder | Per order, allocations add back to the order totals; plain rounding was off by 1 cent on 57 orders |
| T4 | Timestamps are UTC, so late-evening events land on the next day | Converted to `America/Toronto` before picking the date key | 44 refund dates move day, no order dates do |
| T6 | Delivery time is not stored | `delivery_days` = delivered day − shipped day, NULL until delivered | CHECK ≥ 0; every delivered line has a value (1–10 days) |

**Row counts, source to warehouse** (`loaded = source − filtered + added`):

| Table | Source | Filtered | Added | Loaded |
|---|---:|---:|---:|---:|
| dim_date | 365 | 0 | 0 | 365 |
| dim_category | 6 | 0 | 0 | 6 |
| dim_product | 200 | 0 | 0 | 200 |
| dim_customer | 210 | 10 | 1 | 201 |
| dim_carrier | 4 | 0 | 1 | 5 |
| fact_order_line | 979 | 95 | 0 | 884 |
| fact_refund | 137 | 0 | 0 | 137 |

**Running it twice gives the same result.** The reload restarts identities and inserts in source-key order, so the same source gives the same rows and keys. On Neon, runs 1 and 2 logged identical counts for all seven tables and an identical md5 hash of every `fact_order_line` row.

## 4. Analytics dashboard

`Analytics_Dashboard/build_dashboard.py` queries the warehouse read-only and writes `dashboard.html` with five KPI tiles, four charts, their explanations and the recommendations, all generated from the same query results. Headline KPIs for October 2025 to September 2026: **revenue $160,081** (products, before shipping and tax), **434 paid orders**, **average order $368.85**, **refund rate 13.8%** (60 orders) and **average delivery 4.70 days**.

| | |
|---|---|
| ![Monthly revenue](../Analytics_Dashboard/screenshots/1_monthly_revenue.png) | ![Refunded share of revenue by category](../Analytics_Dashboard/screenshots/2_category_refunds.png) |
| ![Delivery time by carrier and shipping method](../Analytics_Dashboard/screenshots/3_delivery_time.png) | ![Refund rate by carrier](../Analytics_Dashboard/screenshots/4_carrier_refunds.png) |

| Chart (KPI) | What it shows | Decision it supports |
|-------|---------------|--------|
| **1. Monthly revenue** (usage growth) | Revenue by month of payment. Peak: July 2026, $23,570 from 59 orders. Low: March 2026, $6,863. | When to stock for the summer peak and when to run a promotion. |
| **2. Refunded share of revenue by category** (refund rate) | Masks & Snorkels loses 16.8% of its revenue to refunds (21 of 133 orders); Fins & Boots 6.5%. | Which product lines need a sizing guide or supplier review. |
| **3. Delivery time by carrier and method** (service response time) | Days from shipped to delivered, once per order. Standard: Purolator 4.08 days; Canada Post, the busiest (108 orders), 5.96. | The default carrier for each shipping method. |
| **4. Refund rate by carrier** | FedEx 23.0% (17 of 74 orders), Purolator 10.3%, all orders 13.8%. | Whether a carrier is costing us refunds. |

**Recommendations**

1. **Make Purolator the default Standard carrier and reduce FedEx volume first.** Purolator delivers Standard orders 1.88 days faster than Canada Post (4.08 vs 5.96 days) and has the lowest refund rate (10.3% vs FedEx's 23.0%).
2. **Review Masks & Snorkels before the next reorder.** 16.8% of its revenue is refunded, 2.6× the rate for Fins & Boots. Add a fit and sizing guide and check refund reasons with the supplier.
3. **Order summer stock by May and run a promotion in February and March.** June to August brought in $51,370 (32.1% of revenue). February and March together brought in only $15,847.

These are correlations in one year of synthetic data; before acting on recommendation 1, check whether FedEx refunds cite damage or late delivery.

## 5. Cloud deployment

`psql` on the team laptop loads the source from the repository into schema `src` on Neon over TLS, and `etl.sql` builds `dw` inside Neon. The dashboard script reads `dw` and writes HTML and PNGs into the repository. pgAdmin backups are kept on the laptop, outside the repository, and Neon keeps its own 6-hour history for point-in-time restore (Free plan).

![Cloud architecture](../Cloud_Deployment/architecture.png)

**Check query and baseline.** `Cloud_Deployment/check_query.sql` returns each table's row count (365, 6, 200, 201, 5, 884 and 137), one total (line revenue 160,081.36) and one known record (order item 2). Its Neon output is saved as `baseline.txt` (Appendix B).

**Size, compute and performance (Neon console).** The project uses **[TODO: storage] MB** of storage, and the organization has used **[TODO: compute] CU-hours** of compute since it was created on 6 December 2026. On the Free plan, the compute suspends after about 5 minutes without queries (scale to zero). **Performance observation:** after the database had been idle, the first run of the check query took **[TODO: cold] s** in pgAdmin, and an immediate second run took **[TODO: warm] s**. The difference is Neon restarting the compute. It does not matter for a nightly ETL or a dashboard rebuild; a customer-facing app would need the compute kept awake on a paid plan.

## 6. Restore drill

We backed up `neondb` with pgAdmin, wrote 8 rows after the backup (ETL run 4), dropped `dw.fact_order_line`, and restored with pgAdmin (custom format, clean + IF EXISTS). The check query then matched `baseline.txt` exactly. Screenshots: Appendix A.

| RTO / RPO log | Value |
|------|----------|
| Backup file | `aria_dw_20261207_0459.backup`, 262 KB, kept on the laptop outside the repository |
| T_backup | 2026-12-07 05:01:21 UTC |
| Last write before failure | 05:05:33 UTC (ETL run 4) |
| T_failure | 05:07:42 UTC (`DROP TABLE dw.fact_order_line`) |
| T_restored | 05:13:56 UTC (restore started 05:09:43) |
| Check query matches baseline? | **Yes**, all 9 rows |
| **Achieved RPO** (T_failure − T_backup) | **6 min 21 s** |
| **Rows lost** | **8** (1 `etl_run` + 7 `etl_row_count`). `max(run_id)` went from 4 back to 3; no warehouse rows lost |
| **Achieved RTO** (T_restored − T_failure) | **6 min 14 s** |

## 7. Deployment choice, rejected alternatives and promised RPO/RTO

**We chose Neon** because it runs PostgreSQL 18 like our development setup, so our SQL, `psql` and pgAdmin backups work unchanged. It is free at our size, scales to zero when idle, needs no network setup, and its history window is a second recovery path.

**Rejected alternatives**

- **AWS RDS for PostgreSQL.** Mature managed PostgreSQL, but a provisioned instance is billed while it is on, queried or not, and needs a VPC, security groups and an instance size chosen up front: too much cost and setup for a warehouse queried a few times a day.
- **Azure SQL Database.** It is SQL Server, so the schema, ETL and check query would need rewriting in T-SQL, and we would lose the `pg_dump`/`pg_restore` and pgAdmin tools our restore drill relies on.

**What we would promise for this warehouse**

- **RPO 24 hours** from a nightly `pg_dump` backup kept off Neon. The warehouse only changes when the ETL runs and the source can always be reloaded, so a day is acceptable. Mistakes noticed quickly can be undone to the second with Neon's history window.
- **RTO 1 hour.** The drill took about 6 minutes with someone already at the keyboard; an hour leaves time to notice the failure, reach someone and restore a larger database.

## 8. On-premises vs cloud management

| | On-premises PostgreSQL | Cloud (Neon) |
|--|------|------|
| **Cost** | Up-front hardware, plus power, space and admin time, busy or not. | No up-front cost; pay for storage and compute used (free at our size), but bills grow with usage and are harder to predict. |
| **Flexibility** | Full control of versions, extensions, configuration and data location, but every patch and backup is our job. | The provider patches and runs the servers and new databases take seconds, but we depend on its features, limits and regions. |
| **Scalability** | Limited by the hardware we own; growing takes weeks of buying and installing, sized for peak load. | Compute scales up within limits and down to zero; storage grows on demand; a bigger plan is minutes away. |

For our small, seasonal workload the cloud wins; on-premises fits data that must stay on site or a large, steady load.

## 9. Individual contributions

| Member | Role | Specific tasks this phase |
|----|-----|------------|
| Ethan Pelletier | Warehouse and cloud lead | Neon project; star schema, `dw_schema.sql` and diagram; SQL ETL, load/run scripts and `transformations.md`; check query and baseline; architecture diagram; restore-drill runbook; most of the README. |
| Drew Temple-Smith | Dashboard, restore drill and report | Plotly dashboard (`build_dashboard.py`): KPIs, charts, explanations, recommendations; ran the restore drill and completed the RTO/RPO log; Neon console metrics and cold-start test; this report; README dashboard section. |
| Brayden Nickel | [TODO: Brayden to fill in] | [TODO: Brayden to fill in] |
| Kyle Castillo | [TODO: Kyle to fill in] | [TODO: Kyle to fill in] |

## Appendix A: Restore drill screenshots

![Before: check query in pgAdmin on Aria Neon](../Cloud_Deployment/drill_screenshots/1_before.png)

![Backup finished (pgAdmin Processes, local time UTC−6)](../Cloud_Deployment/drill_screenshots/2_backup.png)

![ETL run 4 written after the backup](../Cloud_Deployment/drill_screenshots/3_run_after_backup.png)

![Check query fails after DROP TABLE](../Cloud_Deployment/drill_screenshots/4_failure.png)

![Restore finished (pgAdmin Processes)](../Cloud_Deployment/drill_screenshots/5_restore.png)

![Compare-Object returns no differences between baseline.txt and after_restore.txt](../Cloud_Deployment/drill_screenshots/6_compare.png)

## Appendix B: Check-query baseline (`Cloud_Deployment/baseline.txt`)

```text
 sort |  check_type  |               item                |  value
------+--------------+-----------------------------------+----------------------------------------------------------
    1 | row count    | dw.dim_date                       | 365
    2 | row count    | dw.dim_category                   | 6
    3 | row count    | dw.dim_product                    | 200
    4 | row count    | dw.dim_customer                   | 201
    5 | row count    | dw.dim_carrier                    | 5
    6 | row count    | dw.fact_order_line                | 884
    7 | row count    | dw.fact_refund                    | 137
    8 | total        | sum(fact_order_line.line_revenue) | 160081.36
    9 | known record | fact_order_line order_item_id = 2 | 2025-10-01 | GEN-REG1-03 | 1 | 450.45 | 54.06 | Purolator | DELIVERED
(9 rows)
```

The output after the restore (`after_restore.txt`) is identical.
