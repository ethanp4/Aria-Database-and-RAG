from django.urls import path
from . import csp_report, health, views

app_name = 'core'

urlpatterns = [
    path('', views.home_view, name='home'),
    path('contact/', views.contact_view, name='contact'),
    path('contact/sent/', views.contact_sent_view, name='contact_sent'),
    path('help/', views.help_view, name='help'),
    # platform health probe (answered by core.health.HealthCheckMiddleware before host checks)
    path('healthz', health.healthz_view, name='healthz'),
    # CSP violation reports (settings.ARIA_CSP_REPORT_PATH; core/csp_report.py)
    path('csp-report/', csp_report.csp_report_view, name='csp_report'),
]
