"""Invariant checks for the business data (seed_business --verify-only, and after every seed).

Each check is one aggregate SQL query that counts violating rows; verify() returns
[(check name, violations)] for the checks that failed, so [] means all passed. Order totals are
re-quoted with orders.pricing.quote() (the rules live in Python), streamed in chunks.

The checks cover the whole database: they hold for data written by the services too.
"""
from decimal import Decimal

from django.db import connection

from orders.models import Order
from orders.pricing import UnsupportedTaxRegion, quote
from refunds.services import RETURN_WINDOW_DAYS, item_tax

CHECKS = {
    # invariant 1: Confirmed (and later) only with a captured payment for this order and amount
    'confirmed_orders_have_captured_payment': """
        SELECT count(*) FROM orders o LEFT JOIN payments p ON p.payment_id = o.confirmed_payment_id
        WHERE o.status IN ('CONFIRMED', 'SHIPPED', 'DELIVERED', 'REFUNDED')
          AND (p.payment_id IS NULL OR p.order_id <> o.order_id OR p.amount <> o.total_amount
               OR p.status NOT IN ('CAPTURED', 'REFUNDED') OR o.confirmed_at IS NULL)""",
    'failed_orders_have_no_captured_payment': """
        SELECT count(*) FROM orders o
        WHERE o.status IN ('PAYMENT_FAILED', 'OUT_OF_STOCK', 'PENDING_PAYMENT')
          AND (o.confirmed_payment_id IS NOT NULL OR o.confirmed_at IS NOT NULL OR EXISTS (
               SELECT 1 FROM payments p WHERE p.order_id = o.order_id
               AND p.status IN ('CAPTURED', 'REFUNDED', 'AUTHORIZED')))""",
    # invariant 4: one captured payment per order at most
    'one_captured_payment_per_order': """
        SELECT count(*) FROM (SELECT order_id FROM payments WHERE status IN ('CAPTURED', 'REFUNDED')
                              GROUP BY order_id HAVING count(*) > 1) d""",
    'line_totals_add_up': """
        SELECT count(*) FROM orders o
        LEFT JOIN (SELECT order_id, sum(line_total) s, bool_and(line_total = round(unit_price * quantity, 2)) ok,
                          count(*) n
                   FROM order_items GROUP BY order_id) i ON i.order_id = o.order_id
        WHERE i.n IS NULL OR NOT i.ok OR i.s <> o.subtotal
           OR o.total_amount <> o.subtotal + o.shipping_cost + o.tax_amount""",
    'shipping_state_consistent': """
        SELECT count(*) FROM orders o
        WHERE (o.status = 'CONFIRMED' AND (o.shipped_at IS NOT NULL OR o.delivered_at IS NOT NULL))
           OR (o.status IN ('SHIPPED', 'DELIVERED', 'REFUNDED')
               AND (o.shipped_at IS NULL OR o.carrier_id IS NULL OR o.tracking_number IS NULL
                    OR o.shipped_at < o.confirmed_at))
           OR (o.status = 'DELIVERED' AND (o.delivered_at IS NULL OR o.delivered_at < o.shipped_at))
           OR (o.status = 'SHIPPED' AND o.delivered_at IS NOT NULL)""",
    # invariant 2 / CLAUDE.md: every stock change has a movement; stock never negative
    'stock_equals_movements': """
        SELECT count(*) FROM products p
        LEFT JOIN (SELECT product_id, sum(change_qty) s FROM inventory_movements GROUP BY product_id) m
               ON m.product_id = p.product_id
        WHERE p.stock_quantity <> coalesce(m.s, 0)""",
    'stock_never_negative': """
        SELECT count(*) FROM (
            SELECT sum(change_qty) OVER (PARTITION BY product_id ORDER BY created_at, movement_id) running
            FROM inventory_movements) r
        WHERE r.running < 0""",
    'sales_match_paid_orders': """
        SELECT count(*) FROM (
            SELECT coalesce(i.order_id, m.order_id) order_id
            FROM (SELECT oi.order_id, oi.product_id, sum(oi.quantity) q FROM order_items oi
                  JOIN orders o ON o.order_id = oi.order_id
                  WHERE o.status IN ('CONFIRMED', 'SHIPPED', 'DELIVERED', 'REFUNDED')
                  GROUP BY oi.order_id, oi.product_id) i
            FULL JOIN (SELECT reference_order_id order_id, product_id, -sum(change_qty) q
                       FROM inventory_movements WHERE reason = 'SALE'
                       GROUP BY reference_order_id, product_id) m
              ON m.order_id = i.order_id AND m.product_id = i.product_id
            WHERE i.q IS DISTINCT FROM m.q) x""",
    # refunds: only on shipped/delivered paid orders, inside the return window
    'refunds_on_refundable_orders': """
        SELECT count(*) FROM refunds r JOIN orders o ON o.order_id = r.order_id
        WHERE o.status NOT IN ('SHIPPED', 'DELIVERED', 'REFUNDED') OR o.account_id IS NULL
           OR r.payment_id <> o.confirmed_payment_id OR r.account_id <> o.account_id
           OR (r.created_at AT TIME ZONE 'UTC')::date
              - (coalesce(o.delivered_at, o.shipped_at, o.confirmed_at, o.created_at) AT TIME ZONE 'UTC')::date
              > %(window)s
           OR r.created_at < coalesce(o.shipped_at, o.confirmed_at)""",
    # amounts: item price + item tax share; shipping never refunded
    'refund_amounts_are_items_plus_tax': """
        SELECT count(*) FROM refunds r
        LEFT JOIN (SELECT ri.refund_id, sum(ri.amount) s,
                          bool_and(ri.amount = oi.unit_price * ri.quantity + ri.tax_amount) ok
                   FROM refund_items ri JOIN order_items oi ON oi.order_item_id = ri.order_item_id
                   GROUP BY ri.refund_id) i ON i.refund_id = r.refund_id
        WHERE i.s IS NULL OR i.s <> r.amount OR NOT i.ok""",
    'refunded_units_within_ordered': """
        SELECT count(*) FROM (
            SELECT ri.order_item_id FROM refund_items ri JOIN refunds r ON r.refund_id = ri.refund_id
            JOIN order_items oi ON oi.order_item_id = ri.order_item_id
            WHERE r.status IN ('requested', 'approved', 'refunded')
            GROUP BY ri.order_item_id, oi.quantity HAVING sum(ri.quantity) > oi.quantity) x""",
    'payment_refunded_amount_matches': """
        SELECT count(*) FROM payments p
        LEFT JOIN (SELECT payment_id, sum(amount) s FROM refunds WHERE status = 'refunded'
                   GROUP BY payment_id) r ON r.payment_id = p.payment_id
        WHERE p.refunded_amount <> coalesce(r.s, 0)
           OR (p.status = 'REFUNDED') <> (p.refunded_amount = p.amount AND p.amount > 0)""",
    'refunded_orders_fully_refunded': """
        SELECT count(*) FROM orders o
        LEFT JOIN (SELECT oi.order_id, bool_and(coalesce(d.q, 0) >= oi.quantity) full_refund
                   FROM order_items oi
                   LEFT JOIN (SELECT ri.order_item_id, sum(ri.quantity) q FROM refund_items ri
                              JOIN refunds r ON r.refund_id = ri.refund_id AND r.status = 'refunded'
                              GROUP BY ri.order_item_id) d ON d.order_item_id = oi.order_item_id
                   GROUP BY oi.order_id) f ON f.order_id = o.order_id
        WHERE o.status IN ('SHIPPED', 'DELIVERED', 'REFUNDED')
          AND (o.status = 'REFUNDED') <> coalesce(f.full_refund, false)""",
    # damaged / not as described: written off, every other completed refund restocks its units
    'refund_restocks_match_reasons': """
        SELECT count(*) FROM (
            SELECT coalesce(e.order_id, m.order_id) order_id
            FROM (SELECT r.order_id, oi.product_id, sum(ri.quantity) q
                  FROM refunds r JOIN refund_items ri ON ri.refund_id = r.refund_id
                  JOIN order_items oi ON oi.order_item_id = ri.order_item_id
                  WHERE r.status = 'refunded' AND r.reason NOT IN ('damaged', 'not_as_described')
                  GROUP BY r.order_id, oi.product_id) e
            FULL JOIN (SELECT reference_order_id order_id, product_id, sum(change_qty) q
                       FROM inventory_movements WHERE reason = 'REFUND'
                       GROUP BY reference_order_id, product_id) m
              ON m.order_id = e.order_id AND m.product_id = e.product_id
            WHERE e.q IS DISTINCT FROM m.q) x""",
    # the audit trail: one event per transition, ending in the current status
    'refund_events_match_status': """
        SELECT count(*) FROM refunds r
        JOIN LATERAL (SELECT count(*) n, min(at) first_at, max(at) last_at,
                             (array_agg(to_status ORDER BY at DESC, event_id DESC))[1] last_status,
                             (array_agg(action ORDER BY at, event_id))[1] first_action,
                             count(*) FILTER (WHERE action = 'refunded') n_refunded
                      FROM refund_events e WHERE e.refund_id = r.refund_id) e ON true
        WHERE e.n <> r.version OR e.last_status <> r.status OR e.first_action <> 'requested'
           OR e.first_at < r.created_at
           OR (r.status = 'refunded') <> (e.n_refunded = 1)
           OR (r.status = 'refunded' AND (r.refunded_at IS NULL OR r.payout_attempted_at IS NULL
                                          OR r.gateway_ref IS NULL OR e.last_at < r.refunded_at))
           OR (r.status <> 'refunded' AND r.refunded_at IS NOT NULL)
           -- approved may carry a payout marker (a payout in flight); nothing earlier can
           OR (r.status NOT IN ('approved', 'refunded') AND r.payout_attempted_at IS NOT NULL)
           OR (r.status IN ('requested', 'cancelled') AND r.decided_by_id IS NOT NULL)""",
    'duplicate_flags_match_a_refund': """
        SELECT count(*) FROM duplicate_refund_flags f
        LEFT JOIN refunds r ON r.refund_id = f.matched_refund_id
        WHERE r.refund_id IS NULL OR r.order_id <> f.order_id OR f.created_at < r.created_at""",
    # sensitive data: token + last 4 only, never something that looks like a card number
    'no_card_numbers_stored': """
        SELECT count(*) FROM payments
        WHERE regexp_replace(token, '[ -]', '', 'g') ~ '^[0-9]{12,19}$'
           OR (last4 IS NOT NULL AND last4 !~ '^[0-9]{4}$')""",
}


def _count(cursor, sql):
    cursor.execute(sql, {'window': RETURN_WINDOW_DAYS})
    return cursor.fetchone()[0]


def _bad_quotes():
    """Orders whose shipping/tax/total differ from orders.pricing.quote() today, plus refunded
    item tax above the order's item tax (refunds/services.item_tax)."""
    bad = 0
    fields = ('order_id', 'subtotal', 'shipping_method', 'ship_country', 'ship_region', 'shipping_cost',
              'tax_amount', 'total_amount')
    for row in Order.objects.values_list(*fields).iterator(chunk_size=5000):
        _, subtotal, method, country, region, shipping, tax, total = row
        try:
            q = quote(subtotal, method, country, region)
        except (UnsupportedTaxRegion, ValueError):
            bad += 1
            continue
        if (q.shipping_cost, q.tax_amount, q.total) != (shipping, tax, total):
            bad += 1
    return bad


def _refund_tax_over_item_tax(cursor):
    cursor.execute("""
        SELECT r.order_id, sum(ri.tax_amount) FROM refunds r JOIN refund_items ri ON ri.refund_id = r.refund_id
        WHERE r.status IN ('requested', 'approved', 'refunded') GROUP BY r.order_id""")
    taxed = dict(cursor.fetchall())
    bad = 0
    ids = list(taxed)
    for start in range(0, len(ids), 5000):
        for order in Order.objects.filter(pk__in=ids[start:start + 5000]).only(
                'subtotal', 'shipping_cost', 'tax_amount', 'ship_country', 'ship_region'):
            if taxed[order.pk] > item_tax(order) or taxed[order.pk] < Decimal('0'):
                bad += 1
    return bad


def verify():
    failures = []
    with connection.cursor() as cursor:
        for name, sql in CHECKS.items():
            n = _count(cursor, sql)
            if n:
                failures.append((name, n))
        n = _refund_tax_over_item_tax(cursor)
        if n:
            failures.append(('refund_tax_within_item_tax', n))
    n = _bad_quotes()
    if n:
        failures.append(('order_totals_match_quote', n))
    return failures
