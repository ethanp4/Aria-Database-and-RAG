from django.urls import path

from .consent import consent_view
from .views import stream_chat

app_name = 'chatbot'

urlpatterns = [
    path('stream/', stream_chat, name='stream'),
    path('consent/', consent_view, name='consent'),
]
