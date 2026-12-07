"""Ask Aria page: the voice + text shopping assistant and the policy chatbot (Figma "AI Feature").

This view only renders the page. The browser (static/js/ask-aria.js) sends questions to:
- assistant:ask   catalogue facts for everyone (size, stock, price, compatibility), order status
                  for the signed-in customer's own orders; read-only, rate limited.
- chatbot:stream  policy answers for signed-in accounts; refuses without a source (invariant 6).
Nothing is sent to the chat model before consent (chatbot/consent.py). Adding to the cart is the
shopper's own approved POST to cart:add; Aria never changes orders, refunds or carts (invariant 5).

Entry points: landing "Find my fit" (?start=fit), product page "Ask Aria about fit"
(?product=<id> keeps that product as context), the floating Ask Aria button.
"""
from django.shortcuts import render
from django.views.decorators.http import require_GET

from chatbot import budget, consent
from accounts.permissions import current_account
from chatbot.views import MAX_QUESTION_LENGTH, identity
from products.models import Product

FIT_PROMPT = 'Which wetsuit fits '


@require_GET
def ask_view(request):
    product = None
    product_id = request.GET.get('product', '')
    if product_id.isascii() and product_id.isdigit():
        product = Product.objects.filter(pk=int(product_id), is_active=True).only('pk', 'name').first()
    if product is not None:
        prefill = 'Which size fits me? '
    elif request.GET.get('start') == 'fit':
        prefill = FIT_PROMPT
    else:
        prefill = ''
    return render(request, 'chat/ask.html', {
        'max_question_length': MAX_QUESTION_LENGTH,
        'context_product': product,
        'prefill': prefill,
        'ai_consent': consent.has_consent(request),
        'ai_provider': consent.provider_info(),
        # 'on' | 'off' | 'paused' (today's model calls used up): off/paused never ask for consent
        'ai_mode': budget.mode(),
        # the page compares this with X-Aria-Account on every answer (stale-tab check)
        'aria_identity': identity(current_account(request)),
    })
