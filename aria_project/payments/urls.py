from django.urls import path

from . import views

app_name = 'payments'

urlpatterns = [
    # admin only
    path('staff/payments/follow-ups/', views.followups_view, name='followups'),
    path('staff/payments/<int:payment_id>/retry-void/', views.retry_void_view, name='retry_void'),
]
