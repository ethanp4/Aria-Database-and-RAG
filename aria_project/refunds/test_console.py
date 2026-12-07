"""Back-office refund console (Task 4): role gates, the confirmation step the server requires
for approve / undo approval / decline / issue refund / bulk actions, stale versions, bulk undo,
the rule-based assist panel and the duplicate-flag review."""
import time
import uuid
from datetime import timedelta
from unittest import mock

from django.contrib.auth.hashers import make_password
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.middleware import BACKOFFICE_ROLES, SEEN_KEY
from accounts.models import ROLE_ADMIN, ROLE_STAFF, Profile
from core.models import SupportMessage
from refunds import assist, services
from refunds.models import DuplicateRefundFlag, Refund, RefundEvent
from refunds.staff_views import BULK_UNDO_KEY
from refunds.test_services import make_account, make_paid_order, request


def login(client, account):
    session = client.session
    session['account_id'] = account.account_id
    session['username'] = account.username
    # as a real sign-in does (accounts/views.py): only a back-office session starts its idle clock
    # (accounts/middleware.py); a customer session carrying the stamp is treated as demoted
    if account.account_type in BACKOFFICE_ROLES:
        session[SEEN_KEY] = int(time.time())
    session.save()


class ConsoleTestBase(TestCase):
    def setUp(self):
        self.alice = make_account('alice')
        Profile.objects.create(account=self.alice, first_name='Alice', last_name='Diver',
                               email='alice@example.com')
        self.staff = make_account('sam', ROLE_STAFF)
        self.other_staff = make_account('maya', ROLE_STAFF)
        self.admin = make_account('ada', ROLE_ADMIN)
        self.order = make_paid_order(self.alice)
        login(self.client, self.staff)

    def new_refund(self, account=None, qty=1, reason='wrong_size'):
        account = account or self.alice
        order = self.order if account == self.alice else make_paid_order(account)
        return request(account, order, [(order.mask_line.pk, qty)], reason=reason)

    def approved(self, by=None):
        r = self.new_refund()
        return services.approve(r, by or self.staff, r.version)

    def url(self, name, refund):
        return reverse(f'refunds:{name}', args=[refund.pk])


class ConsoleRoleGateTests(ConsoleTestBase):
    def test_customer_gets_403_on_every_console_url(self):
        refund = self.new_refund()
        login(self.client, self.alice)
        gets = [reverse('console:home'), reverse('console:support'), reverse('products:staff_list'),
                reverse('refunds:staff_queue'), self.url('staff_detail', refund), reverse('refunds:flags'),
                reverse('orders:staff_list'), reverse('orders:staff_detail', args=[self.order.pk])]
        posts = [self.url(n, refund) for n in ('staff_approve', 'staff_undo', 'staff_decline', 'staff_complete')]
        posts += [reverse('refunds:staff_bulk'), reverse('refunds:staff_bulk_undo'),
                  reverse('refunds:staff_assist')]
        for url in gets:
            self.assertEqual(self.client.get(url).status_code, 403, url)
        for url in posts:
            r = self.client.post(url, {'confirm': '1', 'expected_version': refund.version,
                                       'action': 'approve', 'refund': f'{refund.pk}:{refund.version}'})
            self.assertEqual(r.status_code, 403, url)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.REQUESTED)

    def test_403_uses_the_no_permission_page(self):
        login(self.client, self.alice)
        r = self.client.get(reverse('console:home'))
        self.assertContains(r, "You don't have access to this page", status_code=403)

    def test_staff_cannot_reach_admin_only_flags(self):
        refund = self.new_refund()
        flag = DuplicateRefundFlag.objects.create(order=self.order, account=self.alice, matched_refund=refund,
                                                  reason='items_already_refunded', attempt={'items': [[1, 1]]})
        self.assertEqual(self.client.get(reverse('refunds:flags')).status_code, 403)
        self.assertEqual(self.client.post(reverse('refunds:flag_review', args=[flag.pk])).status_code, 403)
        flag.refresh_from_db()
        self.assertFalse(flag.reviewed)
        self.assertEqual(self.client.get(reverse('products:product_edit', args=[self.order.mask_line.product_id]))
                         .status_code, 403)

    def test_staff_and_admin_land_on_console_home_after_login(self):
        self.client.logout()
        for account in (self.staff, self.admin):
            account.password_hash = make_password('pw-123456')
            account.save()
            r = self.client.post(reverse('accounts:login'), {'username': account.username, 'password': 'pw-123456'})
            self.assertRedirects(r, reverse('console:home'))
            self.client.logout()

    def test_customer_login_still_goes_to_the_shop(self):
        self.client.logout()
        self.alice.password_hash = make_password('pw-123456')
        self.alice.save()
        r = self.client.post(reverse('accounts:login'), {'username': 'alice', 'password': 'pw-123456'})
        self.assertRedirects(r, reverse('products:browse'))


class ConfirmationRequiredTests(ConsoleTestBase):
    """User requirement: approve and undo approval each need their own confirmation step."""

    def test_approve_without_confirm_changes_nothing_and_shows_the_confirm_page(self):
        refund = self.new_refund()
        r = self.client.post(self.url('staff_approve', refund), {'expected_version': refund.version})
        self.assertEqual(r.status_code, 200)
        self.assertTemplateUsed(r, 'refunds/staff_confirm.html')
        self.assertContains(r, 'name="confirm" value="1"')
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.REQUESTED)
        self.assertFalse(RefundEvent.objects.filter(refund=refund, action='approved').exists())

    def test_approve_with_any_other_confirm_value_changes_nothing(self):
        refund = self.new_refund()
        for value in ('', '0', 'yes', 'true'):
            self.client.post(self.url('staff_approve', refund), {'expected_version': refund.version,
                                                                 'confirm': value})
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.REQUESTED)

    def test_approve_with_confirm_approves_and_shows_the_toast(self):
        refund = self.new_refund()
        r = self.client.post(self.url('staff_approve', refund), {'expected_version': refund.version, 'confirm': '1'})
        self.assertRedirects(r, self.url('staff_detail', refund) + '?done=approved')
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.APPROVED)
        self.assertEqual(refund.decided_by, self.staff)
        page = self.client.get(self.url('staff_detail', refund) + '?done=approved')
        self.assertContains(page, f'Approved {refund.reference}')
        # the toast's Undo opens the undo confirmation (it submits the undo form without confirm)
        self.assertContains(page, 'form="undo-form" class="btn btn-secondary">Undo</button>')
        self.assertContains(page, 'id="undo-dialog"')

    def test_undo_without_confirm_changes_nothing(self):
        refund = self.approved()
        r = self.client.post(self.url('staff_undo', refund), {'expected_version': refund.version})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Yes, undo approval')
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.APPROVED)

    def test_undo_with_confirm_returns_the_refund_to_requested(self):
        refund = self.approved()
        r = self.client.post(self.url('staff_undo', refund), {'expected_version': refund.version, 'confirm': '1'})
        self.assertRedirects(r, self.url('staff_detail', refund) + '?done=undone')
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.REQUESTED)

    def test_detail_page_has_separate_approve_and_undo_dialogs(self):
        refund = self.new_refund()
        page = self.client.get(self.url('staff_detail', refund))
        self.assertContains(page, 'data-confirm="approve-dialog"')
        self.assertContains(page, '<dialog id="approve-dialog"')
        self.assertNotContains(page, 'id="undo-dialog"')
        refund = services.approve(refund, self.staff, refund.version)
        page = self.client.get(self.url('staff_detail', refund))
        self.assertContains(page, 'data-confirm="undo-dialog"')
        self.assertContains(page, '<dialog id="undo-dialog"')
        self.assertNotContains(page, 'id="approve-dialog"')
        # only the dialog's confirm button carries confirm=1; the visible action buttons don't
        main = page.content.decode().split('<main', 1)[1]
        self.assertEqual(main.count('name="confirm" value="1"'), main.count('<dialog'))

    def test_dialogs_name_the_customer_and_amount(self):
        # C-I2: the dialog asks the same question as the no-JS confirm page
        from refunds.console import customer_name
        refund = self.new_refund()
        page = self.client.get(self.url('staff_detail', refund)).content.decode()
        dialog = page.split('<dialog id="approve-dialog"', 1)[1].split('</dialog>', 1)[0]
        self.assertIn(f'CAD {refund.amount:,.2f}', dialog)
        self.assertIn(customer_name(refund), dialog)
        self.assertIn(refund.get_reason_display(), dialog)
        self.assertIn('approve-dialog-summary', dialog)

    def test_decline_needs_confirm_and_a_reason(self):
        refund = self.new_refund()
        r = self.client.post(self.url('staff_decline', refund), {'expected_version': refund.version, 'reason': 'Used'})
        self.assertTemplateUsed(r, 'refunds/staff_confirm.html')
        r = self.client.post(self.url('staff_decline', refund),
                             {'expected_version': refund.version, 'reason': '  ', 'confirm': '1'})
        self.assertEqual(r.status_code, 400)
        self.assertContains(r, 'Please give a reason for declining.', status_code=400)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.REQUESTED)
        self.client.post(self.url('staff_decline', refund),
                         {'expected_version': refund.version, 'reason': 'Item was worn', 'confirm': '1'})
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.DECLINED)
        self.assertEqual(refund.decline_reason, 'Item was worn')

    def test_issue_refund_needs_confirm(self):
        refund = self.approved(by=self.other_staff)  # the approver can't issue (separation of duties)
        self.client.post(self.url('staff_complete', refund), {'expected_version': refund.version})
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.APPROVED)
        self.assertIsNone(refund.payout_attempted_at)
        r = self.client.post(self.url('staff_complete', refund), {'expected_version': refund.version, 'confirm': '1'})
        self.assertRedirects(r, self.url('staff_detail', refund) + '?done=refunded')
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.REFUNDED)

    def test_issue_refund_from_an_out_of_date_page_changes_nothing(self):
        refund = self.approved()
        seen = refund.version
        services.undo_approval(refund, self.other_staff, seen)
        refund = services.approve(Refund.objects.get(pk=refund.pk), self.other_staff, seen + 1)
        r = self.client.post(self.url('staff_complete', refund), {'expected_version': seen, 'confirm': '1'})
        self.assertRedirects(r, self.url('staff_detail', refund) + '?changed=1')
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.APPROVED)
        self.assertIsNone(refund.payout_attempted_at)

    def test_actions_are_post_only(self):
        refund = self.new_refund()
        for name in ('staff_approve', 'staff_undo', 'staff_decline', 'staff_complete'):
            self.assertEqual(self.client.get(self.url(name, refund)).status_code, 405)


class StaleAndPayoutTests(ConsoleTestBase):
    def test_stale_version_changes_nothing_and_shows_someone_else_changed_it(self):
        refund = self.new_refund()
        seen = refund.version
        services.approve(refund, self.other_staff, seen)  # maya got there first
        r = self.client.post(self.url('staff_decline', refund),
                             {'expected_version': seen, 'reason': 'Worn', 'confirm': '1'})
        self.assertRedirects(r, self.url('staff_detail', refund) + '?changed=1')
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.APPROVED)
        self.assertEqual(refund.decided_by, self.other_staff)
        page = self.client.get(self.url('staff_detail', refund) + '?changed=1')
        self.assertContains(page, 'Someone else changed it')
        self.assertContains(page, 'maya approved this refund')

    def test_tampered_version_is_rejected_safely(self):
        refund = self.new_refund()
        self.client.post(self.url('staff_approve', refund), {'expected_version': 'abc', 'confirm': '1'})
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.REQUESTED)

    def test_undo_after_a_payout_attempt_says_it_may_have_been_sent(self):
        refund = self.approved(by=self.other_staff)
        Refund.objects.filter(pk=refund.pk).update(payout_attempted_at=timezone.now())
        r = self.client.post(self.url('staff_undo', refund), {'expected_version': refund.version, 'confirm': '1'},
                             follow=True)
        self.assertContains(r, 'The refund may have been sent; retry to confirm.')
        self.assertContains(r, 'Retry issuing refund')
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.APPROVED)


class SeparationOfDutiesTests(ConsoleTestBase):
    """M4: the person who approved a refund cannot also issue it (admins excepted)."""

    def mine(self):
        r = self.new_refund()
        return services.approve(r, self.staff, r.version)

    def test_detail_and_queue_say_a_second_person_must_issue(self):
        refund = self.mine()
        page = self.client.get(self.url('staff_detail', refund))
        self.assertContains(page, 'Needs a second person to issue')
        self.assertNotContains(page, 'id="complete-form"')
        self.assertContains(page, 'id="undo-form"')  # the approver can still undo
        self.assertContains(self.client.get(reverse('refunds:staff_queue')), 'Needs a second person to issue')

    def test_posting_issue_anyway_is_refused(self):
        refund = self.mine()
        r = self.client.post(self.url('staff_complete', refund),
                             {'expected_version': refund.version, 'confirm': '1'}, follow=True)
        self.assertContains(r, 'a second person must issue it')
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.APPROVED)

    def test_another_staff_member_sees_and_uses_issue(self):
        refund = self.mine()
        login(self.client, self.other_staff)
        page = self.client.get(self.url('staff_detail', refund))
        self.assertContains(page, 'id="complete-form"')
        self.assertNotContains(page, 'Needs a second person to issue')
        self.client.post(self.url('staff_complete', refund), {'expected_version': refund.version, 'confirm': '1'})
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.REFUNDED)

    def test_bulk_approved_refunds_need_a_second_person_too(self):
        r1, r2 = self.new_refund(), self.new_refund(account=make_account('bob'))
        self.client.post(reverse('refunds:staff_bulk'), {
            'action': 'approve', 'refund': [f'{r.pk}:{r.version}' for r in (r1, r2)], 'confirm': '1'})
        for refund in (r1, r2):
            refund.refresh_from_db()
            self.assertEqual(refund.decided_by, self.staff)
            with self.assertRaises(services.InvalidTransition):
                services.complete(refund, self.staff)
            self.assertEqual(services.complete(refund, self.other_staff).status, Refund.Status.REFUNDED)


class BulkTests(ConsoleTestBase):
    def setUp(self):
        super().setUp()
        self.r1 = self.new_refund()
        self.r2 = self.new_refund(account=make_account('bob'))

    def picked(self, *refunds):
        return [f'{r.pk}:{r.version}' for r in refunds]

    def test_row_checkbox_has_a_44px_label_target(self):
        # 390 px check (E2E item 27): the 20 px box alone was the only tap target
        queue = self.client.get(reverse('refunds:staff_queue'))
        self.assertContains(queue, f'<label><input type="checkbox" name="refund" value="{self.r1.pk}:{self.r1.version}"')

    def test_bulk_approve_without_confirm_changes_nothing(self):
        r = self.client.post(reverse('refunds:staff_bulk'), {'action': 'approve', 'refund': self.picked(self.r1, self.r2)})
        self.assertTemplateUsed(r, 'refunds/staff_bulk_confirm.html')
        self.assertEqual(Refund.objects.filter(status='approved').count(), 0)

    def test_bulk_approve_then_undo_with_confirmations(self):
        self.client.post(reverse('refunds:staff_bulk'),
                         {'action': 'approve', 'refund': self.picked(self.r1, self.r2), 'confirm': '1'})
        self.assertEqual(Refund.objects.filter(status='approved').count(), 2)
        queue = self.client.get(reverse('refunds:staff_queue'))
        self.assertContains(queue, '2 refunds approved')
        self.assertContains(queue, 'id="bulk-undo-dialog"')

        # undo without confirm: confirm page, nothing undone
        r = self.client.post(reverse('refunds:staff_bulk_undo'))
        self.assertTemplateUsed(r, 'refunds/staff_bulk_confirm.html')
        self.assertEqual(Refund.objects.filter(status='approved').count(), 2)

        r = self.client.post(reverse('refunds:staff_bulk_undo'), {'confirm': '1'}, follow=True)
        self.assertEqual(Refund.objects.filter(status='requested').count(), 2)
        self.assertContains(r, 'Undid 2 approvals')
        self.assertNotIn(BULK_UNDO_KEY, self.client.session)

    def test_bulk_undo_skips_refunds_whose_payout_was_attempted_and_reports_them(self):
        self.client.post(reverse('refunds:staff_bulk'),
                         {'action': 'approve', 'refund': self.picked(self.r1, self.r2), 'confirm': '1'})
        Refund.objects.filter(pk=self.r2.pk).update(payout_attempted_at=timezone.now())
        r = self.client.post(reverse('refunds:staff_bulk_undo'), {'confirm': '1'}, follow=True)
        self.r1.refresh_from_db()
        self.r2.refresh_from_db()
        self.assertEqual(self.r1.status, Refund.Status.REQUESTED)
        self.assertEqual(self.r2.status, Refund.Status.APPROVED)
        self.assertContains(r, f'Not undone: {self.r2.reference} (the refund may have been sent)')

    def test_bulk_undo_skips_refunds_someone_else_changed(self):
        self.client.post(reverse('refunds:staff_bulk'),
                         {'action': 'approve', 'refund': self.picked(self.r1, self.r2), 'confirm': '1'})
        r2 = Refund.objects.get(pk=self.r2.pk)
        services.complete(r2, self.other_staff)
        r = self.client.post(reverse('refunds:staff_bulk_undo'), {'confirm': '1'}, follow=True)
        self.assertEqual(Refund.objects.get(pk=self.r2.pk).status, Refund.Status.REFUNDED)
        self.assertEqual(Refund.objects.get(pk=self.r1.pk).status, Refund.Status.REQUESTED)
        self.assertContains(r, self.r2.reference)

    def test_bulk_undo_only_within_the_window(self):
        self.client.post(reverse('refunds:staff_bulk'),
                         {'action': 'approve', 'refund': self.picked(self.r1), 'confirm': '1'})
        session = self.client.session
        state = session[BULK_UNDO_KEY]
        state['at'] = (timezone.now() - timedelta(minutes=11)).isoformat()
        session[BULK_UNDO_KEY] = state
        session.save()
        r = self.client.post(reverse('refunds:staff_bulk_undo'), {'confirm': '1'}, follow=True)
        self.assertContains(r, 'The undo window for that bulk approval has ended')
        self.assertEqual(Refund.objects.get(pk=self.r1.pk).status, Refund.Status.APPROVED)

    def test_bulk_undo_state_belongs_to_the_staff_member_who_approved(self):
        self.client.post(reverse('refunds:staff_bulk'),
                         {'action': 'approve', 'refund': self.picked(self.r1), 'confirm': '1'})
        session = self.client.session
        session['account_id'] = self.other_staff.pk
        session.save()
        self.client.post(reverse('refunds:staff_bulk_undo'), {'confirm': '1'})
        self.assertEqual(Refund.objects.get(pk=self.r1.pk).status, Refund.Status.APPROVED)

    def test_bulk_decline_needs_a_reason_and_stale_rows_are_skipped(self):
        stale = self.picked(self.r1, self.r2)
        services.approve(Refund.objects.get(pk=self.r2.pk), self.other_staff, self.r2.version)
        r = self.client.post(reverse('refunds:staff_bulk'), {'action': 'decline', 'refund': stale, 'confirm': '1'})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(Refund.objects.filter(status='declined').count(), 0)
        r = self.client.post(reverse('refunds:staff_bulk'),
                             {'action': 'decline', 'refund': stale, 'confirm': '1', 'reason': 'Outside policy'},
                             follow=True)
        self.assertEqual(Refund.objects.get(pk=self.r1.pk).status, Refund.Status.DECLINED)
        self.assertEqual(Refund.objects.get(pk=self.r2.pk).status, Refund.Status.APPROVED)
        self.assertContains(r, f'{self.r2.reference} (someone else changed it)')

    def test_bulk_rejects_garbage_and_too_many(self):
        self.client.post(reverse('refunds:staff_bulk'), {'action': 'approve', 'refund': ['x:y', '1'], 'confirm': '1'})
        self.client.post(reverse('refunds:staff_bulk'), {'action': 'delete', 'refund': self.picked(self.r1),
                                                         'confirm': '1'})
        many = [f'{i}:1' for i in range(1, 60)]
        self.client.post(reverse('refunds:staff_bulk'), {'action': 'approve', 'refund': many, 'confirm': '1'})
        self.assertEqual(Refund.objects.exclude(status='requested').count(), 0)


class QueueTests(ConsoleTestBase):
    def test_empty_and_filtered_to_nothing_states(self):
        r = self.client.get(reverse('refunds:staff_queue'))
        self.assertContains(r, 'No refund requests yet')
        self.new_refund()
        r = self.client.get(reverse('refunds:staff_queue'), {'status': 'declined'})
        self.assertContains(r, 'No refunds match these filters')

    def test_search_by_refund_ref_order_ref_name_and_email(self):
        mine = self.new_refund()
        other = self.new_refund(account=make_account('bob'))
        for q in (mine.reference, self.order.reference, 'Alice', 'alice@example', 'Alice Diver'):
            with self.subTest(q=q):
                rows = self.client.get(reverse('refunds:staff_queue'), {'q': q}).context['rows']
                self.assertEqual([r.pk for r in rows], [mine.pk])
        rows = self.client.get(reverse('refunds:staff_queue'), {'q': other.reference}).context['rows']
        self.assertEqual([r.pk for r in rows], [other.pk])

    def test_filters_and_sort(self):
        low = self.new_refund()
        high = self.new_refund(account=make_account('bob'), reason='damaged')
        Refund.objects.filter(pk=high.pk).update(risk_level='high', risk_score=80)
        rows = self.client.get(reverse('refunds:staff_queue'), {'risk': 'high'}).context['rows']
        self.assertEqual([r.pk for r in rows], [high.pk])
        rows = self.client.get(reverse('refunds:staff_queue'), {'reason': 'wrong_size'}).context['rows']
        self.assertEqual([r.pk for r in rows], [low.pk])
        rows = self.client.get(reverse('refunds:staff_queue'), {'sort': 'risk'}).context['rows']
        self.assertEqual(rows[0].pk, high.pk)
        r = self.client.get(reverse('refunds:staff_queue'), {'date_from': 'nope'})
        self.assertContains(r, 'Use a date like')

    def test_count_is_capped_and_pages_are_bounded(self):
        from refunds import console
        bob = make_account('bob')
        for _ in range(3):
            self.new_refund(account=bob)
        with mock.patch.object(console, 'COUNT_CAP', 2):
            r = self.client.get(reverse('refunds:staff_queue'))
        self.assertTrue(r.context['capped'])
        self.assertContains(r, 'of 2+ refunds')
        r = self.client.get(reverse('refunds:staff_queue'), {'page': '9999'})
        self.assertEqual(r.context['filters'].page, console.MAX_PAGES)

    def test_queue_query_count_does_not_grow_with_rows(self):
        bob = make_account('bob')
        self.new_refund(account=bob)

        def count():
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.client.get(reverse('refunds:staff_queue')).status_code, 200)
            return len(ctx)

        small = count()
        for i in range(5):
            self.new_refund(account=make_account(f'diver{i}'))
        self.assertEqual(count(), small)

    def test_out_of_date_rows_are_marked_after_check_for_updates(self):
        refund = self.new_refund()
        loaded = timezone.now()
        services.approve(refund, self.other_staff, refund.version)
        r = self.client.get(reverse('refunds:staff_queue'), {'since': loaded.isoformat()})
        self.assertEqual(r.context['changed_count'], 1)
        self.assertContains(r, 'Out of date')

    def test_only_requested_rows_are_selectable(self):
        requested = self.new_refund()
        approved = services.approve(self.new_refund(account=make_account('bob')), self.staff, 1)
        r = self.client.get(reverse('refunds:staff_queue'))
        self.assertContains(r, f'value="{requested.pk}:{requested.version}"')
        self.assertNotContains(r, f'value="{approved.pk}:{approved.version}"')

    def test_risk_details_are_on_staff_pages_only(self):
        refund = self.new_refund()
        Refund.objects.filter(pk=refund.pk).update(risk_factors=[{'code': 'x', 'label': 'Synthetic signal', 'points': 9}])
        self.assertContains(self.client.get(self.url('staff_detail', refund)), 'Synthetic signal')
        login(self.client, self.alice)
        self.assertNotContains(self.client.get(reverse('refunds:detail', args=[refund.pk])), 'Synthetic signal')


class AssistTests(ConsoleTestBase):
    def test_rules(self):
        refund = self.new_refund()
        refund.risk_level, refund.risk_factors = 'low', []
        self.assertEqual(assist.suggest(refund)['kind'], 'approve')
        refund.risk_level = 'high'
        refund.risk_factors = [{'code': 'prior_refunds', 'label': '3 earlier refund requests', 'points': 35}]
        self.assertEqual(assist.suggest(refund)['kind'], 'review')
        # high risk but the reason points at us: the signals conflict -> unsure, never a guess
        refund.reason = 'damaged'
        self.assertEqual(assist.suggest(refund)['kind'], 'unsure')
        refund.reason, refund.risk_level = 'wrong_size', 'low'
        refund.risk_factors = [{'code': 'duplicate_attempts', 'label': '1 duplicate', 'points': 25}]
        self.assertEqual(assist.suggest(refund)['kind'], 'unsure')
        self.assertEqual(assist.suggest(refund, declined_before=1)['kind'], 'unsure')
        refund.status = 'approved'
        self.assertIsNone(assist.suggest(refund))

    def test_turning_assist_off_is_kept_in_the_session_and_changes_no_refund(self):
        refund = self.new_refund()
        before = Refund.objects.values().get(pk=refund.pk)
        r = self.client.post(reverse('refunds:staff_assist'),
                             {'assist': 'off', 'next': self.url('staff_detail', refund)})
        self.assertRedirects(r, self.url('staff_detail', refund))
        self.assertTrue(self.client.session[assist.SESSION_KEY])
        page = self.client.get(self.url('staff_detail', refund))
        self.assertContains(page, 'Suggestions are off')
        self.assertIsNone(page.context['suggestion'])
        self.client.post(reverse('refunds:staff_assist'), {'assist': 'on'})
        self.assertFalse(self.client.session[assist.SESSION_KEY])
        self.assertEqual(Refund.objects.values().get(pk=refund.pk), before)

    def test_assist_toggle_never_redirects_off_site(self):
        for bad in ('//evil.example/', '/\\evil.example/', 'https://evil.example/'):
            r = self.client.post(reverse('refunds:staff_assist'), {'assist': 'off', 'next': bad})
            self.assertRedirects(r, reverse('refunds:staff_queue'))

    def test_queue_suggestion_only_selects_rows(self):
        a = self.new_refund()
        b = self.new_refund(account=make_account('bob'))
        Refund.objects.filter(pk__in=[a.pk, b.pk]).update(risk_factors=[], risk_level='low')
        r = self.client.get(reverse('refunds:staff_queue'))
        self.assertEqual(r.context['suggestion']['kind'], 'approve')
        r = self.client.get(reverse('refunds:staff_queue'), {'select': f'{a.pk},{b.pk}'})
        self.assertContains(r, f'value="{a.pk}:{a.version}" aria-label="Select {a.reference}" data-row-check checked')
        self.assertEqual(Refund.objects.filter(status='requested').count(), 2)


class FlagsAndHomeTests(ConsoleTestBase):
    def test_admin_reviews_a_duplicate_flag_once(self):
        refund = self.new_refund()
        flag = DuplicateRefundFlag.objects.create(order=self.order, account=self.alice, matched_refund=refund,
                                                  reason='items_already_refunded', attempt={'items': [[1, 2]], 'repeats': 3})
        login(self.client, self.admin)
        page = self.client.get(reverse('refunds:flags'))
        self.assertContains(page, self.order.reference)
        self.assertContains(page, '+3 repeats')
        self.client.post(reverse('refunds:flag_review', args=[flag.pk]))
        flag.refresh_from_db()
        self.assertTrue(flag.reviewed)
        self.assertEqual(flag.reviewed_by, self.admin)
        first = flag.reviewed_at
        self.client.post(reverse('refunds:flag_review', args=[flag.pk]))
        flag.refresh_from_db()
        self.assertEqual(flag.reviewed_at, first)

    def test_home_figures(self):
        old = self.new_refund()
        Refund.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(hours=30), risk_level='high')
        paid = services.approve(self.new_refund(account=make_account('bob'), reason='damaged'), self.other_staff, 1)
        services.complete(paid, self.staff)
        r = self.client.get(reverse('console:home'))
        self.assertEqual(r.context['awaiting'], 1)
        self.assertEqual(r.context['high_risk'], 1)
        self.assertEqual(r.context['decided_today'], 1)
        self.assertEqual(r.context['refunded_quarter'], paid.amount)
        self.assertEqual(r.context['oldest']['refund'].pk, old.pk)
        self.assertEqual([b['count'] for b in r.context['buckets']], [0, 0, 1, 0])
        self.assertContains(r, 'Review oldest')
        self.assertContains(r, 'Arrived damaged')  # reasons chart + its table

    def test_home_shows_flags_link_to_admin_only(self):
        self.assertNotContains(self.client.get(reverse('console:home')), reverse('refunds:flags'))
        login(self.client, self.admin)
        self.assertContains(self.client.get(reverse('console:home')), reverse('refunds:flags'))

    def test_support_messages_list(self):
        SupportMessage.objects.create(name='Gina Guest', email='gina@example.com', subject='sizing',
                                      body='Which fin size?', submission_key=uuid.uuid4())
        r = self.client.get(reverse('console:support'))
        self.assertContains(r, 'Which fin size?')
        self.assertContains(r, 'gina@example.com')
        r = self.client.get(reverse('console:support'), {'status': 'closed'})
        self.assertContains(r, 'No messages here')
