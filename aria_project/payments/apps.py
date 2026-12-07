from django.apps import AppConfig


class PaymentsConfig(AppConfig):
    name = 'payments'

    def ready(self):
        # refuse to start with the fake payment gateway unless explicitly allowed
        from .gateway import check_gateway_allowed
        check_gateway_allowed()
