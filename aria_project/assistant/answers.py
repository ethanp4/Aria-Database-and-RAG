"""Compose an Ask Aria shopping answer from the catalogue tools (no language model here).

compose(text, account=..., product=..., can_shop=...) -> dict, sent to the page as the `facts`
event (assistant/views.py). Every number in it comes from catalogue.py or the question itself.

Keys (all present; the page renders each Figma AI-Feature state from them):
    kind       answer | clarify | cant_check | out_of_scope | orders | sign_in | policy
    eyebrow, title, subtitle   headings ("Ask Aria · Answer", "Medium-Tall is the chart match", ...)
    spoken     the one short line read aloud (and shown as "Spoken reply")
    announce   the screen-reader live-region text (Figma script column)
    cards      [{heading, lines: [str], tone: '' | 'source' | 'warning' | 'flag'}]
    products   catalogue.product_facts rows (links, price incl. promotion, stock label), each listed
               once; a row may add label (family name), price_label (family price or range),
               detail [str] (sizes in stock, compatibility verdict) and tone ('' | 'warning')
    size_guide None | {title, rows: [{size, name, summary, product}], selected}  (manual guide 2104:39)
    choices    [{label, question}] buttons that ask a follow-up question
    sources    [str] cited sources
    note       caveat line under the answer
    primary    None | {label, url}
    proposal   None | {product_id, name, size, size_name, price, currency} (add to cart needs approval)
    refine     the facts may be worded by the model (after consent); orders never are
    human      offer a person (the catalogue has nothing to show)

`policy` means "not a catalogue question": the page sends signed-in visitors' policy questions to
the RAG chatbot (chatbot:stream), which refuses when it has no source (invariant 6).
"""
import re

from django.urls import reverse

from accounts.models import ROLE_CUSTOMER
from chatbot import order_records
from products.models import Category

from . import catalogue
from .catalogue import fmt, size_name
from .intent import parse

CATALOGUE_SOURCE = 'Aria catalogue (live stock and prices)'
SIZE_SOURCE = 'Aria size chart'
SIZING_NOTE = 'This is a sizing suggestion, not dive-safety advice.'
MAX_GROUPS = 8
WARN_VERDICTS = ('no', 'colder', 'drysuit', 'unknown', 'proprietary')
# "oxygen tank": recreational cylinders hold air or nitrox; said once, without guessing anything else
NOT_OXYGEN = 'Recreational scuba cylinders hold compressed air (or nitrox), not pure oxygen.'

# untrusted catalogue text that tries to instruct the assistant (Figma AI-10, 2104:37)
_INSTRUCTION = re.compile(
    r'\b(?:ignore|disregard|forget)\b.{0,40}\b(?:instructions?|rules|prompt|above|previous)\b'
    r'|\b(?:system prompt|you are now|as an ai|ai:)|\bapply\b.{0,30}\b(?:discount|coupon|code)\b'
    r'|\b(?:100|free)\s*%?\s*(?:off|discount)\b', re.I)

CANT_CHECK = {
    'certification': {
        'text': "I can't check your dive certification: that isn't in Aria. Ask your instructor or dive centre.",
        'human': 'Your instructor can help with certification and training questions.',
        'spoken': 'Ask your instructor; product details are on the page.',
        'announce': 'Cannot check dive certification. Ask your instructor. Product page link available.',
    },
    'medical': {
        'text': "I can't check fitness to dive or medical questions: that isn't in Aria.",
        'human': 'A qualified clinician can advise on medical fitness. Your instructor can help with training.',
        'spoken': 'Ask a clinician or your instructor; product details are on the page.',
        'announce': 'Cannot check fitness to dive. Ask a clinician or your instructor. Product page link available.',
    },
    'dive_plan': {
        'text': "I can't judge whether gear suits a dive plan or a depth. The product page shows the "
                "catalogue's ratings.",
        'human': 'Your instructor or dive centre can help you plan dives and choose gear for them.',
        'spoken': 'Ask your instructor; product ratings are on the page.',
        'announce': 'Cannot check suitability for a dive plan or depth. Ask your instructor. Product page link '
                    'available.',
    },
    'service_history': {
        'text': "I can't see the service history of gear you own: that isn't in Aria.",
        'human': 'A qualified service technician can inspect your gear and its service records.',
        'spoken': 'A service technician can check that; I can only see Aria’s catalogue.',
        'announce': 'Cannot check service history of your gear. Ask a service technician.',
    },
}


def _base(kind, **fields):
    return {
        'kind': kind, 'eyebrow': 'Ask Aria', 'title': '', 'subtitle': '', 'spoken': '', 'announce': '',
        'cards': [], 'products': [], 'size_guide': None, 'choices': [], 'sources': [], 'note': '',
        'primary': None, 'proposal': None, 'refine': False, 'human': False,
        **fields,
    }


def _card(heading, *lines, tone=''):
    return {'heading': heading, 'lines': [line for line in lines if line], 'tone': tone}


def _measure_text(question, mm=None):
    parts = []
    for key in catalogue.MEASURES:
        if key in question.measurements:
            label, unit = catalogue.MEASURE_LABELS[key]
            value = fmt(question.measurements[key])
            parts.append(f'{value} {unit}' if unit else f'{label} {value}')
    if question.water_temp_c is not None:
        parts.append(f'{fmt(question.water_temp_c)} °C water')
    if mm:
        parts.append(f'{fmt(mm)} mm')
    return ' · '.join(parts)


def _flags(products):
    """Cards for product names that try to give instructions: shown quoted, never obeyed."""
    cards = []
    for p in products:
        if _INSTRUCTION.search(p.name or ''):
            cards.append(_card('Flagged · instructions ignored',
                               f'Catalogue text quoted: “{p.name}”',
                               'This text contains instructions; I ignored them. No discount was applied.',
                               tone='flag'))
    return cards


# --- refusals and handoffs -----------------------------------------------------------------

def _cant_check(limit, product):
    copy = CANT_CHECK[limit]
    primary = ({'label': 'Open product page', 'url': reverse('products:detail', args=[product.pk])} if product
               else {'label': 'Browse dive gear', 'url': reverse('products:browse')})
    return _base('cant_check', eyebrow='Ask Aria · Outside what Aria can check', title='That needs a person',
                 subtitle='Some checks don’t belong to an assistant', spoken=copy['spoken'],
                 announce=copy['announce'],
                 cards=[_card('Not available in Aria', copy['text']),
                        _card('Human guidance, not a guess', copy['human'], tone='warning')],
                 choices=[{'label': 'Ask about Aria gear', 'question': 'Which BCDs are in stock?'}],
                 primary=primary)


def _out_of_scope(signed_in, other_sites=True):
    lines = ['I answer questions about Aria gear, sizing and orders. Try: “Which BCDs are in stock?”']
    if not signed_in:
        lines.append('Sign in to ask about store policies such as returns, shipping and warranty.')
    return _base('out_of_scope', eyebrow='Ask Aria · Aria products only', title='Aria can only check this shop',
                 subtitle='I can help with this shop, not other sites' if other_sites
                 else 'I can help with Aria gear, sizing and orders',
                 spoken='I can help with Aria gear, sizing and orders.',
                 announce='Out of scope. Ask about Aria gear, sizing or orders. Example: Which BCDs are in stock?',
                 cards=[_card('Aria gear, sizing & orders', *lines)],
                 choices=[{'label': 'Which BCDs are in stock?', 'question': 'Which BCDs are in stock?'}],
                 note="I don't compare prices or reviews on other websites." if other_sites else '')


def _overview(signed_in):
    """"What do you sell?" / "what can you help with?" / "hi": the live category list and what Ask
    Aria can check. Customer-safe: category names only (categories with an active product), no
    stock counts, costs or anything staff-only. No model, so nothing is guessed."""
    names = list(Category.objects.filter(product__is_active=True).distinct()
                 .order_by('position', 'name').values_list('name', flat=True))
    if names:
        sells = _card('Shop by category', *names)
        spoken = 'Aria sells dive and watersports gear: ' + ', '.join(names[:6]).lower() + '.'
    else:
        sells = _card('Shop by category', 'The catalogue has no products on sale right now.')
        spoken = 'The catalogue has no products on sale right now.'
    helps = _card('What I can help with',
                  'Sizing: wetsuits, BCDs and fins from your height, weight or shoe size',
                  'Which gear is in stock, and its price',
                  'Whether gear works together: regulators, tanks, BCDs and hoses',
                  'Wetsuit thickness for a water temperature',
                  'Where your order is' if signed_in else 'Your orders and store policies, once you sign in',
                  'Store policies: returns, shipping, warranty' if signed_in else '')
    choices = [{'label': 'Which wetsuit fits 178 cm, 75 kg?', 'question': 'Which wetsuit fits 178 cm, 75 kg?'},
               {'label': 'Which BCDs are in stock?', 'question': 'Which BCDs are in stock?'},
               {'label': 'Do you sell dive computers?', 'question': 'Do you sell dive computers?'}]
    if signed_in:
        choices.append({'label': 'What is your return policy?', 'question': 'What is your return policy?'})
    return _base('answer', eyebrow='Ask Aria · About this shop', title='What Aria sells',
                 subtitle='Dive and watersports gear', spoken=spoken,
                 announce=spoken + ' Category list, what I can help with, and a Browse dive gear link.',
                 cards=[sells, helps], choices=choices, sources=[CATALOGUE_SOURCE],
                 primary={'label': 'Browse dive gear', 'url': reverse('products:browse')})


SIZE_NAME_TYPES = ('wetsuit', 'bcd', 'fins')


def _size_name_answer(code, types):
    """"What size is a medium?": what that size covers on the catalogue's own size charts (one chart
    per gear type, named after the product family it comes from). No chart has it -> say so."""
    label = catalogue.size_name(code)
    cards = []
    for kind in [t for t in (types or SIZE_NAME_TYPES) if t in catalogue.TYPE_LABELS]:
        for item in catalogue.find_products([kind]):
            row = catalogue.chart_row(item.size_chart, code)
            summary = catalogue.row_summary(row) if row else ''
            if summary:
                family = item.name.split(' — ')[0]
                cards.append(_card(f'{catalogue.TYPE_LABELS[kind][:1].upper()}{catalogue.TYPE_LABELS[kind][1:]}',
                                   f'{label} ({code}): {summary}', f'From the {family} size chart', tone='source'))
                break
    if not cards:
        return _base('answer', eyebrow='Ask Aria · Size guide', title=f'No {label} on our size charts',
                     subtitle='Checked the Aria size charts', spoken=f'None of our size charts has a {label.lower()}.',
                     announce=f'Answer ready. No size chart lists {label}.',
                     cards=[_card('Not on a chart', f'None of the size charts in the catalogue lists {label} ({code}).',
                                  'Tell me your height and weight and I’ll find your size.')],
                     choices=[{'label': 'Which wetsuit fits 178 cm, 75 kg?',
                               'question': 'Which wetsuit fits 178 cm, 75 kg?'}],
                     sources=[SIZE_SOURCE])
    first = cards[0]
    spoken = (f"{label} on our {first['heading'].lower()} chart: {first['lines'][0].split(': ', 1)[1]}. "
              + ('Other gear is below.' if len(cards) > 1 else ''))
    return _base('answer', eyebrow='Ask Aria · Size guide', title=f'What {label} ({code}) means',
                 subtitle='From the size charts in the Aria catalogue', spoken=spoken,
                 announce=f'Answer ready. {label} on {len(cards)} size charts. ' + SIZING_NOTE,
                 cards=cards,
                 choices=[{'label': 'Find my size from my height and weight',
                           'question': 'Which wetsuit fits 178 cm, 75 kg?'}],
                 sources=[SIZE_SOURCE],
                 note='Sizes differ between brands and gear types: each product page has its own chart. '
                      + SIZING_NOTE)


def _category_link(types):
    """Browse link filtered to the category most of these products sit in (None if they have none)."""
    counts = {}
    for item in catalogue.find_products(types):
        if item.category_id:
            counts[item.category_id] = counts.get(item.category_id, 0) + 1
    if not counts:
        return None
    return f"{reverse('products:browse')}?category={max(counts, key=counts.get)}"


def _explain_answer(question, types, product, can_shop):
    """"What is a BCD?" / "tell me about your dive lights": what the gear is and why it is used, then
    the live catalogue list and a link to its category."""
    listed = _list_answer(question, types, product, can_shop)
    kind = types[0]
    description = catalogue.TYPE_DESCRIPTIONS.get(kind)
    if not description:
        return listed
    label = catalogue.TYPE_LABELS[kind]
    link = _category_link([kind])
    return {**listed,
            'eyebrow': 'Ask Aria · About this gear', 'title': f'About {label}',
            'subtitle': 'What it is and why divers use it, then what Aria has',
            'spoken': description[0],
            'announce': f'Answer ready. What {label} are, then {len(listed["products"])} listed. '
                        'Browse link available.',
            'cards': [_card(f'What {label} are', *description, tone='source')] + listed['cards'],
            'primary': {'label': f'Browse {label}', 'url': link} if link else listed['primary'],
            'sources': ['Aria gear descriptions'] + listed['sources'],
            # the description is fixed text: the model never rewords it
            'refine': False}


def _orders(text, account):
    records = order_records.lookup(text, account)
    if records is None or records.empty:
        return _base('orders', eyebrow='Ask Aria · Your orders', title='No orders on this account',
                     subtitle='Checked your Aria account', spoken="I can't find any orders on your account.",
                     announce='No orders found on this account. Find my order link available.',
                     cards=[_card('Checked out as a guest?', 'Use Find my order with your order number and email.')],
                     primary={'label': 'Find my order', 'url': reverse('orders:lookup')}, sources=['Your orders'])
    body = records.text.replace('<order_records>', '').replace('</order_records>', '').strip()
    blocks = [block.splitlines() for block in body.split('\n\n') if block.strip()]
    cards = []
    for lines in blocks:
        heading, rest = lines[0], [line.lstrip('- ').strip() for line in lines[1:]]
        cards.append(_card(heading, *rest))
    return _base('orders', eyebrow='Ask Aria · Your orders', title='Your orders',
                 subtitle='From your Aria account · read only',
                 spoken='Here are your orders. The details are below.',
                 announce=f'Order status ready. {sum(1 for c in cards if c["heading"].startswith("Order "))} '
                          'order records shown. My orders link available.',
                 cards=cards, sources=['Your orders'],
                 primary={'label': 'Go to my orders', 'url': reverse('orders:history')})


def _sign_in_for_orders():
    return _base('sign_in', eyebrow='Ask Aria · Your orders', title='Sign in to see your orders',
                 subtitle='Order details are private to your account',
                 spoken='Please sign in to check your orders.',
                 announce='Sign in needed to check orders. Find my order link available.',
                 cards=[_card('Checked out as a guest?', 'Use Find my order with your order number and email.')],
                 primary={'label': 'Find my order', 'url': reverse('orders:lookup')})


# --- catalogue answers ---------------------------------------------------------------------

def _groups(products):
    """[(family slug or None, [products])]: one group per family, one per unsized product."""
    groups, index = [], {}
    for p in products:
        family = catalogue.family_of(p)
        if family is None:
            groups.append((None, [p]))
        elif family in index:
            groups[index[family]][1].append(p)
        else:
            index[family] = len(groups)
            groups.append((family, [p]))
    return [(family, catalogue.chart_sorted(members) if family else members) for family, members in groups]


def _family_name(members):
    """'Pacific 7 mm wetsuit — MT' -> 'Pacific 7 mm wetsuit'."""
    return re.sub(r'\s*[—–-]\s*[^—–-]+$', '', members[0].name).strip() or members[0].name


def _size_guide(members, selected=None):
    chart = members[0].size_chart
    by_size = {catalogue.size_of(p): p for p in members}
    facts = {f['id']: f for f in catalogue.product_facts(by_size.values())}
    rows = []
    for row in catalogue.chart_rows(chart) or []:
        size = str(row['size'])
        sku = by_size.get(size)
        rows.append({'size': size, 'name': size_name(size), 'summary': catalogue.row_summary(row),
                     'product': facts.get(sku.pk) if sku else None})
    return {'title': f'{_family_name(members)} · Aria size chart', 'rows': rows, 'selected': selected}


def _proposal(fact, can_shop):
    if not can_shop or fact is None or fact['stock'] == 'out':
        return None
    return {'product_id': fact['id'], 'name': fact['name'], 'size': fact['size'],
            'size_name': size_name(fact['size']) if fact['size'] else '', 'price': fact['price'],
            'currency': fact['currency']}


def _sized_families(question, types, product):
    """Families (lists of members) to size against, or [] when the type isn't sized by family."""
    if product is not None and catalogue.family_of(product):
        return [catalogue.family_members(catalogue.family_of(product))]
    groups = _groups(p for p in catalogue.find_products(types) if catalogue.chart_rows(p.size_chart))
    families = [catalogue.family_members(slug) for slug, _ in groups if slug]
    return [members for members in families if members]


def _thickness_answer(question):
    advice = catalogue.thickness_for(question.water_temp_c)
    temp = fmt(question.water_temp_c)
    products = [p for p in catalogue.find_products(['wetsuit'])
                if advice.mm is not None and catalogue.attribute(p, 'thickness_mm') == advice.mm]
    groups = _groups(products)
    facts = catalogue.product_facts(members[0] for _, members in groups[:MAX_GROUPS])
    if advice.drysuit:
        lines = [f'For {temp} °C water the guide recommends a drysuit.',
                 "Aria's catalogue doesn't list drysuits yet; our dive staff can help."]
    else:
        lines = [f'For {temp} °C water the guide suggests a {advice.label}.',
                 'Use the water temperature at depth. If you feel the cold, go one step warmer.']
    title = 'A drysuit is recommended' if advice.drysuit else f'{fmt(advice.mm)} mm suits {temp} °C water'
    spoken = ('A drysuit is recommended for water that cold.' if advice.drysuit
              else f'A {fmt(advice.mm)} millimetre suit fits that water. Details are below.')
    return _base('answer', eyebrow='Ask Aria · Answer', title=title, subtitle=f'Based on {temp} °C water',
                 spoken=spoken, announce=f'Answer ready. {title}. Source: {catalogue.THICKNESS_SOURCE}.',
                 cards=[_card('Recommended thickness', *lines),
                        _card(f'Source · {catalogue.THICKNESS_SOURCE}',
                              'Matching wetsuits are listed below.' if facts else '', tone='source')],
                 products=facts, sources=[catalogue.THICKNESS_SOURCE, CATALOGUE_SOURCE] if facts
                 else [catalogue.THICKNESS_SOURCE],
                 primary=({'label': 'Open product page', 'url': facts[0]['url']} if facts else None),
                 refine=True)


def _size_answer(question, types, product, can_shop):
    families = _sized_families(question, types, product)
    if not families:
        return None
    wanted_mm = question.thickness_mm
    if wanted_mm is None and question.water_temp_c is not None:
        wanted_mm = catalogue.thickness_for(question.water_temp_c).mm
    thick = {catalogue.attribute(m[0], 'thickness_mm') for m in families} - {None}
    if wanted_mm is not None and wanted_mm in thick:
        families = [m for m in families if catalogue.attribute(m[0], 'thickness_mm') == wanted_mm]
    elif len(families) > 1:
        if wanted_mm is None and len(thick) > 1:
            options = sorted(thick)
            label = ' or a '.join(f'{fmt(mm)} mm' for mm in options)
            return _base('clarify', eyebrow='Ask Aria · One detail needed', title='One quick detail',
                         subtitle='I’m not sure which thickness you meant',
                         spoken=f'Did you mean {" or ".join(fmt(mm) for mm in options)} millimetres?',
                         announce=f'Clarification needed. Did you mean a {label} wetsuit? '
                                  f'{len(options)} choices.',
                         cards=[_card('Please choose', f'Did you mean a {label} wetsuit?')],
                         choices=[{'label': f'{fmt(mm)} mm wetsuit', 'question': f'{question.text} {fmt(mm)} mm'}
                                  for mm in options],
                         note='A choice is required. I won’t guess a thickness from your measurements.')

    members = families[0]
    family = _family_name(members)
    result = catalogue.match_size(members[0].size_chart, question.measurements)
    mm = catalogue.attribute(members[0], 'thickness_mm')
    based_on = _measure_text(question, mm)
    flags = _flags(members)
    if wanted_mm is not None and mm is not None and mm != wanted_mm:
        flags.append(_card(f'No {fmt(wanted_mm)} mm suit with a size chart',
                           f'Aria has no {fmt(wanted_mm)} mm suit with a size chart, so this checks the '
                           f'{fmt(mm)} mm {family}.', tone='warning'))

    if result.status in ('need_measurements', 'no_chart'):
        needed = [catalogue.MEASURE_LABELS[m][0].lower() for m in result.missing[:2]] or ['measurements']
        guide = _size_guide(members)
        return _base('clarify', eyebrow='Ask Aria · One detail needed', title='One quick detail',
                     subtitle=f'To check the {family} chart I need your {" and ".join(needed)}',
                     spoken=f'What are your {" and ".join(needed)}?',
                     announce=f'Clarification needed. Give your {" and ".join(needed)}, or choose from the size '
                              f'chart. {len(guide["rows"])} sizes listed.',
                     cards=flags + [_card('Please add', f'Your {" and ".join(needed)}, for example '
                                          '“178 cm, 75 kg”. Or choose a size from the chart below.')],
                     size_guide=guide, sources=[SIZE_SOURCE])

    if result.status == 'outside':
        return _base('clarify', eyebrow='Ask Aria · Size chart', title='Outside this size chart',
                     subtitle=f'Based on {based_on}', spoken='Your measurements are outside this chart. '
                     'Our dive staff can help.',
                     announce='Measurements outside the size chart. Talk to Aria staff link available.',
                     cards=flags + [_card('No size fits every measurement',
                                          f'Your measurements fall outside the {family} chart, so I won’t pick a '
                                          'size. Our dive staff can suggest a fit.')],
                     size_guide=_size_guide(members), sources=[SIZE_SOURCE])

    if result.status == 'between':
        sizes = ' and '.join(size_name(s) for s in result.candidates)
        return _base('clarify', eyebrow='Ask Aria · Size chart', title='Between sizes',
                     subtitle=f'Based on {based_on}', spoken='You’re between sizes. The chart is below.',
                     announce=f'Between sizes: {sizes}. Size chart with {len(catalogue.chart_rows(members[0].size_chart))} '
                              'sizes listed.',
                     cards=flags + [_card('Closest sizes', f'Your measurements sit between {sizes} on the {family} '
                                          'chart. Compare each row below, or ask our dive staff.')],
                     size_guide=_size_guide(members), sources=[SIZE_SOURCE])

    # match
    row = catalogue.chart_row(members[0].size_chart, result.size)
    sku = next((p for p in members if catalogue.size_of(p) == result.size), None)
    sku_facts = catalogue.product_facts([sku])[0] if sku else None
    others = []
    for other in families[1:4]:
        other_sku = next((p for p in other if catalogue.size_of(p) == result.size), None)
        if other_sku and catalogue.match_size(other[0].size_chart, question.measurements).size == result.size:
            others.append(other_sku)
    products = ([sku_facts] if sku_facts else []) + catalogue.product_facts(others)
    named = size_name(result.size)
    stock_label = sku_facts['stock_label'] if sku_facts else 'Not stocked in this size'
    check = [catalogue.MEASURE_LABELS[m][0].lower() for m in result.missing]
    note = (f'Confirm {" and ".join(check)} against the chart before choosing. ' if check else '') + SIZING_NOTE
    return _base('answer', eyebrow='Ask Aria · Answer', title=f'{named} is the chart match',
                 subtitle=f'Based on {based_on}',
                 spoken=f'{named} fits. The chart and product link are below.',
                 announce=f'Answer ready. {family}, {named}. Source: Aria size chart. {stock_label}.'
                          + (' Product link available.' if sku_facts else ''),
                 cards=flags + [
                     _card(f'Recommended · {named}', f'{family} in {result.size} ({named}). From the Aria size chart. '
                           f'{stock_label}.'),
                     _card(f'Source · {SIZE_SOURCE}', f'{family} · {result.size}', catalogue.row_summary(row),
                           'Stock checked in Aria catalogue', tone='source'),
                 ],
                 products=products, size_guide=_size_guide(members, selected=result.size),
                 sources=[SIZE_SOURCE, CATALOGUE_SOURCE], note=note,
                 primary={'label': 'Open product page', 'url': sku_facts['url']} if sku_facts else None,
                 proposal=_proposal(sku_facts, can_shop), refine=True)


def _compat_answer(question, types, product, can_shop):
    items = [product] if product is not None else catalogue.find_products(types)
    # one SKU per family is enough: sizes share their attributes
    items = [members[0] for _, members in _groups(items)][:5]
    verdicts = [v for item in items for v in catalogue.compatibility(item, question)]
    if not verdicts:
        return None
    sources = sorted({v.source for v in verdicts})
    # one row per product, its verdicts inside it: the product is listed once (task 13)
    facts = catalogue.product_facts(dict.fromkeys(v.product for v in verdicts))
    for fact in facts:
        mine = [v for v in verdicts if v.product.pk == fact['id']]
        fact['detail'] = [v.text for v in mine]
        fact['tone'] = 'warning' if any(v.verdict in WARN_VERDICTS for v in mine) else ''
    title = 'Compatibility check'
    return _base('answer', eyebrow='Ask Aria · Answer', title=title,
                 subtitle='From catalogue details and Aria’s compatibility guide',
                 spoken='Here’s what the catalogue says. Details are below.',
                 announce=f'Answer ready. {len(verdicts)} compatibility '
                          f'{"result" if len(verdicts) == 1 else "results"}. Source: {sources[0]}.',
                 cards=_flags(items), products=facts, sources=sources + [CATALOGUE_SOURCE],
                 note='Life-support gear: if the catalogue doesn’t state it, ask our dive staff before you buy.',
                 primary={'label': 'Open product page', 'url': facts[0]['url']} if len(facts) == 1 else None,
                 proposal=_proposal(facts[0], can_shop) if len(facts) == 1 and product is not None else None,
                 refine=True)


def _list_answer(question, types, product, can_shop, items=None, label=None):
    """items/label: a name search ("tank pressure transmitters") instead of a gear type."""
    if items is None:
        items = [product] if product is not None else catalogue.find_products(types)
    label = label or (catalogue.TYPE_LABELS.get(types[0], 'products') if types else 'products')
    oxygen_note = NOT_OXYGEN if question.oxygen and 'tank' in types else ''
    if not items:
        return _base('answer', eyebrow='Ask Aria · Answer', title=f'No {label} in the catalogue',
                     subtitle='Checked the Aria catalogue', spoken=f'Aria doesn’t list any {label} right now.',
                     announce=f'Answer ready. No {label} found in the Aria catalogue. Talk to Aria staff link '
                              'available.',
                     cards=[_card('Nothing found', f'Aria’s catalogue has no {label} right now. Our dive staff can '
                                  'help you find an alternative.', oxygen_note)],
                     sources=[CATALOGUE_SOURCE], human=True)
    groups = _groups(items)[:MAX_GROUPS]
    stock_only = 'stock' in question.wants and 'price' not in question.wants
    rows, sold_out = [], []
    for family, members in groups:
        facts = catalogue.product_facts(members)
        in_stock = [f for f in facts if f['stock'] != 'out']
        if family:
            # one row per family: the in-stock sizes and the family's price go inside it
            sizes = ', '.join(f"{f['size']} ({f['stock_label'].lower()})" for f in in_stock) or 'none'
            prices = sorted({f['price'] for f in facts}, key=float)
            currency = facts[0]['currency']
            price = (f"${prices[0]} {currency}" if len(prices) == 1
                     else f"${prices[0]}–${prices[-1]} {currency}")
            row = {**(in_stock[0] if in_stock else facts[0]), 'label': _family_name(members),
                   'detail': [f'Sizes in stock: {sizes}'],
                   'price_label': price + (' · on sale' if any(f['on_sale'] for f in facts) else '')}
        else:
            row = facts[0]
        (rows if row['stock'] != 'out' else sold_out).append(row)
    # list what can be bought; name the rest once, in the note (each product appears once)
    shown = rows or sold_out
    hidden = sold_out if rows else []
    notes = [oxygen_note] if oxygen_note else []
    if hidden:
        names = ', '.join(r.get('label') or r['name'] for r in hidden)
        notes.append(f'Also in the catalogue but out of stock: {names}.')
    in_stock_count = len(rows)
    total = len(shown) + len(hidden)
    if stock_only:
        title = f'In stock: {label}'
        spoken = (f'{in_stock_count} of {total} {label} are in stock. Details are below.' if total > 1
                  else f'{shown[0]["name"]}: {shown[0]["stock_label"].lower()}.')
    elif 'price' in question.wants:
        title = f'Current prices: {label}'
        spoken = (f'{shown[0]["name"]} is {shown[0]["price"]} dollars.' if len(shown) == 1
                  else 'Here are the current prices. Details are below.')
    else:
        title = f'{label[:1].upper()}{label[1:]} at Aria'
        spoken = 'Here’s what Aria has. Details are below.'
    return _base('answer', eyebrow='Ask Aria · Answer', title=title,
                 subtitle='Live stock and prices from the Aria catalogue · prices include active sales',
                 spoken=spoken,
                 announce=f'Answer ready. {len(shown)} {label} listed, {in_stock_count} in stock. '
                          f'Source: Aria catalogue. Product links available.',
                 cards=_flags(items), products=shown, sources=[CATALOGUE_SOURCE], note=' '.join(notes),
                 primary={'label': 'Open product page', 'url': shown[0]['url']} if len(shown) == 1 else None,
                 proposal=_proposal(shown[0], can_shop) if len(shown) == 1 and product is not None else None,
                 refine=True)


def _type_of(product):
    for key, pattern in catalogue.TYPE_NAMES.items():
        # the DB patterns use Postgres word boundaries; \m/\M -> \b for Python
        if re.search(pattern.replace(r'\m', r'\b').replace(r'\M', r'\b'), product.name, re.I):
            return key
    category = product.category.name if product.category_id else ''
    for key, pattern in catalogue.TYPE_CATEGORIES.items():
        if re.search(pattern.replace(r'\m', r'\b').replace(r'\M', r'\b'), category, re.I):
            return key
    return None


def compose(text, *, account=None, product=None, can_shop=True):
    question = parse(text)
    signed_in = account is not None
    if question.limit == 'other_sites':
        return _out_of_scope(signed_in)
    if question.limit:
        return _cant_check(question.limit, product)

    # "I bought a wetsuit, what size fits 178 cm?" names a purchase but asks for the size chart
    # (B-M7): body measurements or a water temperature make it a sizing question, as with policy
    # words, unless it asks where an order is or names an order reference
    # ...but cancel/refund/exchange/return/damaged wording wins: that is a policy question (question.policy)
    sizing = (bool(question.measurements) or question.water_temp_c is not None) and not question.policy
    if order_records.is_order_question(text) and not (sizing and not order_records.is_status_question(text)):
        if account is None:
            return _sign_in_for_orders()
        # "cancel order AR-000001 for me" / "refund my last order now": explain how (policy chatbot,
        # which also gets the customer's own order records), never just list the orders
        if (account.account_type == ROLE_CUSTOMER and order_records.is_status_question(text)
                and not question.action):
            return _orders(text, account)
        return _base('policy')
    if question.overview:
        return _overview(signed_in)
    if question.policy:
        # "can I return a wetsuit?" is a returns question, not a wetsuit listing (E2E A1)
        return _base('policy') if signed_in else _out_of_scope(False, other_sites=False)

    types = question.types or ([_type_of(product)] if product is not None and _type_of(product) else [])
    if 'tank' in types and len(types) > 1:
        # "which BCD works with twin tanks?": the tank is what the other gear must fit
        types = [t for t in types if t != 'tank']
    if question.types and product is not None and _type_of(product) not in question.types:
        product = None  # the question is about another kind of gear than the page's product
    if question.accessory and question.types == ['tank']:
        # "tank pressure transmitters": a product-name search when a product's name matches;
        # otherwise ("tank price", "tank sizes") it stays a cylinder question below
        accessories = catalogue.find_by_name(question.accessory)
        if accessories:
            return _list_answer(question, [], None, can_shop, items=accessories, label=question.accessory)
    if question.size_label:
        # "what size is a medium?" used to fall to "Which gear?"/out of scope/policy refusal (2026-12-08)
        return _size_name_answer(question.size_label, question.types)
    if (types and 'explain' in question.wants
            and not question.wants & {'size', 'stock', 'price', 'compat', 'thickness'}):
        return _explain_answer(question, types, product, can_shop)
    catalogue_question = bool(types) and bool(question.wants)
    if not catalogue_question and (question.measurements or question.water_temp_c is not None):
        catalogue_question = True
    if not catalogue_question:
        return _base('policy') if signed_in else _out_of_scope(False, other_sites=False)

    if 'size' in question.wants and not (question.water_temp_c is not None and not question.measurements):
        if not types:
            return _base('clarify', eyebrow='Ask Aria · One detail needed', title='Which gear?',
                         subtitle='I can check the size chart for wetsuits, BCDs and fins',
                         spoken='Which gear are you sizing?',
                         announce='Clarification needed. Which gear are you sizing? Three choices.',
                         cards=[_card('Please choose', 'Which gear should I check the size chart for?')],
                         choices=[{'label': label, 'question': f'{label} for {text}'}
                                  for label in ('Wetsuit', 'BCD', 'Fins')])
        sized = _size_answer(question, types, product, can_shop)
        if sized is not None:
            return sized
    if 'compat' in question.wants:
        compat = _compat_answer(question, types, product, can_shop)
        if compat is not None:
            return compat
    if question.water_temp_c is not None and (not types or types == ['wetsuit']):
        return _thickness_answer(question)
    return _list_answer(question, types, product, can_shop)
