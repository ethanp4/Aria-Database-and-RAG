"""Consent before any text is sent to the chat model (Figma AI-09, 2104:36).

Ask Aria sends nothing to the language model until the visitor agrees, for this browser session
and this provider. Agreeing is remembered in the session; it can be withdrawn at any time
(POST chatbot:consent {"consent": false}). Both model callers check has_consent() server-side:
chatbot.views (policy answers) and assistant.views (wording of catalogue answers). Refusals and
the catalogue facts themselves never need the model, so they work without consent.

External providers (claude, azure) are named with the company that processes the text. The
local Ollama provider also asks (design parity), but is labelled as running on Aria's own
servers. Changing ARIA_LLM_PROVIDER invalidates earlier consent: it was given for another service.

Each POST writes the session, so the endpoint is rate limited per session and IP
(core/ratelimit.py scope 'chat_consent'; 429 {error}).
"""
import json

from django.conf import settings
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_POST

from core.ratelimit import hit as rate_limit_hit

SESSION_KEY = 'ai_consent'
MSG_RATE_LIMITED = 'Too many changes to this setting in a short time. Please wait a few minutes and try again.'

PROVIDERS = {
    'ollama': {
        'label': "Aria's own AI model (Ollama)",
        'external': False,
        'where': "It runs on Aria's servers, so nothing leaves Aria.",
    },
    # ARIA_LLM_PROVIDER=off: no model at all, so nothing to consent to (chatbot/budget.py)
    'off': {
        'label': 'No AI service',
        'external': False,
        'where': 'AI answers are switched off on this site, so nothing is sent to an AI service.',
    },
    'claude': {
        'label': "Anthropic's Claude API",
        'external': True,
        'where': "It is sent to Anthropic, an external AI service, only to word Aria's answer. "
                 "Anthropic's API data-retention terms apply.",
    },
    # {model} = ARIA_AZURE_OPENAI_MODEL. No retention period is stated: none is configured or
    # verified for this deployment (ruling R10), so the text points to Microsoft's terms only.
    'azure': {
        'label': 'Microsoft Azure OpenAI ({model})',
        'external': True,
        'where': "It is sent to Microsoft Azure OpenAI, an external AI service, only to word Aria's answer. "
                 "The data is processed by Microsoft; Microsoft's Azure OpenAI data terms apply.",
    },
}


def provider_info():
    name = settings.ARIA_LLM_PROVIDER
    info = PROVIDERS.get(name, {'label': f'the AI service "{name}"', 'external': True,
                                'where': 'It is sent to that service only to word the answer.'})
    if name == 'azure':
        info = {**info, 'label': info['label'].format(model=settings.ARIA_AZURE_OPENAI_MODEL)}
    return {'name': name, **info}


def has_consent(request):
    given = request.session.get(SESSION_KEY)
    return isinstance(given, dict) and given.get('provider') == settings.ARIA_LLM_PROVIDER


def give(request):
    request.session[SESSION_KEY] = {'provider': settings.ARIA_LLM_PROVIDER, 'at': timezone.now().isoformat()}


def withdraw(request):
    request.session.pop(SESSION_KEY, None)


@require_POST
def consent_view(request):
    """{"consent": true|false} -> {"consent": bool, "provider": {...}}. Guests may consent too."""
    if not rate_limit_hit(request, 'chat_consent'):
        return JsonResponse({'error': MSG_RATE_LIMITED}, status=429)
    try:
        payload = json.loads(request.body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = None
    if not isinstance(payload, dict) or not isinstance(payload.get('consent'), bool):
        return JsonResponse({'error': 'Send {"consent": true} or {"consent": false}.'}, status=400)
    if payload['consent']:
        give(request)
    else:
        withdraw(request)
    return JsonResponse({'consent': has_consent(request), 'provider': provider_info()})
