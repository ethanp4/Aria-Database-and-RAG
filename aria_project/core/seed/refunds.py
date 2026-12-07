"""Refund replay for seed_business (mixed into core.seed.generate.Seeder).

Refunds are replayed in time order against the database so the refunds/services.py helpers run
unchanged: _line_amounts() (item price + item tax share, never shipping), assess_risk() (sees
only the customer's earlier refunds and duplicate flags) and _days_since_delivery() (30-day
window). Each refund gets the RefundEvent trail of its status path; version = number of events.
"""
import heapq
import math
from collections import OrderedDict, defaultdict
from datetime import timedelta
from decimal import Decimal

from accounts.models import ROLE_CUSTOMER, Account
from orders.models import Order, OrderItem
from payments.models import Payment
from products.models import InventoryMovement
from refunds.models import DuplicateRefundFlag, Refund, RefundEvent, RefundItem
from refunds.services import (NO_RESTOCK_REASONS, RETURN_WINDOW_DAYS, _days_since_delivery,
                              _line_amounts, assess_risk)

from .common import BATCH, _next_id, _pick

DUPLICATE_RATE = 0.01
# sized items (wetsuits, fins, BCDs...) come back mostly for size; wrong_size needs a sized item
SIZED_REASONS = (('wrong_size', 55), ('changed_mind', 17), ('damaged', 9), ('not_as_described', 9),
                 ('late_delivery', 4), ('other', 6))
UNSIZED_REASONS = (('changed_mind', 36), ('damaged', 24), ('not_as_described', 20), ('late_delivery', 8),
                   ('other', 12))

REFUND_NOTES = {
    'wrong_size': ('Too tight across the chest.', 'Fits small, I need the next size up.',
                   'Too loose, water flushes through.', ''),
    'changed_mind': ('Found I already had one.', 'Decided to rent for this trip instead.', ''),
    'damaged': ('Strap was torn when it arrived.', 'Box was crushed and the lens is cracked.',
                'Zip is broken.', ''),
    'not_as_described': ('Colour is different from the photo.', 'Not the thickness listed.',
                         'Missing the pouch that the listing mentions.'),
    'late_delivery': ('Arrived after my trip.', 'Took far longer than the shipping estimate.', ''),
    'other': ('Ordered by mistake.', 'Gift that was not needed.', ''),
}
DECLINE_REASONS = (
    'The item shows signs of use, which our return policy does not cover.',
    'The return arrived without the original tags and packaging.',
    'Our records show this item was delivered in good condition; please contact us with photos.',
    'Custom-fitted items cannot be returned for a change of mind.',
)


class RefundsMixin:
    # --- refunds -------------------------------------------------------------------------

    def _staff(self, dept):
        ids = self.staff_by_dept.get(dept) or self.staff_by_dept.get('customer_service') or self.admin_ids
        return self.rng.choice(ids)

    def refunds(self):
        rng = self.rng
        events = []  # (time, seq, kind, payload)
        seq = 0
        for cand in self.refund_candidates:
            order = cand['order']
            created = order.delivered_at + timedelta(days=rng.triangular(0.3, RETURN_WINDOW_DAYS - 1, 3))
            if created > self.now - timedelta(minutes=10) or _days_since_delivery(order, created) > RETURN_WINDOW_DAYS:
                continue
            lines = cand['lines']
            if len(lines) == 1 or rng.random() < 0.7:
                chosen = [rng.choice(lines)]
            else:
                chosen = list(lines)
            wanted = OrderedDict()
            for item_id, _pid, qty, _price in chosen:
                wanted[item_id] = qty if qty == 1 or rng.random() < 0.7 else rng.randint(1, qty - 1)
            sized = any(self.defs[self.index_by_pk[pid]].size_chart for _, pid, _, _ in chosen)
            if cand['late'] and rng.random() < 0.5:
                reason = 'late_delivery'
            else:
                reason = _pick(rng, SIZED_REASONS if sized else UNSIZED_REASONS)
            cand.update(created=created, wanted=wanted, reason=reason)
            events.append((created, seq, 'refund', cand))
            seq += 1
            # a second refund later for the rest of a multi-line order (partial refunds add up)
            rest = [line for line in lines if line[0] not in wanted]
            if rest and rng.random() < 0.15:
                later = created + timedelta(days=rng.uniform(1, 6))
                if later < self.now - timedelta(minutes=10) and _days_since_delivery(order, later) <= RETURN_WINDOW_DAYS:
                    second = dict(cand, created=later, wanted=OrderedDict((i, q) for i, _, q, _ in rest),
                                  reason=_pick(rng, UNSIZED_REASONS), second=True)
                    events.append((later, seq, 'refund', second))
                    seq += 1
        events.sort(key=lambda e: (e[0], e[1]))
        self._open_floor(events)

        self.next_refund = _next_id(Refund)
        self.refund_events = []
        self.taken = defaultdict(lambda: defaultdict(int))     # order -> item -> qty (open or done)
        self.refunded_qty = defaultdict(lambda: defaultdict(int))  # order -> item -> qty (refunded)
        self.payment_refunded = defaultdict(lambda: Decimal('0.00'))
        self.order_refunded_at = {}
        self.refund_status = defaultdict(int)
        queue = list(events)
        heapq.heapify(queue)
        seq = 10 ** 9  # follow-ups sort after any event at the same instant
        while queue:
            t, s, kind, payload = heapq.heappop(queue)
            if kind == 'refund':
                follow_up = self._refund(payload)
                if follow_up:
                    seq += 1
                    heapq.heappush(queue, (follow_up['at'], seq, 'duplicate', follow_up))
            else:
                self._duplicate(payload)
        self._bulk(RefundEvent, self.refund_events, 'refund_events')
        self._settle_payments_and_orders()

    def _open_floor(self, events):
        """At small scales the natural flow can leave the staff queue empty; add a few recent
        requests on recently delivered orders so the queue screens have something to show."""
        floor = 3
        recent = [e for e in events if e[0] > self.now - timedelta(hours=36)]
        if len(recent) < floor:
            self._add_recent_requests(events, floor - len(recent))
        # the newest requests are still waiting for a decision (at full scale they would be anyway)
        for e in events[-floor:]:
            e[3]['keep_open'] = True

    def _add_recent_requests(self, events, n):
        used = {e[3]['order'].pk for e in events}
        latest = events[-1][0] if events else self.start
        pool = [c for c in self.refund_candidates if c['order'].pk not in used]
        pool += self._recent_delivered(used | {c['order'].pk for c in pool})
        pool.sort(key=lambda c: c['order'].delivered_at, reverse=True)
        seq = len(events)
        for cand in pool[:n]:
            order = cand['order']
            lo = max(latest, order.delivered_at + timedelta(hours=1), self.now - timedelta(hours=36))
            if lo >= self.now - timedelta(minutes=10):
                continue
            created = self._between(lo, self.now - timedelta(minutes=10))
            if _days_since_delivery(order, created) > RETURN_WINDOW_DAYS:
                continue
            item_id, pid, qty, _ = cand['lines'][0]
            reason = 'wrong_size' if self.defs[self.index_by_pk[pid]].size_chart else 'changed_mind'
            cand.update(created=created, wanted=OrderedDict([(item_id, qty)]), reason=reason, keep_open=True)
            events.append((created, seq, 'refund', cand))
            seq += 1

    def _recent_delivered(self, exclude):
        rows = (Order.objects.filter(status='DELIVERED', account__isnull=False,
                                     delivered_at__gte=self.now - timedelta(days=RETURN_WINDOW_DAYS - 2))
                .exclude(pk__in=exclude).order_by('-delivered_at')[:10])
        by_id = {c['id']: c for c in self.customers}
        out = []
        for o in rows:
            lines = [(oi.order_item_id, oi.product_id, oi.quantity, oi.unit_price) for oi in o.items.order_by('pk')]
            out.append({'order': o, 'customer': by_id[o.account_id], 'payment_id': o.confirmed_payment_id,
                        'payment_amount': o.total_amount, 'lines': lines, 'late': False})
        return out

    def _refund(self, cand):
        rng = self.rng
        order, customer, created = cand['order'], cand['customer'], cand['created']
        wanted = cand['wanted']
        lines = {item_id: OrderItem(order_item_id=item_id, product_id=pid, quantity=qty, unit_price=price)
                 for item_id, pid, qty, price in cand['lines']}
        taken = self.taken[order.pk]
        if any(q > lines[i].quantity - taken.get(i, 0) for i, q in wanted.items()):
            return None  # an earlier refund already covers these units
        account = Account(account_id=customer['id'], account_type=ROLE_CUSTOMER)

        # the service helpers, unchanged: amounts (item + item tax share) and the risk score
        values, taxes = _line_amounts(order, lines, wanted, dict(taken))
        amounts = OrderedDict((i, values[i] + taxes[i]) for i in wanted)
        total = sum(amounts.values(), Decimal('0.00'))
        score, level, factors = assess_risk(account, order, total, now=created)

        # what happened next, and when; anything after now has not happened yet
        # review takes ~16 h (median); high risk waits longer (often escalated to an admin)
        wait = timedelta(hours=max(0.35, rng.lognormvariate(math.log(16), 0.8)) * (2 if level == 'high' else 1))
        decided_at = created + wait
        decline_p = {'low': 0.06, 'med': 0.15, 'high': 0.35}[level]
        roll = rng.random()
        path = 'cancel' if roll < 0.04 else 'decline' if roll < 0.04 + decline_p else 'approve'
        undo = path == 'approve' and rng.random() < 0.01
        decider = (rng.choice(self.admin_ids) if level == 'high' and rng.random() < 0.5
                   else self._staff('customer_service'))
        payer = self._staff('finance') if rng.random() < 0.85 else rng.choice(self.admin_ids)
        if cand.get('keep_open'):
            decided_at = self.now + timedelta(hours=1)
            path = 'approve'

        refund_id = self.next_refund
        self.next_refund += 1
        r = Refund(refund_id=refund_id, order_id=order.pk, account_id=customer['id'], payment_id=cand['payment_id'],
                   amount=total, reason=cand['reason'], customer_note=rng.choice(REFUND_NOTES[cand['reason']]),
                   risk_score=score, risk_level=level, risk_factors=factors, idempotency_key=self._uuid(),
                   status='requested', version=1, created_at=created, updated_at=created)
        ev = [(created, customer['id'], 'requested', '', 'requested', '')]

        def step(at, actor, action, to_status, note=''):
            ev.append((at, actor, action, r.status, to_status, note))
            r.status, r.updated_at = to_status, at
            r.version += 1

        if path == 'cancel':
            at = created + wait * rng.uniform(0.2, 0.9)
            if at <= self.now:
                step(at, customer['id'], 'cancelled', 'cancelled')
        elif decided_at <= self.now:
            if path == 'decline':
                r.decline_reason = rng.choice(DECLINE_REASONS)
                r.decided_by_id, r.decided_at = decider, decided_at
                step(decided_at, decider, 'declined', 'declined', r.decline_reason)
            else:
                r.decided_by_id, r.decided_at = decider, decided_at
                step(decided_at, decider, 'approved', 'approved')
                if undo:
                    at = decided_at + timedelta(minutes=rng.uniform(2, 40))
                    redo = at + timedelta(hours=rng.uniform(1, 12))
                    if redo <= self.now:
                        step(at, decider, 'approval_undone', 'requested')
                        r.decided_at = redo
                        step(redo, decider, 'approved', 'approved')
                    else:
                        r.decided_by_id = r.decided_at = None
                        if at <= self.now:
                            step(at, decider, 'approval_undone', 'requested')
                        else:
                            r.decided_by_id, r.decided_at = decider, decided_at
                if r.status == 'approved':
                    paid = r.decided_at + timedelta(hours=min(rng.lognormvariate(math.log(20), 0.7), 96))
                    if paid <= self.now:
                        # the payout marker is committed just before the gateway call, never before approval
                        r.payout_attempted_at = max(r.decided_at, paid - timedelta(seconds=rng.randint(1, 5)))
                        r.refunded_at = paid
                        r.gateway_ref = f're_{self._hex(32)}'
                        note = ''
                        if r.reason in NO_RESTOCK_REASONS:
                            note = 'Written off, not restocked: ' + ', '.join(
                                f'{wanted[i]} x {self.products[self.index_by_pk[lines[i].product_id]].name}'
                                for i in wanted)
                        step(paid, payer, 'refunded', 'refunded', note)

        Refund.objects.bulk_create([r])
        RefundItem.objects.bulk_create([
            RefundItem(refund_id=refund_id, order_item_id=i, quantity=wanted[i], amount=amounts[i], tax_amount=taxes[i])
            for i in wanted
        ])
        self.counts['refunds'] += 1
        self.counts['refund_items'] += len(wanted)
        self.refund_status[r.status] += 1
        for at, actor, action, from_status, to_status, note in ev:
            self.refund_events.append(RefundEvent(refund_id=refund_id, actor_id=actor, action=action,
                                                  from_status=from_status, to_status=to_status, note=note, at=at))
        if r.status in Refund.OPEN_OR_DONE:
            for i, q in wanted.items():
                taken[i] += q
        if r.status == 'refunded':
            self.payment_refunded[cand['payment_id']] += total
            for i, q in wanted.items():
                self.refunded_qty[order.pk][i] += q
            self.order_refunded_at[order.pk] = (r.refunded_at, cand)
            if r.reason not in NO_RESTOCK_REASONS:
                by_product = defaultdict(int)
                for i, q in wanted.items():
                    by_product[lines[i].product_id] += q
                for pid, q in sorted(by_product.items()):
                    self.movements.append(InventoryMovement(product_id=pid, change_qty=q, reason='REFUND',
                                                            reference_order_id=order.pk, created_at=r.refunded_at))
                    self.stock[self.index_by_pk[pid]] += q

        # a resubmitted form for the same items: rejected and flagged (invariant 3)
        if r.status in ('requested', 'approved', 'refunded') and not cand.get('second'):
            p = 0.15 if customer['heavy'] else DUPLICATE_RATE
            # these statuses never leave requested/approved/refunded, so the matched refund still
            # covers the items when the resubmission arrives
            if rng.random() < p:
                at = created + timedelta(minutes=rng.uniform(1, 15))
                if at < self.now:
                    return {'at': at, 'refund': r, 'customer': customer, 'wanted': wanted}
        return None

    def _duplicate(self, d):
        rng = self.rng
        r = d['refund']
        reviewed = d['at'] < self.now - timedelta(days=3) and rng.random() < 0.85
        reviewed_at = d['at'] + timedelta(hours=rng.uniform(4, 60)) if reviewed else None
        flag = DuplicateRefundFlag(
            order_id=r.order_id, account_id=d['customer']['id'], matched_refund_id=r.refund_id,
            attempt={'idempotency_key': str(self._uuid()), 'items': [[i, q] for i, q in d['wanted'].items()],
                     'reason': r.reason},
            reason='items_already_refunded', reviewed=reviewed,
            reviewed_by_id=rng.choice(self.admin_ids) if reviewed else None,
            reviewed_at=min(reviewed_at, self.now) if reviewed else None, created_at=d['at'],
        )
        # saved now: assess_risk counts it for this customer's later requests
        DuplicateRefundFlag.objects.bulk_create([flag])
        self.counts['duplicate_refund_flags'] += 1

    def _settle_payments_and_orders(self):
        # Payment.refunded_amount = completed refunds; fully refunded orders -> REFUNDED
        payments = []
        for payment_id, refunded in self.payment_refunded.items():
            payments.append((payment_id, refunded))
        amounts = dict(Payment.objects.filter(pk__in=[p for p, _ in payments]).values_list('pk', 'amount'))
        rows = [Payment(payment_id=pid, refunded_amount=refunded,
                        status='REFUNDED' if refunded == amounts[pid] else 'CAPTURED')
                for pid, refunded in payments]
        Payment.objects.bulk_update(rows, ['refunded_amount', 'status'], batch_size=BATCH)
        full = []
        for order_id, (refunded_at, cand) in self.order_refunded_at.items():
            done = self.refunded_qty[order_id]
            if all(done.get(item_id, 0) >= qty for item_id, _pid, qty, _ in cand['lines']):
                full.append(Order(order_id=order_id, status='REFUNDED', updated_at=refunded_at))
        Order.objects.bulk_update(full, ['status', 'updated_at'], batch_size=BATCH)
        self.order_status['REFUNDED'] = len(full)
        self.order_status['DELIVERED'] = self.order_status.get('DELIVERED', 0) - len(full)
        self.counts['orders_fully_refunded'] = len(full)

