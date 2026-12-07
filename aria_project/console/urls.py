from django.urls import path

from . import views

app_name = 'console'

urlpatterns = [
    path('console/', views.home_view, name='home'),
    path('console/messages/', views.support_list_view, name='support'),
    path('console/messages/<int:message_id>/status/', views.support_status_view, name='support_status'),
]
