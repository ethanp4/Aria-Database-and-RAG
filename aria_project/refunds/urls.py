from django.urls import path

from . import staff_views, views

app_name = 'refunds'

urlpatterns = [
    # customer refund request: ?step=reason|items|confirm (POST-redirect-GET between steps)
    path('orders/<int:order_id>/refund/', views.request_view, name='request'),
    path('refunds/<int:refund_id>/', views.detail_view, name='detail'),
    path('refunds/<int:refund_id>/cancel/', views.cancel_view, name='cancel'),
    # staff/admin console (refunds/staff_views.py); every decision needs confirm=1
    path('staff/refunds/', staff_views.queue_view, name='staff_queue'),
    path('staff/refunds/<int:refund_id>/', staff_views.detail_view, name='staff_detail'),
    path('staff/refunds/<int:refund_id>/approve/', staff_views.approve_view, name='staff_approve'),
    path('staff/refunds/<int:refund_id>/undo/', staff_views.undo_view, name='staff_undo'),
    path('staff/refunds/<int:refund_id>/decline/', staff_views.decline_view, name='staff_decline'),
    path('staff/refunds/<int:refund_id>/issue/', staff_views.complete_view, name='staff_complete'),
    path('staff/refunds/bulk/', staff_views.bulk_view, name='staff_bulk'),
    path('staff/refunds/bulk/undo/', staff_views.bulk_undo_view, name='staff_bulk_undo'),
    path('staff/refunds/assist/', staff_views.assist_toggle_view, name='staff_assist'),
    # admin only
    path('staff/refunds/<int:refund_id>/retry-payout/', staff_views.retry_payout_view,
         name='staff_retry_payout'),
    path('staff/refunds/<int:refund_id>/refunded-outside/', staff_views.refunded_outside_view,
         name='staff_refunded_outside'),
    path('staff/refunds/duplicate-flags/', staff_views.flags_view, name='flags'),
    path('staff/refunds/duplicate-flags/<int:flag_id>/review/', staff_views.flag_review_view,
         name='flag_review'),
]
