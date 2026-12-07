"""Ask Aria shopping assistant endpoint (read-only; Figma page "AI Feature").

POST assistant:ask  JSON {message, product_id?, refine?} -> text/event-stream:
    facts {answer}                       always first: the deterministic answer (answers.compose)
    phrasing {text}                      refine requested, consent given, model output checked;
                                         shown only in the "In plain words" card: the headline and
                                         spoken line always stay the deterministic answer
    phrasing_unavailable {reason}        'unavailable' (model down), 'timeout' (no wording within
                                         ARIA_PHRASING_TIMEOUT), 'unchecked' (failed the facts check),
                                         'busy' (this session already has a wording call running),
                                         'paused' (today's site-wide model calls are used up) or
                                         'off' (ARIA_LLM_PROVIDER=off); paused/off never ask consent
    consent_required {provider}          refine requested without consent: nothing was sent
    done {}

Access (ruling R3): catalogue facts are public read-only (guests included), rate limited per
session and IP (core/ratelimit.py, scope 'assistant'); guests also have a daily cap per session
and IP (scope 'assistant_guest_daily', ARIA_ASSISTANT_GUEST_DAILY_LIMIT). At most one AI-wording
call per session (or per IP without a session) runs at a time; its lock is released by the
wording worker when the model call has ended (assistant/phrasing.py). Order status needs sign-in and shows only
the customer's own orders (chatbot/order_records.py). Nothing here writes (invariant 5): adding
to the cart is a separate, user-approved POST to the normal cart endpoint from the page.

Cost guardrail (chatbot/budget.py): each wording call takes one of the site's ARIA_LLM_DAILY_CALLS
for the UTC day. While no model is available (off or cap reached) answer['refine'] is False, so the
page offers no "Explain this answer with AI" button; a refine request that races the cap gets
phrasing_unavailable instead of a model call.
"""
import json
import logging

from django.conf import settings
from django.http import JsonResponse, StreamingHttpResponse
from django.views.decorators.http import require_POST

from accounts.models import ROLE_CUSTOMER
from accounts.permissions import current_account
from chatbot import budget, consent
from chatbot.providers import ProviderUnavailable
from chatbot.views import IDENTITY_HEADER, MAX_QUESTION_LENGTH, identity
from core.ratelimit import Lock, client_ip, hit as rate_limit_hit, ip_bucket
from products.models import Product

from . import phrasing
from .answers import compose

logger = logging.getLogger(__name__)

MSG_RATE_LIMITED = 'You have asked a lot of questions in a short time. Please wait a few minutes and try again.'
MSG_GUEST_DAILY_LIMIT = ("You have reached today's limit of questions for Ask Aria. Sign in to keep asking, "
                         "try again tomorrow, or contact our dive staff.")


def _sse(event, payload):
    return f'event: {event}\ndata: {json.dumps(payload)}\n\n'


def _phrasing_lock(request):
    session_key = getattr(request, 'session', None) and request.session.session_key
    who = f's:{session_key}' if session_key else f'ip:{ip_bucket(client_ip(request))}'
    # released by the wording worker when the model call ends (it may outlive the phrasing
    # timeout); the TTL, as long as a chatbot stream's, only frees the lock of a dead process
    ttl = max(settings.ARIA_CHAT_STREAM_LOCK_SECONDS, int(settings.ARIA_PHRASING_TIMEOUT) + 10)
    return Lock(f'assistant-phrasing:{who}', ttl)


def _stream(answer, question, refine, consented, lock, ai_mode='on'):
    wanted = refine and answer['refine']
    # no model today (off, or the daily cap is used up): no "Explain with AI" button on the page
    answer = {**answer, 'refine': answer['refine'] and ai_mode == 'on'}
    yield _sse('facts', {'answer': answer})
    if wanted:
        if ai_mode != 'on':
            yield _sse('phrasing_unavailable', {'reason': ai_mode})
        elif not consented:
            yield _sse('consent_required', {'provider': consent.provider_info()})
        elif not lock.acquire():
            yield _sse('phrasing_unavailable', {'reason': 'busy'})
        elif not budget.reserve():
            # the last call of the day went to another request since mode() was read
            lock.release()
            yield _sse('phrasing_unavailable', {'reason': 'paused'})
        else:
            try:
                # phrase() owns the lock from here and releases it when the model call ends
                worded = phrasing.phrase(answer, question, lock=lock)
            except phrasing.PhrasingTimeout as exc:
                logger.warning('assistant phrasing timed out: %s', exc)
                worded, reason = None, 'timeout'
            except ProviderUnavailable as exc:
                logger.warning('assistant phrasing failed: %s', exc)
                worded, reason = None, 'unavailable'
            except Exception as exc:
                logger.error('assistant phrasing failed unexpectedly: %s', type(exc).__name__)
                worded, reason = None, 'unavailable'
            else:
                reason = 'unchecked'
            if worded:
                yield _sse('phrasing', {'text': f"{worded['spoken']} {worded['explanation']}".strip()})
            else:
                yield _sse('phrasing_unavailable', {'reason': reason})
    yield _sse('done', {})


@require_POST
def ask_view(request):
    account = current_account(request)
    response = _ask(request, account)
    # who the session is signed in as now: the page warns when another tab changed it (task 13)
    response[IDENTITY_HEADER] = identity(account)
    return response


def _ask(request, account):
    if not rate_limit_hit(request, 'assistant'):
        return JsonResponse({'error': MSG_RATE_LIMITED}, status=429)
    if account is None and not rate_limit_hit(request, 'assistant_guest_daily'):
        return JsonResponse({'error': MSG_GUEST_DAILY_LIMIT}, status=429)
    try:
        payload = json.loads(request.body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)
    question = payload.get('message')
    if not isinstance(question, str) or not question.strip():
        return JsonResponse({'error': 'A question is required.'}, status=400)
    question = question.strip()
    if len(question) > MAX_QUESTION_LENGTH:
        return JsonResponse({'error': 'Your question is too long.'}, status=400)

    product = None
    product_id = payload.get('product_id')
    if isinstance(product_id, int) and not isinstance(product_id, bool) and product_id > 0:
        product = Product.objects.filter(pk=product_id, is_active=True).first()

    can_shop = account is None or account.account_type == ROLE_CUSTOMER
    answer = compose(question, account=account, product=product, can_shop=can_shop)
    response = StreamingHttpResponse(
        _stream(answer, question, payload.get('refine') is True, consent.has_consent(request),
                _phrasing_lock(request), budget.mode()),
        content_type='text/event-stream')
    response['Cache-Control'] = 'no-cache'
    response['X-Accel-Buffering'] = 'no'
    return response
