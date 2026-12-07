// Ask Aria page (Figma "AI Feature" 2104:25): text + voice shopping assistant and policy chat.
//
// Questions go to assistant:ask (SSE: facts, phrasing | phrasing_unavailable | consent_required,
// done). Catalogue facts (size, stock, price, compatibility) come from read-only server tools;
// the chat model may only word them, and only after consent (chatbot:consent). Policy questions
// from signed-in visitors go to chatbot:stream (SSE: sources, token, suggestions, done, error),
// also after consent. Adding to the cart happens only when the shopper presses Approve, through
// the normal CSRF-protected cart endpoints; Undo sets the quantity back within 30 seconds.
//
// All server and catalogue text is inserted with textContent, never as HTML (product names are
// untrusted data). Esc or Stop ends listening or an answer in progress and keeps the draft.
(function () {
  'use strict';

  var form = document.getElementById('ask-form');
  if (!form || !window.fetch || !window.TextDecoder) { return; }

  var data = form.dataset;
  var conversation = document.getElementById('ask-conversation');
  var input = document.getElementById('ask-message');
  var send = document.getElementById('ask-send');
  var stopButton = document.getElementById('ask-stop');
  var voiceButton = document.getElementById('ask-voice');
  var voiceNote = document.getElementById('ask-voice-note');
  var repliesButton = document.getElementById('ask-voice-replies');
  var status = document.getElementById('ask-status');
  var announcer = document.getElementById('ask-announce');
  var capture = document.getElementById('ask-capture');
  var heard = document.getElementById('ask-heard');
  var consentText = document.getElementById('ask-consent-text');
  var consentRevoke = document.getElementById('ask-consent-revoke');
  var csrf = form.querySelector('input[name="csrfmiddlewaretoken"]').value;
  var voice = window.AriaVoice || { canListen: false, canSpeak: false, isListening: function () { return false; },
    stopListening: function () {}, speak: function () {}, cancelSpeech: function () { return false; } };
  var reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)');

  var UNDO_SECONDS = 30;
  var MSG_UNAVAILABLE = 'Aria is unavailable right now. Please try again later, or talk to our staff.';
  var state = {
    controller: null,
    consent: data.consent === '1',
    productId: data.productId ? parseInt(data.productId, 10) : null,
    speakReplies: false,
    signedIn: data.signedIn === '1',
    canShop: data.canShop === '1'
  };

  // --- small DOM helpers -----------------------------------------------------------------

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) { node.className = className; }
    if (text) { node.textContent = text; }
    return node;
  }

  function button(label, className, onClick) {
    var node = el('button', className, label);
    node.type = 'button';
    node.addEventListener('click', onClick);
    return node;
  }

  function link(label, href, className) {
    var node = el('a', className, label);
    node.href = href;
    return node;
  }

  function reveal(node) {
    node.scrollIntoView({ block: 'nearest', behavior: reduceMotion && reduceMotion.matches ? 'auto' : 'smooth' });
  }

  function announce(text) {
    if (!text) { return; }
    announcer.textContent = '';
    window.setTimeout(function () { announcer.textContent = text; }, 60);
  }

  function setStatus(text) { status.textContent = text || ''; }

  function words(text) { return text.trim() ? text.trim().split(/\s+/).length : 0; }

  function bubble(kind, who) {
    var li = el('li', 'sf-bubble sf-bubble--' + kind);
    li.appendChild(el('p', 'sf-bubble__who', who));
    conversation.appendChild(li);
    reveal(li);
    return li;
  }

  function resetBubble(li, kind) {
    li.className = 'sf-bubble sf-bubble--' + (kind || 'assistant');
    while (li.childNodes.length > 1) { li.removeChild(li.lastChild); }
  }

  function heading(li, eyebrow, title, subtitle) {
    if (eyebrow) { li.appendChild(el('p', 'ask-eyebrow', eyebrow)); }
    if (title) { li.appendChild(el('h3', 'ask-title', title)); }
    if (subtitle) { li.appendChild(el('p', 'ask-sub', subtitle)); }
  }

  function card(headingText, lines, tone) {
    var box = el('div', 'ask-card' + (tone ? ' ask-card--' + tone : ''));
    if (headingText) { box.appendChild(el('p', 'ask-card__heading', headingText)); }
    (lines || []).forEach(function (line) { box.appendChild(el('p', null, line)); });
    return box;
  }

  function actions(parent) {
    var row = el('div', 'ask-actions');
    parent.appendChild(row);
    return row;
  }

  function humanHelp(parent) {
    var p = el('p', 'ask-person', 'Prefer a person? ');
    p.appendChild(link(data.helpLabel, data.helpUrl, 'text-action'));
    parent.appendChild(p);
  }

  // every spoken line is also shown as text ("Spoken reply", Figma script 2104:45)
  function spokenReply(li, text, speakNow) {
    var box = li.querySelector('.ask-spoken');
    if (!box) {
      box = el('div', 'ask-spoken');
      box.appendChild(el('p', 'ask-spoken__label', 'Spoken reply'));
      box.appendChild(el('p', 'ask-spoken__text'));
      li.appendChild(box);
    }
    box.querySelector('.ask-spoken__text').textContent = '“' + text + '”';
    if (speakNow !== false && state.speakReplies) { voice.speak(text); }
  }

  // --- busy / stop -----------------------------------------------------------------------

  function setBusy(busy, label) {
    send.disabled = busy;
    voiceButton.disabled = busy;
    stopButton.hidden = !busy;
    send.textContent = busy ? (label || 'Aria is checking…') : 'Ask Aria';
    setStatus(busy ? (label || 'Aria is checking.') + ' Press Esc or Stop to stop.' : '');
  }

  function stopAll() {
    if (voice.isListening()) { voice.stopListening(); return true; }
    if (state.controller) { state.controller.abort(); return true; }
    return voice.cancelSpeech();
  }

  stopButton.addEventListener('click', function () {
    stopAll();
    input.focus();
  });
  document.addEventListener('keydown', function (event) {
    if (event.key === 'Escape' && stopAll()) { event.preventDefault(); }
  });

  // --- network -----------------------------------------------------------------------------

  function postJson(url, body, signal) {
    return fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf, 'Accept': 'text/event-stream' },
      body: JSON.stringify(body),
      signal: signal
    });
  }

  function postForm(url, fields) {
    var body = new FormData();
    Object.keys(fields).forEach(function (key) { body.append(key, fields[key]); });
    return fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'X-CSRFToken': csrf, 'Accept': 'application/json' },
      body: body
    }).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (json) {
        if (!response.ok) {
          var error = new Error(json.error || 'request failed');
          error.status = response.status;
          error.body = json;
          throw error;
        }
        return json;
      });
    });
  }

  // Parse "event: x\ndata: {...}" blocks; returns the unparsed remainder.
  function drain(buffer, onEvent) {
    var blocks = buffer.split('\n\n');
    var rest = blocks.pop();
    blocks.forEach(function (block) {
      var name = null, payload = '';
      block.split('\n').forEach(function (line) {
        if (line.indexOf('event: ') === 0) { name = line.slice(7); }
        else if (line.indexOf('data: ') === 0) { payload += line.slice(6); }
      });
      if (!name) { return; }
      try { onEvent(name, JSON.parse(payload)); } catch (e) { /* ignore a malformed block */ }
    });
    return rest;
  }

  function readEvents(response, onEvent) {
    var reader = response.body.getReader();
    var decoder = new TextDecoder();
    var buffer = '';
    function pump() {
      return reader.read().then(function (chunk) {
        if (chunk.done) { drain(buffer + '\n\n', onEvent); return; }
        buffer = drain(buffer + decoder.decode(chunk.value, { stream: true }), onEvent);
        return pump();
      });
    }
    return pump();
  }

  function urlFor(template, id) { return template.replace(/0\/$/, id + '/'); }

  // --- consent (AI-09) ------------------------------------------------------------------------

  function setConsent(value) {
    state.consent = value;
    if (consentText) {
      consentText.textContent = value ? 'Allowed for this visit: ' + data.providerLabel + '.'
        : 'Off. Nothing is sent to an AI service unless you allow it.';
    }
    if (consentRevoke) { consentRevoke.hidden = !value; }
  }

  function saveConsent(value) {
    return postJson(data.consentUrl, { consent: value }).then(function (response) {
      if (!response.ok) { throw new Error('consent failed'); }
      return response.json();
    }).then(function (body) { setConsent(Boolean(body.consent)); return body.consent; });
  }

  if (consentRevoke) {
    consentRevoke.addEventListener('click', function () {
      saveConsent(false).then(function () {
        announce('Stopped sharing. Nothing more is sent to the AI service.');
        consentRevoke.blur();
      }).catch(function () { setStatus('Couldn’t change the setting. Please try again.'); });
    });
  }

  // decline: what still works without the model (the manual size guide, a person)
  function consentPanel(li, purpose, onAllow, onDecline) {
    var panel = el('div', 'ask-panel');
    heading(panel, 'Ask Aria · Your permission', 'Share your question with the AI service?',
      purpose === 'policy' ? 'Policy answers are written by an AI model from Aria’s documents'
        : 'Optional · the facts above already come straight from Aria’s catalogue');
    panel.appendChild(card('Before sending', ['Nothing has been sent to an AI service.'], 'source'));
    panel.appendChild(card('What is shared', [
      purpose === 'policy' ? 'Your question, and for order questions a summary of your own orders.'
        : 'Your question and the facts shown here: product names, sizes, the measurements you typed, stock and prices.',
      'Never your name, address, email or payment details.']));
    panel.appendChild(card('Where it goes', [data.providerLabel + '. ' + data.providerWhere,
      'Your choice is remembered for this visit. You can stop sharing at any time.']));
    panel.appendChild(card('Voice', ['Aria’s servers never receive audio: your browser turns speech into text, and only the text you confirm is used. Some browsers, such as Chrome, use their own online speech service for this.']));
    var row = actions(panel);
    var allow = button('Share and continue', 'btn btn-primary', function () {
      allow.disabled = true;
      saveConsent(true).then(function () {
        panel.remove();
        announce('Sharing allowed for this visit.');
        onAllow();
      }).catch(function () { allow.disabled = false; setStatus('Couldn’t save your choice. Please try again.'); });
    });
    row.appendChild(allow);
    row.appendChild(button(purpose === 'size' ? 'No thanks, use the size chart' : 'No thanks', 'btn btn-secondary',
      function () { panel.remove(); onDecline(); }));
    li.appendChild(panel);
    spokenReply(li, purpose === 'size' ? 'Share measurements, or choose your size yourself.'
      : 'May I share your question with the AI service?');
    announce('Consent required. Sends your question to ' + data.providerLabel + '. Share, or continue without it.');
    reveal(panel);
    allow.focus();
  }

  // --- answers ------------------------------------------------------------------------------

  function priceText(p) {
    return p.on_sale ? 'Sale $' + p.price + ' ' + p.currency + ' (was $' + p.list_price + ')'
      : '$' + p.price + ' ' + p.currency;
  }

  function stockBadge(p) {
    var tone = p.stock === 'out' ? 'neutral' : (p.stock === 'low' ? 'warning' : 'success');
    return el('span', 'status-badge status-badge--' + tone, p.stock_label);
  }

  function productList(products) {
    var list = el('ul', 'ask-products');
    list.setAttribute('aria-label', 'Products');
    products.forEach(function (p) {
      var item = el('li', 'ask-product');
      item.appendChild(link(p.name, p.url, 'ask-product__name'));
      var meta = el('p', 'ask-product__meta');
      meta.appendChild(el('span', null, priceText(p)));
      meta.appendChild(stockBadge(p));
      item.appendChild(meta);
      list.appendChild(item);
    });
    return list;
  }

  function sources(li, titles) {
    if (!titles || !titles.length) { return; }
    li.appendChild(el('p', 'visually-hidden', 'Sources:'));
    var list = el('ul', 'sf-sources');
    list.setAttribute('aria-label', 'Cited sources');
    titles.forEach(function (title) { list.appendChild(el('li', 'sf-source', 'Source · ' + title)); });
    li.appendChild(list);
  }

  // manual size guide (2104:39): choose a size from the chart; no AI needed
  function sizeGuide(li, guide, open) {
    var wrap = el(open ? 'div' : 'details', 'ask-guide');
    if (!open) { wrap.appendChild(el('summary', null, 'See the full size chart')); }
    var fieldset = el('fieldset', 'ask-guide__sizes');
    fieldset.appendChild(el('legend', 'ask-card__heading', guide.title));
    var name = 'size-' + Math.random().toString(36).slice(2);
    guide.rows.forEach(function (row) {
      var label = el('label', 'ask-size');
      var radio = el('input');
      radio.type = 'radio';
      radio.name = name;
      radio.value = row.size;
      radio.checked = row.size === guide.selected;
      label.appendChild(radio);
      var text = el('span', 'ask-size__text');
      text.appendChild(el('span', 'ask-size__name', row.name + ' (' + row.size + ')'
        + (row.size === guide.selected ? ' · chart match' : '')));
      text.appendChild(el('span', null, row.summary));
      text.appendChild(el('span', 'ask-size__stock', row.product ? row.product.stock_label + ' · ' + priceText(row.product)
        : 'Not stocked in this size'));
      label.appendChild(text);
      fieldset.appendChild(label);
    });
    wrap.appendChild(fieldset);
    if (state.canShop) {
      var row = actions(wrap);
      row.appendChild(button('Choose this size', 'btn btn-secondary', function () {
        var picked = fieldset.querySelector('input:checked');
        var chosen = picked && guide.rows.filter(function (r) { return r.size === picked.value; })[0];
        if (!chosen) { setStatus('Choose a size first.'); return; }
        if (!chosen.product || chosen.product.stock === 'out') {
          setStatus(chosen.name + ' is not in stock. Choose another size or talk to our staff.');
          return;
        }
        approval(li, proposalFrom(chosen.product));
      }));
    }
    li.appendChild(wrap);
    return wrap;
  }

  function proposalFrom(p) {
    return { product_id: p.id, name: p.name, size: p.size, size_name: p.size, price: p.price, currency: p.currency };
  }

  function copyText(answer) {
    var lines = [answer.title, answer.subtitle];
    answer.cards.forEach(function (c) { lines.push(c.heading + ': ' + c.lines.join(' ')); });
    answer.products.forEach(function (p) { lines.push(p.name + ' · ' + priceText(p) + ' · ' + p.stock_label); });
    if (answer.note) { lines.push(answer.note); }
    return lines.filter(Boolean).join('\n');
  }

  function renderAnswer(li, answer, question, opts) {
    resetBubble(li, answer.kind === 'cant_check' || answer.kind === 'out_of_scope' ? 'refusal' : 'assistant');
    li.classList.add('ask-answer');
    heading(li, answer.eyebrow, answer.title, answer.subtitle);
    answer.cards.forEach(function (c) { li.appendChild(card(c.heading, c.lines, c.tone)); });
    if (answer.products.length) { li.appendChild(productList(answer.products)); }
    if (answer.size_guide) { sizeGuide(li, answer.size_guide, answer.kind === 'clarify'); }
    if (answer.note) { li.appendChild(el('p', 'ask-note', answer.note)); }
    sources(li, answer.sources);

    var row = actions(li);
    if (answer.primary) { row.appendChild(link(answer.primary.label, answer.primary.url, 'btn btn-primary')); }
    if (answer.proposal && state.canShop) {
      row.appendChild(button('Add ' + (answer.proposal.size ? 'size ' + answer.proposal.size : 'it') + ' to cart',
        'btn btn-secondary', function () { approval(li, answer.proposal); }));
    }
    answer.choices.forEach(function (choice) {
      row.appendChild(button(choice.label, 'btn btn-secondary', function () {
        if (!send.disabled) { ask(choice.question); }
      }));
    });
    if (answer.kind === 'answer' && answer.refine && !state.consent) {
      var refine = button('Explain this answer with AI', 'btn btn-secondary', function () {
        refine.remove();
        consentPanel(li, answer.size_guide ? 'size' : 'catalogue', function () {
          ask(question, { reuse: li });
        }, function () {
          var chart = li.querySelector('details.ask-guide');
          if (chart) { chart.open = true; reveal(chart); }
          spokenReply(li, 'Choose a size from the chart. No sharing needed.');
          announce('Manual size guide. No AI data sharing. Choose a size to continue.');
        });
      });
      row.appendChild(refine);
      li.appendChild(el('p', 'ask-note', 'AI wording is optional. Permission comes next, before anything is sent.'));
    }
    if (answer.kind === 'answer' && navigator.clipboard) {
      row.appendChild(button('Copy answer', 'btn btn-link', function () {
        navigator.clipboard.writeText(copyText(answer)).then(function () { setStatus('Answer copied.'); });
      }));
    }
    if (answer.kind === 'cant_check' || answer.kind === 'out_of_scope' || answer.kind === 'sign_in') {
      humanHelp(li);
    }
    if (!opts || !opts.deferSpeech) { spokenReply(li, answer.spoken); }
    announce(answer.announce);
  }

  // --- approval + undo (AI-10, 2104:38, 2104:41..44) ----------------------------------------

  function panelIn(li) {
    var old = li.querySelector('.ask-panel');
    if (old) { old.remove(); }
    var panel = el('div', 'ask-panel');
    li.appendChild(panel);
    return panel;
  }

  function approval(li, proposal) {
    var panel = panelIn(li);
    var item = proposal.name;
    heading(panel, 'Ask Aria · Your approval', 'Approve this change?', 'Nothing is added until you approve');
    panel.appendChild(card('Exact change', ['Item: ' + item, proposal.size ? 'Size: ' + proposal.size : '',
      'Quantity: +1', 'Price: $' + proposal.price + ' ' + proposal.currency, 'Payment: no charge'].filter(Boolean)));
    panel.appendChild(card('Undo for ' + UNDO_SECONDS + ' s',
      ['Countdown starts after approval. You can remove the item during that time.'], 'source'));
    var row = actions(panel);
    var approve = button('Approve and add to cart', 'btn btn-primary', function () {
      approve.disabled = true;
      postForm(urlFor(data.cartAddUrl, proposal.product_id), { quantity: 1 }).then(function (result) {
        added(li, proposal, result);
      }).catch(function (error) {
        approve.disabled = false;
        setStatus('Couldn’t add it: ' + error.message + ' Nothing was added.');
      });
    });
    row.appendChild(approve);
    row.appendChild(button('Don’t add', 'btn btn-secondary', function () {
      panel.remove();
      announce('Not added. Your cart is unchanged.');
    }));
    spokenReply(li, 'Add one ' + (proposal.size ? 'size ' + proposal.size + ' ' : '') + 'item? Please approve.');
    announce('Approval needed. Add one ' + item + '. No charge. Undo available for ' + UNDO_SECONDS
      + ' seconds after approval.');
    reveal(panel);
    approve.focus();
  }

  function updateCartBadge(count) {
    var cart = document.querySelector('.aria-iconbtn[href="' + data.cartUrl + '"]');
    if (!cart) { return; }
    cart.setAttribute('aria-label', 'Cart (' + count + ')');
    var badge = cart.querySelector('.count');
    if (!count) { if (badge) { badge.remove(); } return; }
    if (!badge) { badge = el('span', 'count'); badge.setAttribute('aria-hidden', 'true'); cart.appendChild(badge); }
    badge.textContent = String(count);
  }

  function added(li, proposal, result) {
    var panel = panelIn(li);
    updateCartBadge(result.cart_count);
    heading(panel, 'Cart updated', 'Added to your cart', 'Approved by you · no payment taken');
    panel.appendChild(card(result.name, [(proposal.size ? 'Size ' + proposal.size + ' · ' : '') + 'Quantity 1',
      'In your cart: ' + result.previous + ' → ' + result.quantity]));
    var timerHeading = el('p', 'ask-card__heading', 'Undo for ' + UNDO_SECONDS + ' s');
    panel.appendChild(timerHeading);
    var bar = el('div', 'ask-countdown');
    var fill = el('div', 'ask-countdown__fill');
    bar.appendChild(fill);
    bar.setAttribute('aria-hidden', 'true');
    panel.appendChild(bar);
    var help = el('p', 'ask-note', 'Undo removes it from your cart');
    panel.appendChild(help);
    var row = actions(panel);
    var remaining = UNDO_SECONDS;
    var undo = button('Undo · ' + remaining + ' s remaining', 'btn btn-primary', function () { revert(); });
    row.appendChild(undo);
    var cartLink = link('View cart', data.cartUrl, 'btn btn-secondary');
    row.appendChild(cartLink);
    spokenReply(li, 'Added. You can undo for thirty seconds.');
    announce('Added one ' + result.name + '. Undo available. ' + UNDO_SECONDS + ' seconds remaining.');

    var timer = window.setInterval(function () {
      remaining -= 1;
      fill.style.transform = 'scaleX(' + Math.max(remaining, 0) / UNDO_SECONDS + ')';
      if (remaining === 10) { announce('10 seconds left to undo.'); }
      if (remaining > 0) { undo.textContent = 'Undo · ' + remaining + ' s remaining'; return; }
      // the window ends for good: no later "remove" that could wipe cart changes made since
      window.clearInterval(timer);
      timerHeading.textContent = 'Undo window ended';
      bar.remove();
      help.textContent = 'The item stays in your cart';
      cartLink.textContent = 'Added — view cart';
      undo.remove();
      cartLink.className = 'btn btn-primary';
      spokenReply(li, 'Your cart has the item.');
      announce('Undo window ended. The item stays in your cart. View cart to change it.');
    }, 1000);

    function revert() {
      undo.disabled = true;
      window.clearInterval(timer);
      // expected: the quantity our Add left; the server refuses (409) if the cart changed since
      postForm(urlFor(data.cartUpdateUrl, result.product_id),
        { quantity: result.previous, expected: result.quantity }).then(function (back) {
        updateCartBadge(back.cart_count);
        var done = panelIn(li);
        heading(done, 'Cart updated', 'Removed from your cart', 'Your cart is back to how it was');
        done.appendChild(card(result.name, ['In your cart: ' + result.quantity + ' → ' + back.quantity]));
        spokenReply(li, 'Removed. Your cart is back to how it was.');
        announce('Removed ' + result.name + ' from your cart.');
      }).catch(function (error) {
        if (error && error.status === 409) {
          if (error.body && typeof error.body.cart_count === 'number') { updateCartBadge(error.body.cart_count); }
          var changed = panelIn(li);
          heading(changed, 'Cart unchanged', 'Your cart changed', 'Nothing was undone');
          changed.appendChild(card(result.name, ['Your cart was changed somewhere else since you added this, '
            + 'so Aria didn’t undo anything. Check your cart to make changes.'], 'warning'));
          var row2 = actions(changed);
          var view = link('View cart', data.cartUrl, 'btn btn-primary');
          row2.appendChild(view);
          spokenReply(li, 'Your cart changed, so nothing was undone. Please check your cart.');
          announce('Your cart changed since you added this. Nothing was undone. View cart to make changes.');
          view.focus();
          return;
        }
        undo.disabled = false;
        setStatus('Couldn’t undo. Open your cart to remove the item.');
      });
    }
    undo.focus();
  }

  // --- failure states -------------------------------------------------------------------------

  // AI-08 model down: keep the question, offer the size guide and a person
  function modelDown(li, question) {
    resetBubble(li, 'refusal');
    heading(li, 'Ask Aria · Unavailable', 'Aria isn’t responding', 'Your question is kept here');
    li.appendChild(card('Assistant unavailable', ['The assistant isn’t responding.'], 'warning'));
    li.appendChild(card('Your question · kept', [question]));
    var guide = card('Choose your size yourself', ['Every product page has a size guide. No assistant or data sharing needed.']);
    guide.appendChild(link('Size guide', data.productUrl ? data.productUrl + '#size-guide' : data.browseUrl + '?q=wetsuit',
      'btn btn-primary'));
    li.appendChild(guide);
    var row = actions(li);
    row.appendChild(button('Try again', 'btn btn-secondary', function () { if (!send.disabled) { ask(question, { reuse: li }); } }));
    humanHelp(li);
    input.value = input.value || question;
    spokenReply(li, 'The assistant isn’t responding. The size guide is on the page.');
    announce('Assistant not responding. Size guide link.');
  }

  // AI-04 stopped: nothing more happens; the draft stays
  function stopped(li, question) {
    resetBubble(li, 'assistant');
    heading(li, 'Ask Aria · Stopped', 'Stopped. Your question is saved', 'Nothing more happens until you continue');
    var n = words(question);
    li.appendChild(card('Stopped', ['Stopped. Draft kept, ' + n + (n === 1 ? ' word.' : ' words.')], 'source'));
    li.appendChild(card('Saved draft', [question]));
    var row = actions(li);
    row.appendChild(button('Keep question for later', 'btn btn-secondary', function () {
      input.value = question;
      input.focus();
    }));
    row.appendChild(button('Continue', 'btn btn-primary', function () { if (!send.disabled) { ask(question, { reuse: li }); } }));
    input.value = question;
    spokenReply(li, 'Stopped. Your draft is saved.');
    announce('Stopped. Draft kept, ' + n + ' words. Keep or continue.');
  }

  function plainError(li, message) {
    resetBubble(li, 'refusal');
    li.appendChild(el('p', 'sf-bubble__text', message));
    announce(message);
  }

  // --- policy chatbot (signed in): chatbot:stream ------------------------------------------

  function runPolicy(li, question) {
    if (!state.consent) {
      resetBubble(li, 'assistant');
      li.appendChild(el('p', 'sf-bubble__text', 'This is a policy question. Aria’s AI model writes policy answers from Aria’s documents.'));
      consentPanel(li, 'policy', function () { ask(question, { reuse: li }); }, function () {
        resetBubble(li, 'assistant');
        li.appendChild(el('p', 'sf-bubble__text', 'Without the AI service I can’t answer policy questions. Our team can help.'));
        humanHelp(li);
        spokenReply(li, 'Our team can help with that.');
        announce('Not shared. Talk to Aria staff link available.');
      });
      return Promise.resolve();
    }
    resetBubble(li, 'assistant');
    var text = el('p', 'sf-bubble__text', 'Looking through Aria’s policies…');
    li.appendChild(text);
    var cited = [], suggestions = [], started = false, finished = false;

    function fail(message, refused) {
      li.className = 'sf-bubble sf-bubble--refusal';
      text.textContent = message;
      if (suggestions.length) { showSuggestions(li, suggestions); }
      if (refused !== false) { humanHelp(li); }
      spokenReply(li, refused === false ? message : 'I couldn’t find that, so I won’t guess. A person can help.');
      announce(message);
    }

    function onEvent(name, payload) {
      if (name === 'sources') {
        cited = payload.sources || [];
      } else if (name === 'token') {
        if (!started) { text.textContent = ''; started = true; }
        text.textContent += payload.text || '';
      } else if (name === 'suggestions') {
        suggestions = payload.suggestions || [];
      } else if (name === 'done') {
        finished = true;
        if (payload.refused) {
          fail(text.textContent, true);
        } else {
          sources(li, cited.map(function (s) { return s.heading ? s.title + ' · ' + s.heading : s.title; }));
          li.appendChild(el('p', 'ask-note', 'Aria explains only. It hasn’t changed any order or refund.'));
          spokenReply(li, 'Here’s what Aria’s policy says. The details are on screen.');
          announce('Answer ready. ' + text.textContent);
        }
      } else if (name === 'error') {
        finished = true;
        fail(MSG_UNAVAILABLE);
      }
    }

    return postJson(data.streamUrl, { message: question }, state.controller && state.controller.signal).then(function (response) {
      if (response.status === 409) { setConsent(false); return runPolicy(li, question); }
      if (response.status === 401 || response.status === 403) { fail('Your session has ended. Please sign in again.', false); return; }
      if (!response.ok || !response.body) {
        return response.json().catch(function () { return {}; }).then(function (body) {
          // 400 (bad question) and 429 (too many questions, one at a time, daily cap) carry a
          // message written for the shopper
          var told = (response.status === 400 || response.status === 429) && body.error;
          fail(told ? body.error : MSG_UNAVAILABLE, !told);
        });
      }
      return readEvents(response, onEvent).then(function () { if (!finished) { fail(MSG_UNAVAILABLE); } });
    });
  }

  function showSuggestions(li, suggestions) {
    var usable = suggestions.filter(function (s) { return s && typeof s.title === 'string' && typeof s.question === 'string'; });
    if (!usable.length) { return; }
    li.appendChild(el('p', 'ask-note', 'Did you mean:'));
    var list = el('ul', 'sf-sources');
    list.setAttribute('aria-label', 'Suggested topics');
    usable.slice(0, 3).forEach(function (s) {
      var item = el('li');
      item.appendChild(button(s.title, 'btn btn-secondary btn-sm', function () { if (!send.disabled) { ask(s.question); } }));
      list.appendChild(item);
    });
    li.appendChild(list);
  }

  // --- ask --------------------------------------------------------------------------------------

  function waiting(li) {
    resetBubble(li, 'assistant');
    heading(li, 'Ask Aria · Checking', 'Checking the catalogue', 'Stop any time · Esc');
    var bar = el('div', 'ask-progress');
    bar.setAttribute('role', 'progressbar');
    bar.setAttribute('aria-label', 'Checking');
    bar.appendChild(el('div', 'ask-progress__fill'));
    li.appendChild(bar);
    li.setAttribute('aria-busy', 'true');
    spokenReply(li, 'Checking.');
    announce('Checking the catalogue. Stop available.');
  }

  function ask(question, opts) {
    opts = opts || {};
    question = question.trim();
    if (!question || state.controller) { return; }
    capture.hidden = true;
    voice.cancelSpeech();
    if (!opts.reuse) {
      var userLi = bubble('user', 'You');
      userLi.appendChild(el('p', 'sf-bubble__text', question));
    }
    var li = opts.reuse || bubble('assistant', 'Aria · AI assistant');
    input.value = '';
    waiting(li);
    state.controller = new AbortController();
    setBusy(true);
    var refine = state.consent;
    var answer = null, policy = false, worded = false, consentAsked = false;

    function onEvent(name, payload) {
      if (name === 'facts') {
        answer = payload.answer;
        if (answer.kind === 'policy') { policy = true; return; }
        renderAnswer(li, answer, question, { deferSpeech: refine && answer.refine });
      } else if (name === 'phrasing') {
        // the model's wording is only ever this labelled card; the headline and the spoken
        // line stay the deterministic answer (a checked model line can still be wrong)
        li.insertBefore(card('In plain words · worded by ' + data.providerLabel + ' from the facts above',
          [payload.text].filter(Boolean), 'ai'), li.querySelector('.ask-actions'));
      } else if (name === 'phrasing_unavailable') {
        wordingUnavailable(payload.reason);
      } else if (name === 'consent_required') {
        consentAsked = true;
        setConsent(false);
      }
      if (name === 'phrasing' || name === 'phrasing_unavailable') { worded = true; }
    }

    // every AI-wording request ends with a visible outcome, even if the stream ended without one
    function wordingUnavailable(reason) {
      var why = {
        unchecked: 'The AI wording didn’t match the catalogue facts, so it isn’t shown.',
        timeout: 'The AI took too long, so Aria stopped waiting.',
        busy: 'Aria is still wording your previous answer, so this one wasn’t sent to the AI.'
      }[reason] || 'Aria’s AI service isn’t responding.';
      li.insertBefore(card('AI wording unavailable — the answer above is from Aria’s catalogue',
        [why + ' The facts above come straight from the catalogue.'], 'warning'),
      li.querySelector('.ask-actions'));
      announce('AI wording unavailable. The answer above is from Aria’s catalogue.');
    }

    postJson(data.assistUrl, { message: question, product_id: state.productId, refine: refine },
      state.controller.signal).then(function (response) {
      if (response.status === 429 || response.status === 400) {
        return response.json().catch(function () { return {}; }).then(function (body) {
          plainError(li, body.error || MSG_UNAVAILABLE);
          input.value = question;
        });
      }
      if (!response.ok || !response.body) { modelDown(li, question); return; }
      return readEvents(response, onEvent).then(function () {
        if (!answer) { modelDown(li, question); return; }
        if (policy) {
          if (!state.signedIn) { modelDown(li, question); return; }
          return runPolicy(li, question);
        }
        if (refine && answer.refine) {
          if (!worded && !consentAsked) { wordingUnavailable('unavailable'); }
          spokenReply(li, answer.spoken);
        }
      });
    }).catch(function (error) {
      if (error && error.name === 'AbortError') { stopped(li, question); } else { modelDown(li, question); }
    }).then(function () {
      li.removeAttribute('aria-busy');
      state.controller = null;
      setBusy(false);
    });
  }

  form.addEventListener('submit', function (event) {
    event.preventDefault();
    if (!send.disabled) { ask(input.value); }
  });

  // Enter sends, Shift+Enter adds a new line
  input.addEventListener('keydown', function (event) {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      if (!send.disabled) { ask(input.value); }
    }
  });

  document.querySelectorAll('[data-ask]').forEach(function (chip) {
    chip.addEventListener('click', function () { if (!send.disabled) { ask(chip.dataset.ask); } });
  });

  var clearContext = document.getElementById('ask-context-clear');
  if (clearContext) {
    clearContext.addEventListener('click', function () {
      state.productId = null;
      document.getElementById('ask-context').hidden = true;
      announce('Asking about any gear.');
      input.focus();
    });
  }

  // --- voice ------------------------------------------------------------------------------------

  function setSpeakReplies(on) {
    state.speakReplies = on;
    repliesButton.setAttribute('aria-pressed', on ? 'true' : 'false');
    repliesButton.textContent = on ? 'Read replies aloud: on' : 'Read replies aloud: off';
    try { window.localStorage.setItem('aria-voice-replies', on ? '1' : '0'); } catch (e) { /* private mode */ }
    if (!on) { voice.cancelSpeech(); }
  }

  if (voice.canSpeak) {
    repliesButton.hidden = false;
    var saved = null;
    try { saved = window.localStorage.getItem('aria-voice-replies'); } catch (e) { /* private mode */ }
    setSpeakReplies(saved === '1');
    repliesButton.addEventListener('click', function () { setSpeakReplies(!state.speakReplies); });
  }

  // AI-02 capture: the transcript waits for confirmation; nothing is sent before "Yes, check it"
  function showCapture(text) {
    input.value = text;
    heard.textContent = 'Heard: ' + text;
    capture.hidden = false;
    reveal(capture);
    if (state.speakReplies) { voice.speak('I heard your question. Is that right?'); }
    announce('Heard: ' + text + '. Edit field available. Confirm to check.');
    document.getElementById('ask-capture-yes').focus();
  }

  document.getElementById('ask-capture-yes').addEventListener('click', function () { ask(input.value); });
  document.getElementById('ask-capture-edit').addEventListener('click', function () {
    capture.hidden = true;
    input.focus();
  });

  if (voice.canListen) {
    voiceButton.hidden = false;
    voiceNote.hidden = false;
    voiceButton.addEventListener('click', function () {
      if (voice.isListening()) { voice.stopListening(); return; }
      var draft = input.value;
      var started = voice.listen({
        interim: function (text) { input.value = text; },
        error: function (code) {
          setStatus(code === 'not-allowed' || code === 'service-not-allowed'
            ? 'Microphone permission was denied. You can type instead.'
            : (code === 'no-speech' ? 'I didn’t hear anything. Try again or type instead.' : 'Voice input stopped. You can type instead.'));
        },
        end: function (text) {
          voiceButton.textContent = 'Use voice';
          stopButton.hidden = true;
          send.disabled = false;
          if (text) { showCapture(text); } else { input.value = input.value || draft; }
        }
      });
      if (!started) { setStatus('Voice input isn’t available right now. You can type instead.'); return; }
      if (voice.canSpeak && !state.speakReplies) { setSpeakReplies(true); }
      voice.cancelSpeech();
      capture.hidden = true;
      voiceButton.textContent = 'Listening… stop';
      stopButton.hidden = false;
      send.disabled = true;
      setStatus('Listening. Speak your question, then pause. Press Esc or Stop to stop; your draft is kept.');
      announce('Listening.');
    });
  }

  announce('Ask Aria ready. Ask about gear, sizing or an order. Text' + (voice.canListen ? ' and voice' : '') + ' available.');
  if (input.value) {
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
  }
}());
