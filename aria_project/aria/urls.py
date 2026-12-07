"""
URL configuration for aria project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.conf import settings
from django.contrib import admin
from django.urls import include, path

from core.ratelimit import limit_failed_logins

# the stock Django admin has its own login: limit its failures like the app's (scope 'login')
if not getattr(admin.site.login, 'aria_rate_limited', False):  # once, even if this module is reloaded
    admin.site.login = limit_failed_logins(admin.site.login)

urlpatterns = [
    path('', include('core.urls')),
    path('', include('accounts.urls')),
    path('', include('products.urls')),
    path('', include('cart.urls')),
    path('', include('orders.urls')),
    path('', include('refunds.urls')),
    path('', include('payments.urls')),
    path('', include('analytics.urls')),
    path('', include('chat.urls')),
    path('', include('console.urls')),
    path('api/chat/', include('chatbot.urls')),
    path('api/assistant/', include('assistant.urls')),
]

# off unless ARIA_ENABLE_DJANGO_ADMIN (dev only): one less login form exposed in production
if settings.ARIA_ENABLE_DJANGO_ADMIN:
    urlpatterns.append(path('admin/', admin.site.urls))
