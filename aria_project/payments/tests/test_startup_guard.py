"""FakeGateway startup guard (docs/follow-ups.md): a dedicated opt-in setting, never DEBUG."""
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from payments.gateway import FakeGateway, check_gateway_allowed

FAKE = 'payments.gateway.FakeGateway'


class FakeOnlyForTests(FakeGateway):
    pass


class StartupGuardTests(SimpleTestCase):
    @override_settings(ARIA_PAYMENT_GATEWAY=FAKE, ARIA_ALLOW_FAKE_GATEWAY=False)
    def test_fake_gateway_refused_without_the_opt_in(self):
        with self.assertRaisesMessage(ImproperlyConfigured, 'ARIA_ALLOW_FAKE_GATEWAY'):
            check_gateway_allowed()

    @override_settings(ARIA_PAYMENT_GATEWAY=f'{__name__}.FakeOnlyForTests', ARIA_ALLOW_FAKE_GATEWAY=False)
    def test_a_subclass_of_the_fake_is_refused_too(self):
        with self.assertRaises(ImproperlyConfigured):
            check_gateway_allowed()

    @override_settings(ARIA_PAYMENT_GATEWAY=FAKE, ARIA_ALLOW_FAKE_GATEWAY=False, DEBUG=True)
    def test_debug_does_not_unlock_the_fake(self):
        with self.assertRaises(ImproperlyConfigured):
            check_gateway_allowed()

    @override_settings(ARIA_PAYMENT_GATEWAY=FAKE, ARIA_ALLOW_FAKE_GATEWAY=True)
    def test_fake_gateway_allowed_with_the_opt_in(self):
        check_gateway_allowed()

    @override_settings(ARIA_PAYMENT_GATEWAY='payments.tests.test_gateway.NoSuchGateway', ARIA_ALLOW_FAKE_GATEWAY=False)
    def test_unimportable_gateway_fails_at_startup(self):
        with self.assertRaises(ImproperlyConfigured):
            check_gateway_allowed()

    def test_the_guard_runs_when_the_app_starts(self):
        config = apps.get_app_config('payments')
        with override_settings(ARIA_PAYMENT_GATEWAY=FAKE, ARIA_ALLOW_FAKE_GATEWAY=False), \
                self.assertRaises(ImproperlyConfigured):
            config.ready()
