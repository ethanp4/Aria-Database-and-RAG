from django.urls import path

from . import views

app_name = 'analytics'

urlpatterns = [
    path('analytics/', views.dashboard_view, name='dashboard'),
    path('analytics/sales/', views.sales_view, name='sales'),
    path('analytics/refunds/', views.refunds_view, name='refunds'),
    path('analytics/products/', views.products_view, name='products'),
    path('analytics/pricing/', views.pricing_view, name='pricing'),
    path('analytics/operations/', views.operations_view, name='operations'),
    path('analytics/data/', views.data_view, name='data'),
    path('analytics/export/<slug:tab>/', views.export_view, name='export'),
    path('analytics/pricing/sales/new/', views.sale_create_view, name='sale_create'),
    path('analytics/pricing/sales/<int:promotion_id>/end/', views.sale_end_view, name='sale_end'),
    path('analytics/pricing/products/<int:product_id>/price/', views.set_price_view, name='set_price'),
    path('workload/', views.workload_view, name='workload'),
    path('workload/team/', views.team_workload_view, name='team_workload'),
]
