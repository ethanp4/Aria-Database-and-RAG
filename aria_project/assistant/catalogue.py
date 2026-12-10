"""Read-only catalogue tools for the Ask Aria shopping assistant.

Every number the assistant shows (size, measurement range, stock, price) comes from these
functions, never from a language model. Nothing here writes: no save/create/update/delete, no
cart changes, no locks (invariant 5; assistant/tests/test_views.py checks the source).

Sized products convention (ruling R8; seed data in Task 9 must follow it)
-----------------------------------------------------------------------
- Each size is its own Product (its own SKU and stock), e.g. "Pacific 7 mm wetsuit — MT".
- attributes['family']: the same slug on every size of one product line, e.g. 'pacific-7mm-wetsuit'.
- attributes['size']:   this SKU's size label; equals the 'size' of one size_chart row, e.g. 'MT'.
- size_chart: every SKU of a family carries the same chart, a list of rows with the same keys:
  'size' plus measurement columns named with their unit, matched against the shopper's numbers:
      height_cm, weight_kg, chest_cm, waist_cm, torso_cm   body measurements
      eu, us                                               shoe / boot sizes (fins)
  Cells are ranges "175-183" (hyphen or en dash) or single numbers. Other columns are shown on
  the product page but never matched.
- Optional attributes read by the compatibility rules (gear-compatibility.md and the wetsuit guide):
      thickness_mm      wetsuits, e.g. 7
      connection        regulator first stages: 'DIN' or 'yoke'
      inflator_fitting  BCDs and inflator hoses: 'standard' or 'proprietary'
      tank_mount        BCDs: 'single' or 'twin'
  A missing attribute is answered with "the catalogue doesn't say", never a guess.
"""
import math
import re
from dataclasses import dataclass

from django.db.models import Q
from django.urls import reverse

from orders.pricing import current_prices
from products.models import Product

# product type -> Postgres regex on Product.name (\m \M are word boundaries). The question side
# is intent.TYPES. "regulator hose" is a hose, and "Lightweight ..." is not a light.
TYPE_NAMES = {
    'wetsuit': r'wetsuit',
    'bcd': r'\mbcd\M|buoyancy compensator',
    'regulator': r'regulator(?!\s+hose)|first stage|second stage|alternate air',
    'fins': r'\mfins\M',
    'mask': r'\mmask\M',
    'snorkel': r'snorkel',
    'computer': r'computer',
    'boots': r'\mboots\M',
    'gloves': r'\mgloves\M',
    'hood': r'\mhood\M',
    'light': r'\mtorch\M|\mdive light\M',
    'gauge': r'\mgauge\M',
    'compass': r'\mcompass\M',
    'smb': r'marker buoy',
    'cutter': r'\mknife\M|\mcutter\M',
    'hose': r'\mhose\M',
}
# types recognised by their category instead of their name: a scuba cylinder is whatever sits in a
# tanks/cylinders category, so tank accessories ("Tank banger", "Tank strap") never count as one
TYPE_CATEGORIES = {
    'tank': r'\m(?:tanks?|cylinders?)\M',
}
TYPE_LABELS = {
    'wetsuit': 'wetsuits', 'bcd': 'BCDs', 'regulator': 'regulators', 'fins': 'fins', 'mask': 'masks',
    'snorkel': 'snorkels', 'computer': 'dive computers', 'boots': 'boots', 'gloves': 'gloves',
    'hood': 'hoods', 'light': 'dive lights', 'gauge': 'gauges', 'compass': 'compasses',
    'smb': 'surface marker buoys', 'cutter': 'knives and cutters', 'hose': 'hoses',
    'tank': 'scuba cylinders (tanks)',
}
# "what is a BCD?" / "tell me about your dive lights": what the gear is and why divers use it, then the
# catalogue list. General product descriptions only: no dive-safety, medical or training advice.
TYPE_DESCRIPTIONS = {
    'wetsuit': ('A wetsuit is a neoprene suit that keeps you warm in the water: a thin layer of water '
                'trapped inside warms up against your body.',
                'Thicker neoprene (5–7 mm) is for colder water, thinner (3 mm or a shorty) for warm water.'),
    'bcd': ('A BCD (buoyancy compensator device) is the jacket or wing that holds your tank and has an air '
            'bladder you inflate or vent.',
            'Divers use it to float at the surface and to stay neutrally buoyant underwater.'),
    'regulator': ('A regulator turns the high-pressure air in your tank into air you can breathe.',
                  'The first stage attaches to the tank valve (DIN or yoke); the second stage is the mouthpiece. '
                  'An octopus is a spare second stage for a buddy.'),
    'fins': ('Fins turn your leg kicks into thrust so you can move through the water with less effort.',
             'Full-foot fins are worn barefoot; open-heel fins strap over dive boots.'),
    'mask': ('A dive mask puts an air space in front of your eyes so you can see clearly underwater.',
             'It covers your nose too, so you can equalise the pressure inside it.'),
    'snorkel': ('A snorkel is a breathing tube that lets you breathe at the surface with your face in the water.',
                'Divers use it on the surface to save tank air; snorkellers use it on its own.'),
    'computer': ('A dive computer tracks your depth and dive time and shows how long you can stay at your depth.',
                 'It is worn on the wrist or on a console and keeps a log of each dive.'),
    'boots': ('Dive boots are neoprene boots that keep your feet warm and protect them on rocks, boat decks '
              'and beaches.', 'They are worn with open-heel fins.'),
    'gloves': ('Dive gloves keep your hands warm and protect them from cuts and scrapes.',
               'Thicker gloves are for colder water.'),
    'hood': ('A neoprene hood keeps your head and neck warm, where a lot of body heat is lost in cold water.',
             'It is usually worn with a 5–7 mm wetsuit.'),
    'light': ('A dive light (torch) is a waterproof flashlight made for diving.',
              'Water absorbs colour and light quickly, so divers use one to see true colours, look into cracks '
              'and wrecks, signal a buddy, and on night dives.'),
    'gauge': ('A gauge shows the air pressure left in your tank (an SPG), and sometimes your depth.',
              'It connects to the regulator’s first stage by a high-pressure hose.'),
    'compass': ('A dive compass helps you navigate underwater, where landmarks are hard to see.',
                'It is worn on the wrist or mounted on a console.'),
    'smb': ('A surface marker buoy (SMB) is an inflatable tube you send up or hold at the surface.',
            'It shows boats and your dive boat where you are when you come up.'),
    'cutter': ('A dive knife or line cutter lets you cut yourself free of fishing line, rope or kelp.',
               'Most divers carry one on the BCD or a hose where it is easy to reach.'),
    'hose': ('Hoses connect the regulator’s first stage to the second stages, the gauge and the BCD inflator.',
             'Low-pressure hoses carry breathing air; high-pressure hoses go to the gauge.'),
    'tank': ('A scuba cylinder (tank) holds the compressed air or nitrox you breathe underwater.',
             'Cylinders come in different sizes and in aluminium or steel, with a DIN or yoke valve.'),
}
MAX_PRODUCTS = 60

MEASURES = ('height_cm', 'weight_kg', 'chest_cm', 'waist_cm', 'torso_cm', 'eu', 'us')
MEASURE_LABELS = {
    'height_cm': ('Height', 'cm'), 'weight_kg': ('Weight', 'kg'), 'chest_cm': ('Chest', 'cm'),
    'waist_cm': ('Waist', 'cm'), 'torso_cm': ('Torso', 'cm'), 'eu': ('EU size', ''), 'us': ('US size', ''),
}
SIZE_NAMES = {'XS': 'Extra small', 'S': 'Small', 'M': 'Medium', 'MT': 'Medium-Tall', 'L': 'Large',
              'LT': 'Large-Tall', 'XL': 'Extra large', 'XXL': 'Double extra large'}

_RANGE = re.compile(r'^\s*(\d+(?:\.\d+)?)\s*(?:[-–—]\s*(\d+(?:\.\d+)?))?\s*$')


def fmt(value):
    """178.0 -> '178', 74.8 -> '74.8'."""
    value = float(value)
    return str(int(value)) if value.is_integer() else f'{value:.1f}'


def size_name(size):
    return SIZE_NAMES.get(str(size).upper(), str(size))


def parse_range(cell):
    if isinstance(cell, bool) or cell is None:
        return None
    if isinstance(cell, (int, float)):
        return float(cell), float(cell)
    match = _RANGE.match(str(cell))
    if not match:
        return None
    low = float(match.group(1))
    high = float(match.group(2)) if match.group(2) else low
    return (low, high) if low <= high else (high, low)


# --- size charts -------------------------------------------------------------------------

@dataclass(frozen=True)
class SizeMatch:
    status: str             # 'match' | 'between' | 'outside' | 'need_measurements' | 'no_chart'
    size: str | None = None  # the matched size (match) or the closest one (between)
    candidates: tuple = ()  # sizes tied for best (between) or the closest sizes
    used: tuple = ()        # measurement columns compared
    missing: tuple = ()     # chart measurement columns the shopper didn't give


def chart_rows(chart):
    """The chart's rows when it is usable (a list of dicts that all have a size), else None."""
    if (not isinstance(chart, list) or not chart
            or not all(isinstance(row, dict) and row.get('size') not in (None, '') for row in chart)):
        return None
    return chart


def chart_columns(chart):
    """Measurement columns of a usable chart, in MEASURES order."""
    rows = chart_rows(chart) or []
    return tuple(m for m in MEASURES if any(parse_range(row.get(m)) for row in rows))


def match_size(chart, measurements):
    """Size chart row for the shopper's measurements (chart and measurement keys share units).

    A row matches when every given measurement the chart lists lies inside its range. Among
    matching rows the most central one wins (sum over measurements of the distance from the
    range midpoint, in half-widths), so 178 cm / 75 kg picks MT (175-183, 70-80) over M, which
    holds them only at its upper edges. A tie, or no row holding every measurement, is
    'between' sizes; a value beyond the whole chart is 'outside'. Never guesses.
    """
    rows = chart_rows(chart)
    if rows is None:
        return SizeMatch('no_chart')
    columns = chart_columns(rows)
    used = tuple(m for m in columns if m in measurements)
    missing = tuple(m for m in columns if m not in measurements)
    if not used:
        return SizeMatch('need_measurements', missing=missing)

    for m in used:
        ranges = [r for r in (parse_range(row.get(m)) for row in rows) if r]
        if measurements[m] < min(lo for lo, _ in ranges) or measurements[m] > max(hi for _, hi in ranges):
            return SizeMatch('outside', used=used, missing=missing)

    inside, outside = [], []
    for row in rows:
        centrality = distance = 0.0
        holds_all = True
        for m in used:
            span = parse_range(row.get(m))
            if span is None:
                holds_all = False
                distance += math.inf
                continue
            low, high = span
            half = max((high - low) / 2, 0.5)
            value = measurements[m]
            if low <= value <= high:
                centrality += abs(value - (low + high) / 2) / half
            else:
                holds_all = False
                distance += (low - value if value < low else value - high) / half
        (inside if holds_all else outside).append((centrality if holds_all else distance, str(row['size'])))

    pool = inside or outside
    best = min(score for score, _ in pool)
    tied = tuple(size for score, size in pool if abs(score - best) < 1e-9)
    if inside and len(tied) == 1:
        return SizeMatch('match', size=tied[0], candidates=tied, used=used, missing=missing)
    return SizeMatch('between', size=tied[0], candidates=tied, used=used, missing=missing)


def chart_row(chart, size):
    for row in chart_rows(chart) or []:
        if str(row['size']) == str(size):
            return row
    return None


def row_summary(row):
    """'Height 175–183 cm · Weight 70–80 kg' from a chart row (measurement columns only)."""
    parts = []
    for m in MEASURES:
        span = parse_range(row.get(m))
        if span:
            label, unit = MEASURE_LABELS[m]
            value = fmt(span[0]) if span[0] == span[1] else f'{fmt(span[0])}–{fmt(span[1])}'
            parts.append(f'{label} {value}{" " + unit if unit else ""}')
    return ' · '.join(parts)


# --- water temperature -> thickness (wetsuit-size-and-thickness-guide.md) ----------------

@dataclass(frozen=True)
class Thickness:
    mm: int | None     # suggested full-suit thickness; None when a drysuit is recommended
    label: str
    drysuit: bool = False


def thickness_for(temp_c):
    """Guide table. Boundaries: above 25 °C; 21–25; 17 up to 21; 10 up to 17; below 10."""
    if temp_c > 25:
        return Thickness(3, '0.5–3 mm shorty or full suit, or a rash guard')
    if temp_c >= 21:
        return Thickness(3, '3 mm full suit')
    if temp_c >= 17:
        return Thickness(5, '5 mm full suit')
    if temp_c >= 10:
        return Thickness(7, '7 mm full suit, ideally with hood, boots and gloves')
    return Thickness(None, 'drysuit', drysuit=True)


# --- catalogue reads ---------------------------------------------------------------------

def find_products(types, limit=MAX_PRODUCTS):
    """Active products of the given types: by name (TYPE_NAMES) or by category (TYPE_CATEGORIES). One query."""
    names = [TYPE_NAMES[t] for t in types if t in TYPE_NAMES]
    categories = [TYPE_CATEGORIES[t] for t in types if t in TYPE_CATEGORIES]
    if not names and not categories:
        return []
    match = Q()
    if names:
        match |= Q(name__iregex='|'.join(f'(?:{p})' for p in names))
    if categories:
        match |= Q(category__name__iregex='|'.join(f'(?:{p})' for p in categories))
    return list(Product.objects.filter(match, is_active=True)
                .select_related('category').order_by('name', 'product_id')[:limit])


def find_by_name(phrase, limit=MAX_PRODUCTS):
    """Active products whose name contains every word of the phrase, each word singular or plural
    ('tanks cams bands' finds 'Tank cam band')."""
    words = phrase.lower().split()
    if not words:
        return []
    match = Q(is_active=True)
    for word in words:
        # 'straps' -> 'strap' (which 'straps' also contains); 'glass' keeps its s
        if len(word) > 3 and word.endswith('s') and not word.endswith('ss'):
            word = word[:-1]
        match &= Q(name__icontains=word)
    return list(Product.objects.filter(match).select_related('category').order_by('name', 'product_id')[:limit])


def family_of(product):
    attributes = product.attributes if isinstance(product.attributes, dict) else {}
    family = attributes.get('family')
    return family if isinstance(family, str) and family else None


def size_of(product):
    attributes = product.attributes if isinstance(product.attributes, dict) else {}
    size = attributes.get('size')
    return str(size) if isinstance(size, (str, int)) and str(size) else None


def attribute(product, name):
    attributes = product.attributes if isinstance(product.attributes, dict) else {}
    value = attributes.get(name)
    return value if isinstance(value, (str, int, float)) and not isinstance(value, bool) else None


def chart_sorted(members):
    """SKUs of one family in the order of their size chart's rows (unknown sizes last)."""
    if not members:
        return []
    order = {str(row['size']): i for i, row in enumerate(chart_rows(members[0].size_chart) or [])}
    return sorted(members, key=lambda p: (order.get(size_of(p) or '', len(order)), p.pk))


def family_members(family):
    """Active SKUs of a family, in size-chart order."""
    return chart_sorted(list(Product.objects.filter(is_active=True, attributes__family=family)
                             .select_related('category').order_by('product_id')[:MAX_PRODUCTS]))


def sku_for_size(family, size):
    return (Product.objects.filter(is_active=True, attributes__family=family, attributes__size=size)
            .select_related('category').order_by('product_id').first())


def stock_status(product):
    """Same wording as products/_stock_badge.html."""
    if product.stock_quantity <= 0:
        return 'out', 'Out of stock'
    if product.stock_quantity <= product.reorder_level:
        return 'low', f'Only {product.stock_quantity} left'
    return 'in', 'In stock'


def product_facts(products):
    """Display facts per product; price includes the best active promotion (orders.pricing)."""
    products = list(products)
    prices = current_prices(products)
    facts = []
    for p in products:
        stock, stock_label = stock_status(p)
        price = prices[p.pk]
        facts.append({
            'id': p.pk,
            'name': p.name,
            'sku': p.sku,
            'url': reverse('products:detail', args=[p.pk]),
            'family': family_of(p),
            'size': size_of(p),
            'price': f'{price:.2f}',
            'list_price': f'{p.unit_price:.2f}',
            'on_sale': price < p.unit_price,
            'currency': p.currency,
            'stock': stock,
            'stock_label': stock_label,
        })
    return facts


# --- compatibility rules (gear-compatibility.md, wetsuit guide) --------------------------

COMPAT_SOURCE = 'Gear compatibility: regulators, tanks, BCDs and hoses'
THICKNESS_SOURCE = 'Wetsuit size and thickness guide'
_REGULATOR = re.compile(r'regulator(?!\s+hose)|first stage', re.I)
_BCD = re.compile(r'\bbcd\b|buoyancy compensator', re.I)
_HOSE = re.compile(r'\bhose\b', re.I)
_WETSUIT = re.compile(r'wetsuit', re.I)
_INFLATOR_TALK = re.compile(r'inflator|hose', re.I)
_TANK_TALK = re.compile(r'tank|cylinder|twin|doubles', re.I)
_WATER_TALK = re.compile(r'warm enough|thick enough|cold|water|°|degrees?', re.I)


@dataclass(frozen=True)
class Verdict:
    product: Product
    topic: str     # 'valve' | 'inflator' | 'tanks' | 'water'
    verdict: str   # yes | adapter | insert | ask_valve | proprietary | no | warmer | colder | drysuit | ask_temp | unknown
    text: str
    source: str


def _unknown(product, what, topic, source):
    return Verdict(product, topic, 'unknown',
                   f"The catalogue doesn't say {what} for {product.name}, so I won't guess. Ask our dive staff.",
                   source)


def _valve(product, question):
    connection = str(attribute(product, 'connection') or '').strip().lower()
    if connection not in ('din', 'yoke'):
        return _unknown(product, 'which valve connection it has', 'valve', COMPAT_SOURCE)
    label = 'DIN' if connection == 'din' else 'yoke'
    if question.valve is None:
        return Verdict(product, 'valve', 'ask_valve',
                       f'{product.name} has a {label} connection. A DIN regulator fits a yoke valve only with a '
                       'DIN-to-yoke adapter; a yoke regulator fits a DIN valve only if the valve has a removable '
                       'insert. Which valves do your tanks have?', COMPAT_SOURCE)
    if question.valve == connection:
        return Verdict(product, 'valve', 'yes', f'{product.name} has a {label} connection, so it fits a '
                       f'{label} valve.', COMPAT_SOURCE)
    if connection == 'din':
        return Verdict(product, 'valve', 'adapter', f'{product.name} is a DIN regulator. It fits a yoke valve '
                       'only with a DIN-to-yoke adapter.', COMPAT_SOURCE)
    return Verdict(product, 'valve', 'insert', f'{product.name} is a yoke regulator. It fits a DIN valve only '
                   'if the valve has a removable insert.', COMPAT_SOURCE)


def _inflator(product):
    fitting = str(attribute(product, 'inflator_fitting') or '').strip().lower()
    if fitting == 'standard':
        return Verdict(product, 'inflator', 'yes', f'{product.name} uses the standard low-pressure '
                       'quick-disconnect fitting, so a standard low-pressure inflator hose usually fits. '
                       'The hose must also be the right length for your setup.', COMPAT_SOURCE)
    if fitting == 'proprietary':
        return Verdict(product, 'inflator', 'proprietary', f'{product.name} uses a larger, proprietary '
                       "inflator fitting. Use the maker's hose; our dive staff can tell you which one.",
                       COMPAT_SOURCE)
    return _unknown(product, 'which inflator fitting it uses', 'inflator', COMPAT_SOURCE)


def _tanks(product, question):
    mount = str(attribute(product, 'tank_mount') or '').strip().lower()
    if mount == 'single':
        if question.twin:
            return Verdict(product, 'tanks', 'no', f'{product.name} uses cam bands for a single cylinder. '
                           'Twin cylinders need a twin-set harness, not a jacket BCD.', COMPAT_SOURCE)
        return Verdict(product, 'tanks', 'yes', f"{product.name}'s cam bands fit standard single aluminium "
                       'and steel cylinders. Very small or very large cylinders may need a different band '
                       'setting.', COMPAT_SOURCE)
    if mount == 'twin':
        return Verdict(product, 'tanks', 'yes', f'{product.name} is made for twin cylinders.', COMPAT_SOURCE)
    return _unknown(product, 'which cylinders it is made for', 'tanks', COMPAT_SOURCE)


def _water(product, question):
    mm = attribute(product, 'thickness_mm')
    if not isinstance(mm, (int, float)):
        return _unknown(product, 'how thick it is', 'water', THICKNESS_SOURCE)
    if question.water_temp_c is None:
        return Verdict(product, 'water', 'ask_temp', f'{product.name} is {fmt(mm)} mm. What is the water '
                       'temperature at depth? The guide matches thickness to it.', THICKNESS_SOURCE)
    temp = fmt(question.water_temp_c)
    advice = thickness_for(question.water_temp_c)
    if advice.drysuit:
        return Verdict(product, 'water', 'drysuit', f'Below 10 °C the guide recommends a drysuit; '
                       f'{product.name} is a {fmt(mm)} mm wetsuit.', THICKNESS_SOURCE)
    if mm == advice.mm:
        return Verdict(product, 'water', 'yes', f'{product.name} is {fmt(mm)} mm. For {temp} °C water the '
                       f'guide suggests a {advice.label}, so it matches.', THICKNESS_SOURCE)
    if mm > advice.mm:
        return Verdict(product, 'water', 'warmer', f'{product.name} is {fmt(mm)} mm, warmer than the '
                       f'{advice.label} the guide suggests for {temp} °C. Good if you feel the cold.',
                       THICKNESS_SOURCE)
    return Verdict(product, 'water', 'colder', f'{product.name} is {fmt(mm)} mm. For {temp} °C water the '
                   f'guide suggests a {advice.label}, so it would likely be too cold.', THICKNESS_SOURCE)


def compatibility(product, question):
    """Verdicts for the rules that apply to this product and question; [] when none apply."""
    name, text = product.name, question.text
    verdicts = []
    if _REGULATOR.search(name) or attribute(product, 'connection'):
        verdicts.append(_valve(product, question))
    elif _BCD.search(name):
        inflator, tanks = _INFLATOR_TALK.search(text), _TANK_TALK.search(text)
        if inflator or not tanks:
            verdicts.append(_inflator(product))
        if tanks:
            verdicts.append(_tanks(product, question))
    elif _HOSE.search(name):
        verdicts.append(_inflator(product))
    elif _WETSUIT.search(name) and (_WATER_TALK.search(text) or question.water_temp_c is not None):
        verdicts.append(_water(product, question))
    return verdicts
