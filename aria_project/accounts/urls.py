from django.urls import path
from . import views

app_name = 'accounts'

urlpatterns = [
    path('login/', views.login_view, name='login'),
    path('register/', views.register_view, name='register'),
    # path('account/', views.account_view, name='account'),
    path('logout/', views.logout_view, name='logout'),
    path('update_profile/', views.update_profile, name='update_profile'),
    # email verification (accounts/verification.py): the emailed link and the profile's Resend
    path('verify-email/<str:token>/', views.verify_email, name='verify_email'),
    path('verify-email-resend/', views.resend_verification, name='resend_verification'),
    path('addresses/', views.address_list, name='address_list'),
    path('addresses/new/', views.address_create, name='address_create'),
    path('addresses/<int:address_id>/edit/', views.address_edit, name='address_edit'),
    path('addresses/<int:address_id>/delete/', views.address_delete, name='address_delete'),
]