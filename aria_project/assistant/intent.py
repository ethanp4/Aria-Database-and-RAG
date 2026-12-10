"""Read a shopper's question into structured facts the catalogue tools can use. No model, no DB.

parse(text) -> Question:
    measurements  {'height_cm', 'weight_kg', 'chest_cm', 'waist_cm', 'eu', 'us'} -> float, in
                  the units of the size-chart columns of the same name (inches, feet, pounds and
                  metres are converted). Only labelled or unit-carrying numbers count, so an order
                  number or "7 mm" is never read as a body measurement.
    water_temp_c  water temperature in °C (°F converted), or None
    thickness_mm  neoprene thickness named in the question ("7 mm", "5/4 mm"), or None
    types         product types mentioned, in TYPES order (e.g. ['wetsuit'])
    wants         subset of {'size', 'thickness', 'stock', 'price', 'compat', 'search'}
    valve         'din' | 'yoke' | None (the shopper's tank valve)
    twin          the shopper mentioned twin cylinders
    oxygen        the shopper said "oxygen" or "O2" (as in "oxygen tank")
    accessory     "tank"/"cylinder" plus the next word(s) ("tank pressure transmitters"), or None: a
                  possible accessory name. answers.compose treats it as one only when a catalogue
                  product name matches; otherwise it stays a cylinder question ("tank price")
    policy        the question names a store-policy or service topic (returns, refunds, shipping,
                  warranty, cancelling, tax, privacy, account): it goes to the policy chatbot even
                  when it names gear ("can I return a wetsuit?"), unless body measurements or a
                  water temperature make it a sizing question
    limit         a topic Aria can't check (Figma feature card 2104:26), or None:
                  'certification' | 'medical' | 'dive_plan' | 'service_history' | 'other_sites'
    overview      a broad question about the shop or the assistant itself ("what do you sell?",
                  "what can you help with?", "hi"), naming no gear, measurement, policy topic or
                  limit: answered with the live category list and what Ask Aria can check
    size_label    a size code the shopper asks the meaning of ("what size is a medium?" -> 'M'), or None
    action        the question asks for a service action (cancel, refund, exchange, return, damaged
                  item): an order question with one goes to the policy chatbot, which explains how
                  and that a person does it, instead of only listing the orders
"""
import re
from dataclasses import dataclass, field

# product type -> question pattern. The catalogue side (name patterns) is in catalogue.TYPE_NAMES.
TYPES = {
    'wetsuit': r'wet\s?suits?|wett(?:y|ies)|full suits?|short(?:y|ies)',
    'bcd': r'\bbcds?\b|buoyancy compensators?|buoyancy control devices?',
    'regulator': r'\bregs?\b|regulators?|first stages?|second stages?|\bocto(?:pus)?\b|alternate air',
    'fins': r'\bfins?\b|flippers?',
    'mask': r'\bmasks?\b',
    'snorkel': r'\bsnorkels?\b',
    'computer': r'(?:dive )?computers?',
    'boots': r'\bboots?\b|\bbooties\b',
    'gloves': r'\bgloves?\b',
    'hood': r'\bhoods?\b',
    'light': r'\btorch(?:es)?\b|\b(?:flash ?)?lights?\b',
    'gauge': r'\bgauges?\b|\bspg\b',
    'compass': r'\bcompass(?:es)?\b',
    'smb': r'\bsmbs?\b|marker buoys?|\bdsmb\b',
    'cutter': r'\bknife\b|\bknives\b|\bcutters?\b',
    'hose': r'\bhoses?\b',
    # scuba cylinders; many shoppers say "oxygen tank" (answers.py corrects that gently)
    'tank': r'\btanks?\b|\bcylinders?\b',
}
_TYPES = {key: re.compile(pattern, re.I) for key, pattern in TYPES.items()}

LIMITS = (
    # narrowed so ordinary shopping questions still get answers: "reviews" means product reviews
    # (not "review my order"), "qualified" is about the diver (not "qualify for the sale"), and
    # "heart" is a condition (not a "heart-rate computer")
    ('other_sites', r'\b(?:amazon|ebay|walmart|costco|competitors?|elsewhere|price[- ]match\w*|reviews)\b'
                    r'|\b(?:read|any|good|bad|a) review\b|\breviews? (?:say|said|says)\b'
                    r'|\bother (?:sites?|shops?|stores?|websites?|retailers?)\b'),
    ('certification', r'\b(?:certif\w*|c-?cards?|padi|naui|ssi|open water (?:course|diver)|licen[cs]e)\b'
                      r'|\b(?:am i|are we|is (?:she|he)|i\'m|i am) qualified\b'
                      r'|\bqualif\w* (?:to|for) (?:dive|diving)\b|\bdiv\w* qualifications?\b'),
    ('medical', r'\b(?:medical\w*|medicine|medication|fit(?:ness)? (?:to|for) div\w*|asthma\w*|pregnan\w*'
                r'|heart (?:condition|problems?|disease|issues?|attack|surgery)|blood pressure|diabet\w*'
                r'|doctor|health|surgery|epilep\w*|clinician)\b'),
    ('dive_plan', r'\b(?:dive plan\w*|plan(?:ning)? (?:a|my) dive|deco(?:mpression)?|no-?deco\w*|ndl|how deep'
                  r'|depth limit|safe (?:to|for) div\w*|(?:safe|suitable|ok|okay|good|rated) (?:for|at|to) (?:an? )?\d+\s*m'
                  r'|dive to \d+|gas plan\w*|nitrox mix\w*)\b'),
    ('service_history', r'\b(?:service history|last serviced|service records?|serviced (?:last|recently|before)'
                        r'|when was (?:it|my \w+) (?:last )?serviced|service (?:is )?due)\b'),
)
_LIMITS = [(name, re.compile(pattern, re.I)) for name, pattern in LIMITS]

_WANTS = {
    'size': re.compile(r'\b(?:sizes?|sizing|fits?|fitting|too (?:small|big|tight|loose))\b', re.I),
    'stock': re.compile(r'\b(?:in stock|stock|stocked|available|availability|have any|do you (?:have|sell|carry)'
                        r'|sold out|any left)\b', re.I),
    'price': re.compile(r'\b(?:prices?|costs?|how much|cheap\w*|expensive|on sale|sale|discount\w*|deals?|promo\w*)\b',
                        re.I),
    'compat': re.compile(r'\b(?:compatib\w*|works? with|din|yoke|int valve|a-clamp|inflator|hoses?|twin\w*|doubles'
                         r'|warm enough|thick enough)\b'
                         r'|\bfits? (?:on |onto |to )?(?:my|a|an|the) (?:tank|cylinder|valve|bcd|reg\w*)', re.I),
    'thickness': re.compile(r'\b(?:thick|thickness|how warm|warm enough|cold water|warm water|what mm|which mm)\b',
                            re.I),
    # "what is a BCD?", "what does a regulator do", "why do I need a dive computer", "tell me about your lights"
    'explain': re.compile(r"\bwhat(?: is|'s|’s| are) (?!(?:the )?(?:price|cost|size)s?\b)"
                          r"|\bwhat (?:does|do) (?:an? |the |your )?[\w ]{1,30}? do\b"
                          r'|\bwhy (?:do|would|should|does|is|are) (?:i|you|we|a diver|divers?|someone|people|it|they)'
                          r'\b.{0,20}\b(?:need|use|want|wear|carry|bring|useful|important)\w*'
                          r'|\bused for\b|\bwhat\b.{0,30}\bfor\W*$|\btell me (?:more )?about\b|\bexplain\b'
                          r'|\bwhy (?:use|wear|carry|get|buy)\b|\bdescribe\b', re.I),
}

# a size name the shopper asks about ("what size is a medium?", "how big is an XL", "what does MT mean"):
# checked in this order, so "medium-tall" wins over "medium" and "extra large" over "large"
SIZE_WORDS = (('XXL', r'xxl|2xl|double extra[- ]large'), ('XL', r'xl|extra[- ]large'),
              ('XS', r'xs|extra[- ]small'), ('MT', r'mt|medium[- ]tall'), ('LT', r'lt|large[- ]tall'),
              ('M', r'medium|med'), ('L', r'large'), ('S', r'small'))
_SIZE_ALT = '|'.join(pattern for _, pattern in SIZE_WORDS)
_SIZE_ASK = re.compile(
    r'\bwhat (?:size|measurements?|height|chest) (?:is|are|does|fits) (?:an? |the )?(?:size )?(?P<a>' + _SIZE_ALT + r')\b'
    r'|\bhow (?:big|large|small|tall|long) (?:is|are) (?:an? |the )?(?:size )?(?P<b>' + _SIZE_ALT + r')\b'
    r"|\bwhat(?: is|'s|’s| does) (?:an? |the )?(?:size )?(?P<c>" + _SIZE_ALT + r')\b'
    r'|\b(?:size )?(?P<d>' + _SIZE_ALT + r')(?: size)? (?:means?|fits?|covers?|equals?)\b', re.I)
_SIZE_CODES = [(code, re.compile(r'^(?:' + pattern + r')$', re.I)) for code, pattern in SIZE_WORDS]


def size_label(text):
    """'M' for "what size is a medium?", None when no size name is asked about."""
    match = _SIZE_ASK.search(text or '')
    if not match:
        return None
    word = next(group for group in match.groups() if group)
    return next(code for code, pattern in _SIZE_CODES if pattern.match(word))

# store-policy and service words: these questions belong to the policy documents, not the catalogue
_POLICY = re.compile(
    r'\b(?:return(?:s|ed|ing)?|refund\w*|exchang\w*|warrant\w*|guarantee\w*|ship(?:s|ped|ping)?'
    r'|deliver\w*|postage|cancel\w*|tax(?:es)?|gst|hst|pst|privacy|personal (?:data|information)'
    r'|accounts?|passwords?|order status|tracking|money back|send (?:it |them )?back'
    # damaged items and gear care / servicing: the policy and care guides answer these, not a product
    # listing ("my mask arrived cracked" listed masks; "how often should I service my regulator?" listed regulators)
    r'|damaged|defective|faulty|broken|crack(?:ed|s)?|torn|ripped|leak(?:s|ing|y)?'
    # 2026-12-09: "my regulator stopped working" listed regulators; renting / used gear listed wetsuits
    r"|(?:stopped|quit|not|isn'?t|doesn'?t|won'?t|never) work(?:s|ing)?|rent(?:al|als|ing|ed)?|hire"
    r'|(?:buy|sell)(?:ing)? (?:back )?(?:used|second[- ]hand|old)|second[- ]hand|trade[- ]?ins?'
    r'|servic(?:e|ed|ing)|maintenance|maintain\w*|rins\w*|clean(?:ing|ed)?|care for|look after|storing|storage|store (?:my|your|it|them))\b',
    re.I)

# broad questions about the shop or the assistant (no gear named): "what do you sell?" used to get
# "Aria can only check this shop" (guests) or a policy-chatbot refusal (signed in, best score 0.32)
_SUBJECT = r'(?:you|you guys|aria|the (?:shop|store)|this (?:shop|store|site))'
_GOODS = (r'(?:products?|gear|equipment|items?|things|stuff|categories|range'
          r'|(?:kinds?|types?|sorts?) of (?:gear|products?|equipment|things|stuff|items?))')
_OVERVIEW = re.compile(
    r'\bwhat (?:else )?(?:do|does) ' + _SUBJECT + r' (?:sell|stock|carry|have|offer|do)\b'
    r'|\bwhat ' + _GOODS + r' (?:do|does|can) ' + _SUBJECT + r' (?:sell|stock|carry|have|offer)\b'
    r'|\bwhat ' + _GOODS + r' (?:are|is) (?:there|available|on offer|for sale)\b'
    r'|\bwhat (?:can|could) (?:you|aria) (?:help(?: me)? with|do|check)\b|\bhow (?:can|could) you help\b'
    r'|\bwhat can i ask\b|\bwhat (?:are|is) you\b'
    r"|\bwhat(?: is|'s|’s) (?:aria|ask aria|this (?:shop|store|site))\b"
    r'|\btell me about (?:aria|your (?:shop|store|products|gear|catalogue|range)|the (?:shop|store)'
    r'|this (?:shop|store|site))\b'
    r'|\b(?:show|list)(?: me)? (?:your|the|all(?: of)?(?: your| the)?) (?:products|categories|gear|catalogue|range)\b'
    r'|\b(?:stuff|gear|equipment|kit|things|anything) for (?:a )?(?:beginners?|new divers?|starters?'
    r'|first[- ]timers?|learning to dive)\b'
    r'|^\W*(?:hi|hello|hey|hiya|howdy|help|good (?:morning|afternoon|evening))(?: there)?(?: aria)?\W*$', re.I)

# words that make a sizing-looking question a service request ("wrong size, I'm 178 cm, can I exchange it?")
_POLICY_ACTION = re.compile(
    r'\b(?:cancel\w*|refund\w*|exchang\w*|return(?:s|ed|ing)?|damaged|defective|faulty|broken|crack(?:ed|s)?)\b', re.I)

_NUM = r'(\d{1,3}(?:\.\d{1,2})?)'
_CM = re.compile(_NUM + r'\s*cm\b', re.I)
_LABELLED = re.compile(r'\b(chest|waist|height|torso)\s*(?:is|of|:|=|measurement)?\s*' + _NUM
                       + r'\s*(cm|in|inch(?:es)?|")?', re.I)
_LABEL_AFTER = re.compile(r'^\s*(?:cm\s*)?(?:\w+\s+)?(chest|waist|torso|tall)\b', re.I)
_METRES = re.compile(r'\b([12]\.\d{1,2})\s*m(?:etres?|eters?)?\b(?!m)', re.I)
_FEET = re.compile(r"\b([4-7])\s*(?:'|’|ft\b|feet\b|foot\b)\s*(?:(\d{1,2})\s*(?:\"|”|''|in\b|inch(?:es)?\b)?)?", re.I)
_KG = re.compile(_NUM + r'\s*(?:kg|kgs|kilos?|kilograms?)\b', re.I)
_LB = re.compile(_NUM + r'\s*(?:lbs?|pounds?)\b', re.I)
_SHOE = re.compile(r'\b(eu|us)\s*(?:size\s*)?(\d{1,2}(?:\.5)?)\b'
                   r'|\b(?:shoe|boot|foot)\s+size\s*(?:is\s*)?(eu|us)?\s*(\d{1,2}(?:\.5)?)\b', re.I)
_TEMP = re.compile(r'(-?\d{1,3}(?:\.\d)?)\s*(°|º|degrees?\b|deg\b)?\s*(celsius|fahrenheit|c|f)?\b', re.I)
_MM = re.compile(r'(\d(?:\.\d)?)\s*(?:/\s*\d\s*)?mm\b', re.I)
_VALVE_DIN = re.compile(r'\bdin\b', re.I)
_VALVE_YOKE = re.compile(r'\b(?:yoke|int|a-clamp)\b', re.I)
_TWIN = re.compile(r'\b(?:twin\w*|doubles|sidemount)\b', re.I)
_OXYGEN = re.compile(r'\b(?:oxygen|o2)\b', re.I)
# "tank" followed by a noun names an accessory ("tank pressure transmitter", "tank straps"), not a
# cylinder; function words after it ("tanks do you sell", "tanks for sale") don't
_FUNCTION = (r'(?:do|does|did|you|your|are|is|was|were|for|in|with|that|this|these|those|and|or|to|on|at|of'
             r'|from|here|there|please|available|like|i|we|they|it|can|could|would|should|will|have|has'
             r'|sell|sold|carry|stock|stocked|now|today|right|any)')
_ACCESSORY = re.compile(r'\b(tanks?|cylinders?)\s+(?!' + _FUNCTION + r'\b)([a-z]+)(?:\s+(?!' + _FUNCTION
                        + r'\b)([a-z]+))?', re.I)

INCH = 2.54
POUND = 0.45359237


@dataclass
class Question:
    text: str
    measurements: dict = field(default_factory=dict)
    water_temp_c: float | None = None
    thickness_mm: float | None = None
    types: list = field(default_factory=list)
    wants: set = field(default_factory=set)
    valve: str | None = None
    twin: bool = False
    oxygen: bool = False
    accessory: str | None = None
    policy: bool = False
    limit: str | None = None
    overview: bool = False
    action: bool = False
    size_label: str | None = None


def _round(value):
    return round(float(value), 1)


def _measurements(text):
    found = {}
    for match in _LABELLED.finditer(text):
        label, value, unit = match.group(1).lower(), float(match.group(2)), (match.group(3) or '').lower()
        if unit and unit != 'cm':
            value *= INCH
        found.setdefault(f'{label}_cm', _round(value))
    for match in _CM.finditer(text):
        value = float(match.group(1))
        after = _LABEL_AFTER.match(text[match.end():match.end() + 16])
        label = after.group(1).lower() if after else None
        if label in ('chest', 'waist', 'torso'):
            found.setdefault(f'{label}_cm', _round(value))
        elif label == 'tall' or 130 <= value <= 220:
            # a bare "178 cm" is a height unless a label says otherwise (or the number is
            # already a labelled chest/waist value)
            before = text[max(0, match.start() - 16):match.start()].lower()
            if not re.search(r'(chest|waist|torso)\W*(?:is|of|:|=)?\W*$', before):
                found.setdefault('height_cm', _round(value))
    if 'height_cm' not in found:
        metres = _METRES.search(text)
        if metres:
            found['height_cm'] = _round(float(metres.group(1)) * 100)
    if 'height_cm' not in found:
        feet = _FEET.search(text)
        if feet:
            found['height_cm'] = _round((int(feet.group(1)) * 12 + int(feet.group(2) or 0)) * INCH)
    kg = _KG.search(text)
    if kg:
        found['weight_kg'] = _round(kg.group(1))
    else:
        lb = _LB.search(text)
        if lb:
            found['weight_kg'] = _round(float(lb.group(1)) * POUND)
    shoe = _SHOE.search(text)
    if shoe:
        system = (shoe.group(1) or shoe.group(3) or '').lower()
        size = float(shoe.group(2) or shoe.group(4))
        found[system or ('eu' if size >= 30 else 'us')] = size
    return {k: found[k] for k in ('chest_cm', 'waist_cm', 'torso_cm', 'height_cm', 'weight_kg', 'eu', 'us')
            if k in found}


def _water_temp(text):
    for match in _TEMP.finditer(text):
        value, degree, unit = float(match.group(1)), match.group(2), (match.group(3) or '').lower()
        if not degree and not unit:
            continue
        if not degree and unit in ('c', 'f') and not re.search(r'water|temp|cold|warm|°', text, re.I):
            continue
        fahrenheit = unit.startswith('f') or (not unit and value > 35)
        celsius = (value - 32) * 5 / 9 if fahrenheit else value
        if -3 <= celsius <= 40:
            return _round(celsius)
    return None


def parse(text):
    text = text or ''
    question = Question(text=text)
    for name, pattern in _LIMITS:
        if pattern.search(text):
            question.limit = name
            break
    question.measurements = _measurements(text)
    question.water_temp_c = _water_temp(text)
    mm = _MM.search(text)
    question.thickness_mm = float(mm.group(1)) if mm else None
    question.types = [key for key, pattern in _TYPES.items() if pattern.search(text)]
    if _VALVE_DIN.search(text):
        question.valve = 'din'
    elif _VALVE_YOKE.search(text):
        question.valve = 'yoke'
    question.twin = bool(_TWIN.search(text))
    question.oxygen = bool(_OXYGEN.search(text))
    accessory = _ACCESSORY.search(text)
    if accessory:
        question.accessory = ' '.join(part.lower() for part in accessory.groups() if part)

    wants = {name for name, pattern in _WANTS.items() if pattern.search(text)}
    if question.measurements:
        wants.add('size')
    if question.water_temp_c is not None:
        wants.add('thickness')
    if question.valve or question.twin:
        wants.add('compat')
    # "fits a yoke valve" is compatibility, not sizing, when nothing body-related was given
    if 'compat' in wants and not question.measurements and not re.search(r'\bsiz', text, re.I):
        wants.discard('size')
    sizing_facts = bool(question.measurements) or question.water_temp_c is not None
    question.size_label = None if question.measurements else size_label(text)
    question.action = bool(_POLICY_ACTION.search(text))
    question.policy = bool(_POLICY.search(text)) and (not sizing_facts or bool(_POLICY_ACTION.search(text)))
    if question.types and not wants and not question.policy:
        wants.add('search')
    question.wants = wants
    question.overview = (bool(_OVERVIEW.search(text)) and not question.types and not sizing_facts
                         and not question.policy and question.limit is None)
    return question
