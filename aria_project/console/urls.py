from django.urls import path

from . import views

app_name = 'console'

urlpatterns = [
    path('console/', views.home_view, name='home'),
    path('console/messages/', views.support_list_view, name='support'),
]
