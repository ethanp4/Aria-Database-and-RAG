"""A-I3: staff change a customer message's status (new / in progress / closed); who and when is kept."""
import uuid

from django.test import TestCase
from django.urls import reverse

from accounts.models import ROLE_ADMIN, ROLE_CUSTOMER, ROLE_STAFF, Account
from core.models import SupportMessage


def make_account(username, role):
    return Account.objects.create(username=username, password_hash='x', account_type=role)


def login(client, account):
    session = client.session
    session['account_id'] = account.account_id
    session.save()


class SupportStatusTests(TestCase):
    def setUp(self):
        self.staff = make_account('sam', ROLE_STAFF)
        self.message = SupportMessage.objects.create(name='Gina Guest', email='gina@example.com', subject='sizing',
                                                     body='Which fin size?', submission_key=uuid.uuid4())
        self.url = reverse('console:support_status', args=[self.message.pk])

    def test_staff_moves_a_message_through_its_statuses_and_who_when_is_recorded(self):
        login(self.client, self.staff)
        r = self.client.post(self.url, {'status': 'in_progress', 'return_status': 'new'})
        self.assertRedirects(r, reverse('console:support') + '?status=new')
        self.message.refresh_from_db()
        self.assertEqual(self.message.status, 'in_progress')
        self.assertEqual(self.message.status_changed_by, self.staff)
        self.assertIsNotNone(self.message.status_changed_at)

        admin = make_account('ada', ROLE_ADMIN)
        login(self.client, admin)
        self.client.post(self.url, {'status': 'closed'})
        self.message.refresh_from_db()
        self.assertEqual((self.message.status, self.message.status_changed_by), ('closed', admin))
        r = self.client.get(reverse('console:support'), {'status': 'closed'})
        self.assertContains(r, 'Closed by ada')
        self.assertContains(r, 'Reopen')

    def test_list_offers_the_status_buttons(self):
        login(self.client, self.staff)
        r = self.client.get(reverse('console:support'))
        self.assertContains(r, self.url)
        self.assertContains(r, 'Mark in progress')
        self.assertContains(r, 'Close')

    def test_invalid_status_is_rejected_and_nothing_changes(self):
        login(self.client, self.staff)
        r = self.client.post(self.url, {'status': 'deleted'})
        self.assertEqual(r.status_code, 400)
        self.message.refresh_from_db()
        self.assertEqual(self.message.status, 'new')
        self.assertIsNone(self.message.status_changed_by)

    def test_unknown_return_status_falls_back_to_the_default_list(self):
        login(self.client, self.staff)
        r = self.client.post(self.url, {'status': 'closed', 'return_status': 'https://evil.example'})
        self.assertRedirects(r, reverse('console:support') + '?status=new')

    def test_same_status_is_a_no_op(self):
        login(self.client, self.staff)
        self.client.post(self.url, {'status': 'new'})
        self.message.refresh_from_db()
        self.assertIsNone(self.message.status_changed_at)

    def test_guards(self):
        self.assertEqual(self.client.post(self.url, {'status': 'closed'}).status_code, 302)  # login
        login(self.client, make_account('cora', ROLE_CUSTOMER))
        self.assertEqual(self.client.post(self.url, {'status': 'closed'}).status_code, 403)
        login(self.client, self.staff)
        self.assertEqual(self.client.get(self.url).status_code, 405)
        missing = reverse('console:support_status', args=[999999])
        self.assertEqual(self.client.post(missing, {'status': 'closed'}).status_code, 404)
        self.message.refresh_from_db()
        self.assertEqual(self.message.status, 'new')


class MobileMenuCurrentTests(TestCase):
    """C-M12: the console mobile menu marks the active item with aria-current, like the tabs."""

    def mobile_menu(self, url):
        html = self.client.get(url).content.decode()
        start = html.index('id="console-mobile-menu"')
        return html[start:html.index('</nav>', start)]

    def test_active_item_is_marked_for_each_section(self):
        login(self.client, make_account('ada', ROLE_ADMIN))
        pages = {'console:home': 'Home', 'orders:staff_list': 'Orders', 'products:staff_list': 'Products',
                 'refunds:staff_queue': 'Refunds', 'analytics:dashboard': 'Analytics',
                 'console:support': 'Customer messages'}
        for name, label in pages.items():
            with self.subTest(page=name):
                menu = self.mobile_menu(reverse(name))
                self.assertEqual(menu.count('aria-current="page"'), 1)
                self.assertRegex(menu, rf'aria-current="page">{label}</a>')

    def test_staff_workload_item_is_marked(self):
        login(self.client, make_account('sam', ROLE_STAFF))
        menu = self.mobile_menu(reverse('analytics:workload'))
        self.assertRegex(menu, r'aria-current="page">Workload</a>')
