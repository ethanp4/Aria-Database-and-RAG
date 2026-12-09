# Business-scenario seed data (`seed_business`)

`python manage.py seed_business` fills a development database with 12 months of synthetic
business data for the Aria scenario: a mid-sized diving and watersports retailer selling online
across Canada and the United States, ~10,000 orders a month, 350 staff.

**All data is synthetic.** Names are random combinations from a committed list
(`aria_project/core/seed/names.py`), emails use the reserved `example.test` domain, phone
numbers the fictional `555-01xx` range, payments a fake token and 4 random digits. Never load
real customer data with this command and never run it against a production database.

## What it creates (full scale, `--scale 1`)

| Data | Amount |
|---|---|
| Staff accounts | 350 (340 `staff` in fulfilment, customer service, finance, delivery + 10 `admin`); department and job title in `Profile` |
| Customers | 60,000 (`user`), ~60% Canada / ~40% US, province/state spread by population; shipping and billing addresses |
| Catalogue | 8 categories, ~150 SKUs with cost, photos (one per category plus gloves, hoods and boots; mapping in `products/photos.py`, `fill_product_images --apply` brings an older seed up to date), attributes and size charts. Sized lines follow the Ask Aria convention (`attributes.family` + `attributes.size`, one SKU per size) and carry compatibility facts (regulator `connection` DIN/yoke, `inflator_fitting`, `tank_mount`, wetsuit `thickness_mm`) |
| Orders | ~120,000 over the 12 months ending today, summer peak and a Nov/Dec bump (Black Friday week), 1–4 lines each, ~18% guest checkouts |
| Payments | ~97% captured; declines and timeouts leave the order `PAYMENT_FAILED` (never Confirmed); a few `OUT_OF_STOCK` races (voided) |
| Shipping | carriers and tracking numbers; recent orders still `CONFIRMED` (awaiting shipment) or `SHIPPED` |
| Refunds | ~4% of orders, realistic reasons, risk scores, decisions by customer-service staff, payouts by finance; a few still open (requested / approved) for the staff queue, some high risk; duplicate attempts flagged for admin review |
| Stock | an opening balance, every sale, restock and refund restock as an `InventoryMovement`; some products end at or below their reorder level (two had their restocks stopped by a supplier delay), a few were discontinued or launched during the year |
| Promotions | four past ones and one active now; 12 list-price changes with their `PriceChange` audit rows |
| Support messages | "Contact our dive staff" messages, older ones closed, recent ones new / in progress |

## How to run it

Inside Docker (repo root, Git Bash), with the compose database up (`docker compose up -d db`):

```bash
MSYS_NO_PATHCONV=1 docker compose run --rm --no-deps -v "$(pwd -W)/aria_project:/app" django \
    python manage.py seed_business --password <customer password> --staff-password <staff password>
```

Locally (from `aria_project/`):
`python manage.py seed_business --password <customer password> --staff-password <staff password>`.

| Option | Meaning |
|---|---|
| `--password` | password for every seeded **customer** (default `SAMPLE_ACCOUNT_PASSWORD`). Hashed once; never printed |
| `--staff-password` | **required**: password for every seeded staff and admin account. Must differ from `--password` and pass the password validators (8+ characters, not common, not all digits), so a leaked customer password never opens the back office. Never printed |
| `--scale 0.01` | a fraction of the scenario (1.0 = 60k customers / 120k orders). Products stay ~150 |
| `--seed 2026` | random seed: the same seed and `--now` give the same data. Without it a random seed is used and printed (`seed: N`), so usernames are not the same on every deployment; tests use 2026 |
| `--now 2026-12-06T15:00:00+00:00` | end of the 12-month window (default: now) |
| `--reset` | **empties every account, product, order, payment, refund and support message** first, then signs everyone out (clears sessions) and re-creates the `.env` default admin/staff logins (`create_default_accounts`). Always needs `--i-know-this-is-dev` (DEBUG is on in every development setup, so it is not a guard); prints the target database name and host first |
| `--verify-only` | only run the invariant checks (see below) |

Safety rails:

- It refuses to run on a database that already has orders or products unless `--reset --i-know-this-is-dev` is given
  (a fresh database after `first_run.sh` has the small `create_sample_data` catalogue, so use
  `--reset --i-know-this-is-dev` there).
- Reset, seeding and the checks run in one transaction (Postgres `TRUNCATE` is transactional): an
  error or a failed check anywhere leaves the database exactly as it was, old data included.
- In tests it refuses any `--scale` above 0.01.
- `--reset` also empties the analytics daily rollups, and every run ends by rebuilding them
  (`refresh_analytics_rollups --rebuild`) in the same transaction, so the analytics tabs never mix
  old and new data. **Rebuild the rollups after any reseed or database restore** done another way:
  `python manage.py refresh_analytics_rollups --rebuild`.

At the end it prints row counts, orders and refunds by status, and one username per role to sign
in with (customers use `--password`, staff and admins `--staff-password`).

## Invariant checks (`--verify-only`)

Every run ends with `verify` (also usable alone with `--verify-only`), which checks the whole
database with aggregate SQL and fails loudly (non-zero exit, the failing checks named) if any row
breaks a rule:

- Confirmed / shipped / delivered / refunded orders have a captured confirmed payment for the
  order total; failed and out-of-stock orders have none; at most one captured payment per order.
- Line totals, subtotals and totals add up, and shipping / tax / total equal `orders.pricing.quote()`.
- `Product.stock_quantity` equals the sum of its inventory movements, and the running balance
  never goes below zero; every paid order has matching SALE movements.
- Refunds only on shipped / delivered account orders inside the 30-day window; amount = item
  price + item tax share (never shipping); refunded tax never exceeds the order's item tax;
  `Payment.refunded_amount` equals the completed refunds; orders are `REFUNDED` exactly when every
  unit is refunded; damaged / not-as-described refunds are written off (no restock), others restock.
- The refund event trail matches each refund's status and version; duplicate flags point at a
  refund on the same order; no stored value looks like a card number.

## How the data is generated

`aria_project/core/seed/generate.py` simulates the year in time order and reuses the real rules
rather than re-deriving them: order prices from `orders.pricing.current_prices()` (list price at
the time + the promotion active then), totals from `quote()`, refund amounts from
`refunds.services._line_amounts()`, risk from `refunds.services.assess_risk()` and the return
window from `_days_since_delivery()`. Refunds are replayed against the database in time order so
the risk score sees only the customer's earlier refunds and duplicate flags. Rows are written with
`bulk_create` in batches.

Measured on the dev machine (Docker Desktop on Windows, `--scale 1`): about 2 min 10 s to seed
120,000 orders (~1M rows) plus about 8 s for the checks; 2 min 30 s wall clock including
container start-up. Target: under 10 minutes.
