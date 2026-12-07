"""Refund races with real threads, each on its own db connection (invariant 3)."""
import threading
import uuid

from django.db import connection
from django.test import TransactionTestCase

from accounts.models import ROLE_STAFF
from payments.gateway import FakeGateway
from products.models import InventoryMovement
from refunds import services
from refunds.models import DuplicateRefundFlag, Refund, RefundEvent
from refunds.services import DuplicateRefund, StaleRefund
from refunds.test_services import make_account, make_paid_order


class RaceTestBase(TransactionTestCase):
    def setUp(self):
        self.alice = make_account('alice')
        self.order = make_paid_order(self.alice)

    # runs each job in its own thread, released together by a barrier
    def race(self, *jobs):
        barrier = threading.Barrier(len(jobs))
        results = [None] * len(jobs)

        def worker(i, job):
            try:
                barrier.wait(timeout=10)
                results[i] = job()
            except BaseException as exc:
                results[i] = exc
            finally:
                connection.close()

        threads = [threading.Thread(target=worker, args=(i, job), daemon=True) for i, job in enumerate(jobs)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
            self.assertFalse(t.is_alive())
        return results

    def new_request(self, key=None):
        return services.request_refund(self.alice, self.order, [(self.order.fins_line.pk, 1)],
                                       'wrong_size', '', key or uuid.uuid4())


class RefundConcurrencyTests(RaceTestBase):
    def test_parallel_requests_with_different_keys_make_one_refund_and_one_flag(self):
        results = self.race(self.new_request, self.new_request)
        wins = [r for r in results if isinstance(r, Refund)]
        dups = [r for r in results if isinstance(r, DuplicateRefund)]
        self.assertEqual((len(wins), len(dups)), (1, 1), results)
        self.assertEqual(Refund.objects.count(), 1)
        flag = DuplicateRefundFlag.objects.get()
        self.assertEqual(flag.matched_refund_id, wins[0].pk)

    def test_parallel_requests_with_same_key_make_one_refund(self):
        key = uuid.uuid4()
        results = self.race(lambda: self.new_request(key), lambda: self.new_request(key))
        for r in results:
            self.assertIsInstance(r, Refund, results)
        self.assertEqual(results[0].pk, results[1].pk)
        self.assertEqual(sorted(r.was_created for r in results), [False, True])
        self.assertEqual(Refund.objects.count(), 1)
        self.assertFalse(DuplicateRefundFlag.objects.exists())

    def test_parallel_approvals_with_same_version_one_wins(self):
        refund = self.new_request()
        sam, kim = make_account('sam', ROLE_STAFF), make_account('kim', ROLE_STAFF)
        results = self.race(lambda: services.approve(refund, sam, 1),
                            lambda: services.approve(refund, kim, 1))
        wins = [r for r in results if isinstance(r, Refund)]
        stale = [r for r in results if isinstance(r, StaleRefund)]
        self.assertEqual((len(wins), len(stale)), (1, 1), results)
        refund.refresh_from_db()
        self.assertEqual((refund.status, refund.version), ('approved', 2))
        self.assertEqual(refund.decided_by_id, wins[0].decided_by_id)
        self.assertEqual(RefundEvent.objects.filter(refund=refund, action='approved').count(), 1)

    def test_parallel_completes_call_gateway_once(self):
        refund = self.new_request()
        sam = make_account('sam', ROLE_STAFF)
        refund = services.approve(refund, make_account('max', ROLE_STAFF), 1)  # a second person issues
        gw = FakeGateway()
        results = self.race(lambda: services.complete(refund, sam, gateway=gw),
                            lambda: services.complete(refund, sam, gateway=gw))
        for r in results:
            self.assertIsInstance(r, Refund, results)
        self.assertEqual([c for c in gw.calls if c[0] == 'refund'], [('refund', f'refund-{refund.idempotency_key}')])
        self.assertEqual(InventoryMovement.objects.filter(reason='REFUND').count(), 1)


class RefundStressTests(RaceTestBase):
    """Stress scale of the races above (Task 12 performance brief)."""

    def test_twenty_parallel_duplicate_requests_make_one_refund_and_one_flag(self):
        results = self.race(*[self.new_request for _ in range(20)])
        wins = [r for r in results if isinstance(r, Refund)]
        dups = [r for r in results if isinstance(r, DuplicateRefund)]
        self.assertEqual((len(wins), len(dups)), (1, 19), results)
        self.assertEqual(Refund.objects.count(), 1)
        # every refused attempt is recorded on one unreviewed flag (A-M8), not 19 rows
        flag = DuplicateRefundFlag.objects.get()
        self.assertEqual((flag.matched_refund_id, flag.attempt['repeats']), (wins[0].pk, 18))

    def test_ten_parallel_approvals_of_the_same_version_one_wins(self):
        refund = self.new_request()
        staff = [make_account(f'staff{i}', ROLE_STAFF) for i in range(10)]
        results = self.race(*[(lambda s=s: services.approve(refund, s, 1)) for s in staff])
        wins = [r for r in results if isinstance(r, Refund)]
        stale = [r for r in results if isinstance(r, StaleRefund)]
        self.assertEqual((len(wins), len(stale)), (1, 9), results)
        refund.refresh_from_db()
        self.assertEqual((refund.status, refund.version), ('approved', 2))
        self.assertEqual(RefundEvent.objects.filter(refund=refund, action='approved').count(), 1)
