from django.urls import path

from . import views

app_name = 'refunds'

urlpatterns = [
    # customer refund request: ?step=reason|items|confirm (POST-redirect-GET between steps)
    path('orders/<int:order_id>/refund/', views.request_view, name='request'),
    path('refunds/<int:refund_id>/', views.detail_view, name='detail'),
    path('refunds/<int:refund_id>/cancel/', views.cancel_view, name='cancel'),
    # staff UI stubs (GET only, sample data) until the console is built
    path('staff/refunds/', views.staff_queue_view, name='staff_queue'),
    path('staff/refunds/review/', views.staff_review_view, name='staff_review'),
]
