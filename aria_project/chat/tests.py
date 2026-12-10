from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from accounts.models import ROLE_ADMIN, ROLE_CUSTOMER, ROLE_STAFF, Account
from chatbot.views import MAX_QUESTION_LENGTH
from products.models import Product

ASK = reverse('chat:ask')
STREAM = reverse('chatbot:stream')


class AskAriaPageTests(TestCase):
    """The Ask Aria page renders the chat UI; questions go to chatbot:stream (invariants 5 and 6)."""

    def login_as(self, role):
        account = Account.objects.create(username=f'{role}-chat', password_hash='h', account_type=role)
        session = self.client.session
        session['account_id'] = account.account_id
        session['username'] = account.username
        session.save()

    def test_signed_in_roles_get_the_composer_wired_to_the_stream_endpoint(self):
        for role in (ROLE_CUSTOMER, ROLE_STAFF, ROLE_ADMIN):
            with self.subTest(role=role):
                self.client = Client()
                self.login_as(role)
                response = self.client.get(ASK)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, f'data-stream-url="{STREAM}"')
                self.assertContains(response, 'name="csrfmiddlewaretoken"')
                self.assertContains(response, f'maxlength="{MAX_QUESTION_LENGTH}"')
                self.assertContains(response, 'js/ask-aria.js')

    def test_guest_gets_the_shopping_assistant(self):
        # ruling R3: catalogue questions are public; policy answers still need sign-in
        response = self.client.get(ASK)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="ask-form"')
        self.assertContains(response, f'data-assist-url="{reverse("assistant:ask")}"')
        self.assertContains(response, 'data-signed-in="0"')
        self.assertContains(response, 'data-can-shop="1"')
        self.assertContains(response, 'js/ask-aria.js')
        self.assertContains(response, 'js/ask-aria-voice.js')
        self.assertNotContains(response, 'Where is my order?')

    def test_page_has_no_preview_sample_data(self):
        self.login_as(ROLE_CUSTOMER)
        response = self.client.get(ASK)
        for sample in ('Sample data', 'AR-20418', "isn't connected yet", '?state='):
            self.assertNotContains(response, sample)

    def test_page_offers_a_human_and_states_aria_cannot_act(self):
        self.login_as(ROLE_CUSTOMER)
        response = self.client.get(ASK)
        self.assertContains(response, 'Explains and informs only')
        self.assertContains(response, 'Nothing changes in your cart without your approval.')
        self.assertContains(response, 'data-help-label="Talk to Aria staff"')
        self.assertContains(response, f'data-help-url="{reverse("core:contact")}"')

    def test_staff_help_goes_to_the_staff_order_list(self):
        self.login_as(ROLE_STAFF)
        response = self.client.get(ASK)
        self.assertContains(response, f'data-help-url="{reverse("orders:staff_list")}"')

    def test_page_itself_is_get_only(self):
        self.assertEqual(self.client.post(ASK, {'message': 'Cancel my order'}).status_code, 405)
        self.login_as(ROLE_CUSTOMER)
        self.assertEqual(self.client.post(ASK, {'message': 'Refund me'}).status_code, 405)

    def test_stream_endpoint_enforces_csrf_for_the_page_script(self):
        # the page sends X-CSRFToken; a cross-site POST without it must be rejected
        client = Client(enforce_csrf_checks=True)
        account = Account.objects.create(username='csrf-chat', password_hash='h', account_type=ROLE_CUSTOMER)
        session = client.session
        session['account_id'] = account.account_id
        session.save()
        response = client.post(STREAM, data='{"message": "hi"}', content_type='application/json')
        self.assertEqual(response.status_code, 403)


class AskAriaShoppingPageTests(TestCase):
    """Task 8 entry points, consent state and the "can't check" list (Figma 2104:26)."""

    def test_page_script_keeps_the_facts_spoken_and_guards_undo(self):
        # no JS test runner here: pin the two review fixes in the script source
        source = (Path(settings.BASE_DIR) / 'static' / 'js' / 'ask-aria.js').read_text(encoding='utf-8')
        self.assertIn('spokenReply(li, answer.spoken)', source)
        self.assertNotIn('worded.spoken', source)
        self.assertIn('expected: result.quantity', source)
        self.assertIn('error.status === 409', source)
        self.assertNotIn('Remove item', source)

    def test_read_aloud_toggle_has_its_own_row_and_a_steady_name(self):
        # Task 18: "Read replies aloud: off" wrapped to four lines beside the badge and Close at
        # 390 px; it now sits on its own row under the intro, and its accessible name stays
        # "Read replies aloud" (aria-pressed carries on/off; the visible ": off" is aria-hidden)
        html = self.client.get(ASK).content.decode()
        toggle = html.index('id="ask-voice-replies"')
        self.assertGreater(toggle, html.index('id="assistant-heading"'))
        self.assertNotIn('ask-voice-replies', html[html.index('ask-identity-actions'):html.index('id="assistant-heading"')])
        self.assertIn('<span>Read replies aloud<span aria-hidden="true" data-voice-state>: off</span></span>', html)
        self.assertNotIn('Own row:', html)  # the template comment must not leak
        source = (Path(settings.BASE_DIR) / 'static' / 'js' / 'ask-aria.js').read_text(encoding='utf-8')
        self.assertIn("repliesState.textContent = on ? ': on' : ': off';", source)
        self.assertNotIn('repliesButton.textContent', source)

    def test_failed_undo_shows_an_error_and_removes_undo(self):
        # C-M7: a failed revert re-enabled Undo with a frozen countdown; now the panel is replaced
        # by an error with the cart link, so no Undo is left to press
        source = (Path(settings.BASE_DIR) / 'static' / 'js' / 'ask-aria.js').read_text(encoding='utf-8')
        revert = source[source.index('function revert()'):source.index('// --- failure states')]
        self.assertNotIn('undo.disabled = false', revert)
        # only a 400 (rejected before the cart is touched) proves the revert was not applied; a lost
        # connection or a 404 must not claim "still in your cart"
        self.assertIn('var notApplied = !!(error && error.status === 400);', revert)
        self.assertIn("'Aria couldn’t confirm the undo. Check your cart.'", revert)
        self.assertIn("'Sorry, I couldn’t confirm the undo. Check your cart.'", revert)
        self.assertEqual(revert.count('still in your cart'), 3)  # all three behind notApplied
        self.assertIn("/[.!?]$/.test(String(reason).trim())", revert)  # period before the next sentence
        self.assertIn("'error'", revert)
        css = (Path(settings.BASE_DIR) / 'static' / 'css' / 'assistant.css').read_text(encoding='utf-8')
        self.assertIn('.ask-card--error', css)

    def test_page_script_always_explains_missing_ai_wording(self):
        # E2E A4: a slow model ended with no AI wording and no message; pin the timeout text
        # and the fallback for a stream that ends without a phrasing event
        source = (Path(settings.BASE_DIR) / 'static' / 'js' / 'ask-aria.js').read_text(encoding='utf-8')
        # task 13: a single muted line, and only when the shopper asked for AI wording
        self.assertIn("el('p', 'ask-note', 'AI wording unavailable: '", source)
        self.assertIn("timeout: 'the AI took too long.'", source)
        self.assertIn('var refine = Boolean(opts.refine);', source)
        self.assertIn("if (!worded && !consentAsked) { wordingUnavailable('unavailable'); }", source)

    def test_feature_card_lists_what_aria_cannot_check(self):
        response = self.client.get(ASK)
        for text in ('Dive certification or medical fitness', 'Suitability for a dive plan or depth',
                     'Service history of gear you own', 'Prices or reviews on other sites'):
            self.assertContains(response, text)

    def test_consent_state_and_provider_label(self):
        response = self.client.get(ASK)
        self.assertContains(response, 'data-consent="0"')
        self.assertContains(response, 'Nothing is sent to an AI service unless you allow it.')
        self.assertContains(response, f'data-consent-url="{reverse("chatbot:consent")}"')
        self.client.post(reverse('chatbot:consent'), data='{"consent": true}', content_type='application/json')
        response = self.client.get(ASK)
        self.assertContains(response, 'data-consent="1"')
        self.assertContains(response, "Allowed for this visit: Aria&#x27;s own AI model (Ollama).")

    def test_product_context_from_the_product_page(self):
        product = Product.objects.create(sku='W-MT', name='Pacific 7 mm wetsuit — MT', unit_price=Decimal('459.00'),
                                         stock_quantity=3)
        response = self.client.get(ASK, {'product': product.pk})
        self.assertContains(response, f'data-product-id="{product.pk}"')
        self.assertContains(response, 'Asking about:')
        self.assertContains(response, 'Which size fits me?')
        for bogus in ('abc', '-1', '999999', '１２'):
            with self.subTest(product=bogus):
                self.assertNotContains(self.client.get(ASK, {'product': bogus}), 'data-product-id=')

    def test_find_my_fit_prefills_the_question(self):
        self.assertContains(self.client.get(ASK, {'start': 'fit'}), 'Which wetsuit fits ')
        home = self.client.get(reverse('core:home'))
        self.assertContains(home, f'href="{ASK}?start=fit"')

    def test_staff_cannot_be_offered_add_to_cart(self):
        account = Account.objects.create(username='stf-ask', password_hash='h', account_type=ROLE_STAFF)
        session = self.client.session
        session['account_id'] = account.account_id
        session.save()
        self.assertContains(self.client.get(ASK), 'data-can-shop="0"')

    def test_product_page_links_to_ask_aria_about_fit(self):
        product = Product.objects.create(sku='W-M', name='Pacific 7 mm wetsuit — M', unit_price=Decimal('459.00'),
                                         stock_quantity=3, size_chart=[{'size': 'M', 'height_cm': '170-178'}])
        response = self.client.get(reverse('products:detail', args=[product.pk]))
        self.assertContains(response, f'href="{ASK}?product={product.pk}">Ask Aria about fit</a>')
        self.assertContains(response, 'id="size-guide"')


class AskAriaConversationTests(TestCase):
    """Task 13: bubbles with direction, one disclaimer, and the stale-tab identity check."""

    def login_as(self, username, role=ROLE_CUSTOMER):
        account = Account.objects.create(username=username, password_hash='h', account_type=role)
        session = self.client.session
        session['account_id'] = account.account_id
        session['username'] = account.username
        session.save()
        return account

    def source(self):
        return (Path(settings.BASE_DIR) / 'static' / 'js' / 'ask-aria.js').read_text(encoding='utf-8')

    def test_transcript_is_a_polite_log_with_a_visible_sender(self):
        response = self.client.get(ASK)
        self.assertContains(response, 'role="log" aria-live="polite"')
        self.assertContains(response, '<span class="sf-avatar" aria-hidden="true">A</span><span>Aria</span>')

    def test_one_explains_only_line_under_the_input(self):
        response = self.client.get(ASK)
        self.assertContains(response, 'Aria explains only — it never changes orders or refunds.', count=1)
        self.assertNotIn('It hasn’t changed any order or refund', self.source())

    def test_page_identity_matches_the_endpoint_header(self):
        from chatbot.views import identity
        account = self.login_as('andres.roy')
        response = self.client.get(ASK)
        self.assertContains(response, f'data-identity="{identity(account)}"')
        header = self.client.post(reverse('assistant:ask'), data='{"message": "do you sell fins"}',
                                  content_type='application/json')['X-Aria-Account']
        self.assertEqual(header, identity(account))

    def test_guest_page_identity(self):
        self.assertContains(self.client.get(ASK), 'data-identity="guest"')

    def test_stale_tab_notice_is_in_the_page_and_wired(self):
        response = self.client.get(ASK)
        self.assertContains(response, 'id="ask-stale" role="alert" hidden')
        source = self.source()
        self.assertIn("response.headers.get('X-Aria-Account')", source)
        self.assertIn('in another tab — reload to continue.', source)
        # B-M3: signed out with no other identity (idle timeout, sign-out anywhere): neutral wording
        self.assertIn("'You’ve been signed out. Sign in again to continue.'", source)
        self.assertNotIn('You signed out in another tab', source)

    def test_double_send_and_single_reply_guards(self):
        source = self.source()
        self.assertIn('if (!question || state.controller || state.stale) { return; }', source)
        self.assertIn('DOUBLE_SEND_MS', source)
        # one Aria bubble per question: later steps reuse it
        self.assertEqual(source.count("bubble('assistant')"), 1)

    def test_sources_are_one_closed_disclosure(self):
        source = self.source()
        self.assertIn("el('details', 'ask-sources')", source)
        self.assertIn("'Sources (' + items.length + ')'", source)
        self.assertNotIn('box.open = true', source)

    def test_disclosures_show_a_chevron_and_bubbles_wrap_long_words(self):
        css = (Path(settings.BASE_DIR) / 'static' / 'css' / 'assistant.css').read_text(encoding='utf-8')
        self.assertIn('.ask-sources summary::before, .ask-guide summary::before', css)
        self.assertIn('.ask-sources[open] > summary::before', css)
        self.assertRegex(css, r'\.sf-bubble \{[^}]*overflow-wrap: anywhere')
        self.assertNotIn('ask-progress', css)


class AskAriaCostModeTests(TestCase):
    """Task 20: the page knows whether the chat model is on, off or paused for today, so it never
    asks for consent when no model will be called."""

    def setUp(self):
        cache.clear()  # the daily call count lives in the cache

    def test_mode_on_by_default(self):
        self.assertContains(self.client.get(ASK), 'data-ai-mode="on"')

    @override_settings(ARIA_LLM_PROVIDER='off')
    def test_provider_off(self):
        response = self.client.get(ASK)
        self.assertContains(response, 'data-ai-mode="off"')
        self.assertContains(response, 'AI answers are switched off')
        self.assertNotContains(response, 'Nothing is sent to an AI service unless you allow it.')

    @override_settings(ARIA_LLM_DAILY_CALLS=0)
    def test_daily_cap_reached(self):
        response = self.client.get(ASK)
        self.assertContains(response, 'data-ai-mode="paused"')
        self.assertContains(response, 'AI answers are paused for today')

    def test_script_skips_the_consent_panel_when_no_model_is_called(self):
        source = (Path(settings.BASE_DIR) / 'static' / 'js' / 'ask-aria.js').read_text(encoding='utf-8')
        self.assertIn("if (state.signedIn && !state.consent && data.aiMode === 'on')", source)
        self.assertIn("} else if (payload.paused) {", source)  # excerpts rendered, not an error
        self.assertIn("paused: 'AI answers are paused for today.'", source)
        # C-M4: once a reply says the cap is reached, the page stops offering consent for a model
        # the server won't call, and the consent line says so
        self.assertIn("if (state.signedIn) { aiPaused(); }", source)
        self.assertIn("data.aiMode = 'paused';", source)


class WordmarkLinkTests(TestCase):
    """The "aria" wordmark opens the hero landing page (it pointed at Browse, so nothing linked home)."""

    def test_wordmark_goes_home(self):
        from django.urls import reverse
        page = self.client.get(reverse('products:browse')).content.decode()
        self.assertIn(f'class="aria-wordmark" href="{reverse("core:home")}"', page)
