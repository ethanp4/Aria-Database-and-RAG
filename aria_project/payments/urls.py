from django.urls import path

from . import views

app_name = 'payments'

urlpatterns = [
    # admin only
    path('staff/payments/follow-ups/', views.followups_view, name='followups'),
    path('staff/payments/<int:payment_id>/retry-void/', views.retry_void_view, name='retry_void'),
    path('staff/payments/<int:payment_id>/reconcile/', views.reconcile_void_view, name='reconcile_void'),
]
