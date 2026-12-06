-- Aria Phase 4: deployment check query.
-- Returns the row count of every warehouse table, one total and one known record.
-- Run it after the first load and save the output as the baseline; after the restore
-- drill, the output must match the baseline exactly.
--
--   psql "$DATABASE_URL_UNPOOLED" -X -f check_query.sql

SELECT 1 AS sort, 'row count' AS check_type, 'dw.dim_date' AS item, count(*)::text AS value FROM dw.dim_date
UNION ALL SELECT 2, 'row count', 'dw.dim_category', count(*)::text FROM dw.dim_category
UNION ALL SELECT 3, 'row count', 'dw.dim_product', count(*)::text FROM dw.dim_product
UNION ALL SELECT 4, 'row count', 'dw.dim_customer', count(*)::text FROM dw.dim_customer
UNION ALL SELECT 5, 'row count', 'dw.dim_carrier', count(*)::text FROM dw.dim_carrier
UNION ALL SELECT 6, 'row count', 'dw.fact_order_line', count(*)::text FROM dw.fact_order_line
UNION ALL SELECT 7, 'row count', 'dw.fact_refund', count(*)::text FROM dw.fact_refund
UNION ALL
-- total: gross sales over the whole warehouse
SELECT 8, 'total', 'sum(fact_order_line.line_revenue)', sum(line_revenue)::text FROM dw.fact_order_line
UNION ALL
-- known record: the regulator line of order 1, joined to its dimensions
SELECT 9, 'known record', 'fact_order_line order_item_id = 2',
       concat_ws(' | ', d.full_date, p.sku, f.quantity, f.line_revenue, f.allocated_tax, ca.carrier_name, f.order_status)
FROM dw.fact_order_line f
JOIN dw.dim_date d USING (date_key)
JOIN dw.dim_product p USING (product_key)
JOIN dw.dim_carrier ca USING (carrier_key)
WHERE f.order_item_id = 2
ORDER BY sort;
