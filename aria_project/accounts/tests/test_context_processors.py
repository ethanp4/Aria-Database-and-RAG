"""The profile context processor runs on every page: no query for a guest, one when signed in."""
from django.test import RequestFactory, TestCase

from accounts.context_preprocessors import current_profile
from accounts.models import Account, Profile


def request_with_session(session):
    request = RequestFactory().get('/')
    request.session = session
    return request


class CurrentProfileQueryCountTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.account = Account.objects.create(username='ctx_diver', password_hash='x')
        cls.profile = Profile.objects.create(account=cls.account, first_name='Avery')

    def test_guest_runs_no_query(self):
        with self.assertNumQueries(0):
            context = current_profile(request_with_session({}))
        self.assertIsNone(context['profile'])

    def test_signed_in_runs_one_query(self):
        with self.assertNumQueries(1):
            context = current_profile(request_with_session({'account_id': self.account.account_id}))
        self.assertEqual(context['profile'], self.profile)

    def test_signed_in_without_profile_runs_one_query(self):
        other = Account.objects.create(username='ctx_no_profile', password_hash='x')
        with self.assertNumQueries(1):
            context = current_profile(request_with_session({'account_id': other.account_id}))
        self.assertIsNone(context['profile'])
