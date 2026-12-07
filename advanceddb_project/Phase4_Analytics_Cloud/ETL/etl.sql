-- Aria Phase 4 ETL: src (Phase 2 OLTP tables) -> dw (warehouse).
-- Run after Warehouse_Schema/dw_schema.sql, with src loaded (load_source.sh).
--
-- Full reload in ONE transaction: the warehouse is emptied and rebuilt, so running it
-- twice gives the same rows and the same keys. If any check at the end fails, the whole
-- run rolls back and the previous load stays in place.
-- Each transformation is numbered (T1..T6) to match ETL/transformations.md.
--
-- Business dates use America/Toronto local time (T4).

\set ON_ERROR_STOP on

BEGIN;

INSERT INTO dw.etl_run DEFAULT VALUES;

TRUNCATE dw.fact_order_line, dw.fact_refund, dw.dim_product, dw.dim_category,
         dw.dim_customer, dw.dim_carrier, dw.dim_date
    RESTART IDENTITY;

-- ---------------------------------------------------------------------------
-- dim_date: every day of every month that has an order or refund event
-- ---------------------------------------------------------------------------
WITH event_days AS (
    SELECT (confirmed_at AT TIME ZONE 'America/Toronto')::date AS day FROM src.orders
    UNION ALL
    SELECT (requested_at AT TIME ZONE 'America/Toronto')::date FROM src.refunds
    UNION ALL
    SELECT (resolved_at AT TIME ZONE 'America/Toronto')::date FROM src.refunds
), calendar AS (
    SELECT generate_series(
               date_trunc('month', min(day)),
               date_trunc('month', max(day)) + interval '1 month - 1 day',
               interval '1 day')::date AS day
    FROM event_days
)
INSERT INTO dw.dim_date
SELECT to_char(day, 'YYYYMMDD')::int,
       day,
       extract(day FROM day),
       extract(isodow FROM day),
       to_char(day, 'FMDay'),
       extract(isodow FROM day) >= 6,
       extract(month FROM day),
       to_char(day, 'FMMonth'),
       to_char(day, 'YYYY-MM'),
       extract(quarter FROM day),
       extract(year FROM day)
FROM calendar
ORDER BY day;

-- ---------------------------------------------------------------------------
-- Product and category (snowflaked arm)
-- ---------------------------------------------------------------------------
INSERT INTO dw.dim_category (category_id, category_name)
SELECT category_id, name
FROM src.categories
ORDER BY category_id;

INSERT INTO dw.dim_product (product_id, sku, product_name, category_key, list_price, is_active)
SELECT p.product_id, p.sku, p.name, c.category_key, p.unit_price, p.is_active
FROM src.products p
JOIN dw.dim_category c ON c.category_id = p.category_id
ORDER BY p.product_id;

-- ---------------------------------------------------------------------------
-- T1: guests have no account. One "Guest" member (key 0) stands in for all of them.
-- Staff and admin accounts are not customers and are left out.
-- Location is the customer's default shipping address (every customer order in the
-- source ships to it, see transformations.md).
-- ---------------------------------------------------------------------------
INSERT INTO dw.dim_customer (customer_key, account_id, customer_type, city, region, country, signup_date)
VALUES (0, NULL, 'Guest', 'Unknown', 'Unknown', 'Unknown', NULL);

INSERT INTO dw.dim_customer (account_id, customer_type, city, region, country, signup_date)
SELECT a.account_id, 'Registered', ship.city, ship.region, ship.country,
       (a.created_at AT TIME ZONE 'America/Toronto')::date
FROM src.accounts a
JOIN src.addresses ship
  ON ship.account_id = a.account_id AND ship.address_type = 'SHIPPING' AND ship.is_default
WHERE a.account_type = 'user'
ORDER BY a.account_id;

-- carrier_key 0: paid orders that have not been handed to a carrier yet
INSERT INTO dw.dim_carrier (carrier_key, carrier_id, carrier_name)
VALUES (0, NULL, 'Not shipped');

INSERT INTO dw.dim_carrier (carrier_id, carrier_name)
SELECT carrier_id, name
FROM src.carriers
ORDER BY carrier_id;

-- ---------------------------------------------------------------------------
-- fact_order_line
-- T2: only paid orders are sales. PAYMENT_FAILED, CANCELLED and OUT_OF_STOCK are left out.
--     REFUNDED orders stay in: their refunds are in fact_refund, so net revenue = sales - refunds.
-- T3: shipping and tax are stored per order. They are split across the lines by each
--     line's share of the subtotal; the last line takes the rounding remainder so the
--     lines add back up to the order exactly.
-- T4: the date key is the Toronto local day the payment was confirmed.
-- T5: revenue uses the price snapshotted on the order line, not the current product price.
-- T6: delivery days are derived from the shipped and delivered timestamps.
-- ---------------------------------------------------------------------------
WITH paid_lines AS (
    SELECT i.order_item_id, i.order_id, i.product_id, i.quantity, i.unit_price, i.line_total,
           o.account_id, o.carrier_id, o.status, o.shipping_method, o.confirmed_at,
           o.shipped_at, o.delivered_at, o.shipping_cost, o.tax_amount,
           round(o.shipping_cost * i.line_total / o.subtotal, 2) AS shipping_share,
           round(o.tax_amount * i.line_total / o.subtotal, 2) AS tax_share,
           row_number() OVER (PARTITION BY i.order_id ORDER BY i.order_item_id DESC) AS position_from_last
    FROM src.order_items i
    JOIN src.orders o ON o.order_id = i.order_id
    WHERE o.status IN ('CONFIRMED', 'SHIPPED', 'DELIVERED', 'REFUNDED')
), allocated AS (
    SELECT paid_lines.*,
           CASE WHEN position_from_last = 1
                THEN shipping_cost - (sum(shipping_share) OVER (PARTITION BY order_id) - shipping_share)
                ELSE shipping_share END AS allocated_shipping,
           CASE WHEN position_from_last = 1
                THEN tax_amount - (sum(tax_share) OVER (PARTITION BY order_id) - tax_share)
                ELSE tax_share END AS allocated_tax
    FROM paid_lines
)
INSERT INTO dw.fact_order_line
SELECT l.order_item_id,
       l.order_id,
       to_char(l.confirmed_at AT TIME ZONE 'America/Toronto', 'YYYYMMDD')::int,
       p.product_key,
       c.customer_key,
       ca.carrier_key,
       l.status,
       l.shipping_method,
       l.quantity,
       l.unit_price,
       l.line_total,
       l.allocated_shipping,
       l.allocated_tax,
       (l.delivered_at AT TIME ZONE 'America/Toronto')::date
           - (l.shipped_at AT TIME ZONE 'America/Toronto')::date
FROM allocated l
JOIN dw.dim_product p ON p.product_id = l.product_id
JOIN dw.dim_customer c ON c.account_id IS NOT DISTINCT FROM l.account_id
JOIN dw.dim_carrier ca ON ca.carrier_id IS NOT DISTINCT FROM l.carrier_id
ORDER BY l.order_item_id;

-- ---------------------------------------------------------------------------
-- fact_refund: every refund request, including denied and still-open ones
-- (filter on refund_status in reports; COMPLETED is money actually returned)
-- ---------------------------------------------------------------------------
INSERT INTO dw.fact_refund
SELECT r.refund_id,
       r.order_id,
       to_char(r.requested_at AT TIME ZONE 'America/Toronto', 'YYYYMMDD')::int,
       to_char(r.resolved_at AT TIME ZONE 'America/Toronto', 'YYYYMMDD')::int,
       c.customer_key,
       r.status,
       r.amount,
       (r.resolved_at AT TIME ZONE 'America/Toronto')::date
           - (r.requested_at AT TIME ZONE 'America/Toronto')::date
FROM src.refunds r
JOIN src.orders o ON o.order_id = r.order_id
JOIN dw.dim_customer c ON c.account_id IS NOT DISTINCT FROM o.account_id
ORDER BY r.refund_id;

-- ---------------------------------------------------------------------------
-- Row counts, source -> target. The CHECK on etl_row_count fails the run if
-- loaded <> source - filtered + added.
-- ---------------------------------------------------------------------------
INSERT INTO dw.etl_row_count (run_id, target_table, source_rows, filtered_rows, added_rows, loaded_rows)
SELECT (SELECT max(run_id) FROM dw.etl_run), counts.*
FROM (VALUES
    ('dim_date',
        (SELECT count(*) FROM dw.dim_date), 0, 0,
        (SELECT count(*) FROM dw.dim_date)),
    ('dim_category',
        (SELECT count(*) FROM src.categories), 0, 0,
        (SELECT count(*) FROM dw.dim_category)),
    ('dim_product',
        (SELECT count(*) FROM src.products), 0, 0,
        (SELECT count(*) FROM dw.dim_product)),
    ('dim_customer',
        (SELECT count(*) FROM src.accounts),
        (SELECT count(*) FROM src.accounts WHERE account_type <> 'user'), 1,
        (SELECT count(*) FROM dw.dim_customer)),
    ('dim_carrier',
        (SELECT count(*) FROM src.carriers), 0, 1,
        (SELECT count(*) FROM dw.dim_carrier)),
    ('fact_order_line',
        (SELECT count(*) FROM src.order_items),
        (SELECT count(*) FROM src.order_items i JOIN src.orders o USING (order_id)
         WHERE o.status IN ('PENDING_PAYMENT', 'PAYMENT_FAILED', 'OUT_OF_STOCK', 'CANCELLED')), 0,
        (SELECT count(*) FROM dw.fact_order_line)),
    ('fact_refund',
        (SELECT count(*) FROM src.refunds), 0, 0,
        (SELECT count(*) FROM dw.fact_refund))
) AS counts (target_table, source_rows, filtered_rows, added_rows, loaded_rows);

-- ---------------------------------------------------------------------------
-- Checks: any failure raises an error and rolls back the whole run
-- ---------------------------------------------------------------------------
DO $$
DECLARE
    bad_orders INTEGER;
BEGIN
    -- T3: allocated shipping and tax add back up to each order; line revenue adds up to the subtotal
    SELECT count(*) INTO bad_orders
    FROM (SELECT order_id, sum(line_revenue) AS revenue, sum(allocated_shipping) AS shipping,
                 sum(allocated_tax) AS tax
          FROM dw.fact_order_line GROUP BY order_id) f
    JOIN src.orders o USING (order_id)
    WHERE f.revenue <> o.subtotal OR f.shipping <> o.shipping_cost OR f.tax <> o.tax_amount;
    IF bad_orders > 0 THEN
        RAISE EXCEPTION 'T3 check failed: % orders do not add up', bad_orders;
    END IF;

    IF EXISTS (SELECT 1 FROM dw.fact_order_line WHERE allocated_shipping < 0 OR allocated_tax < 0) THEN
        RAISE EXCEPTION 'T3 check failed: negative allocation';
    END IF;

    -- T1: every guest line went to the Guest member, and no customer line did
    IF (SELECT count(*) FROM dw.fact_order_line WHERE customer_key = 0)
       <> (SELECT count(*) FROM src.order_items i JOIN src.orders o USING (order_id)
           WHERE o.account_id IS NULL AND o.status IN ('CONFIRMED', 'SHIPPED', 'DELIVERED', 'REFUNDED')) THEN
        RAISE EXCEPTION 'T1 check failed: guest line count does not match the source';
    END IF;

    -- T2: every paid order is in the fact, and no unpaid one
    IF (SELECT count(DISTINCT order_id) FROM dw.fact_order_line)
       <> (SELECT count(*) FROM src.orders WHERE status IN ('CONFIRMED', 'SHIPPED', 'DELIVERED', 'REFUNDED')) THEN
        RAISE EXCEPTION 'T2 check failed: paid order count does not match the source';
    END IF;

    -- T6: delivered lines have delivery days, others do not
    IF EXISTS (SELECT 1 FROM dw.fact_order_line
               WHERE (order_status = 'DELIVERED') <> (delivery_days IS NOT NULL)
                 AND order_status <> 'REFUNDED') THEN
        RAISE EXCEPTION 'T6 check failed: delivery days missing or unexpected';
    END IF;
END $$;

UPDATE dw.etl_run SET finished_at = clock_timestamp()
WHERE run_id = (SELECT max(run_id) FROM dw.etl_run);

COMMIT;

-- this run's counts
SELECT target_table, source_rows, filtered_rows, added_rows, loaded_rows
FROM dw.etl_row_count
WHERE run_id = (SELECT max(run_id) FROM dw.etl_run)
ORDER BY target_table;
