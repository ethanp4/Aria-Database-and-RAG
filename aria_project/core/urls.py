from django.urls import path
from . import health, views

app_name = 'core'

urlpatterns = [
    path('', views.home_view, name='home'),
    path('contact/', views.contact_view, name='contact'),
    path('contact/sent/', views.contact_sent_view, name='contact_sent'),
    # platform health probe (answered by core.health.HealthCheckMiddleware before host checks)
    path('healthz', health.healthz_view, name='healthz'),
]
