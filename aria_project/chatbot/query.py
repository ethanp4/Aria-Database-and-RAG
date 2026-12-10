"""Question normalisation for Ask Aria retrieval: lowercase, synonyms and spelling correction.

Spelling is corrected against a vocabulary built from the indexed documents (retrieval.py
builds it from rag_document_chunks), with a small edit distance. No dependency: the corpus is
a few thousand distinct words. Only words that are neither in the documents nor common English
are corrected, so off-topic questions keep their own words and still refuse (invariant 6).
"""
import re
from collections import Counter
from dataclasses import dataclass
from functools import cached_property

_TOKEN = re.compile(r"ar-?\d+|[a-z0-9]+")
_WORD = re.compile(r'[a-z]{3,}')
_SUFFIXES = ('s', 'es', 'ed', 'd', 'ing', 'er', 'ers', 'ly')
MAX_CORRECTIONS = 20

# slang and phrasing customers use -> the words the documents use. Multi-word keys first.
PHRASES = {
    ('send', 'back'): ['return'],
    ('sent', 'back'): ['return'],
    ('send', 'it', 'back'): ['return'],
    ('take', 'back'): ['return'],
    ('money', 'back'): ['refund'],
    ('pay', 'back'): ['refund'],
    ('log', 'in'): ['sign', 'in'],
    ('sign', 'on'): ['sign', 'in'],
    ('swap', 'for'): ['exchange', 'for'],
    # related terms found by rag/eval/related-terms.yaml (2026-12-08)
    ('cash', 'back'): ['refund'],
    ('wrong', 'colour'): ['wrong', 'item'],
    ('wrong', 'color'): ['wrong', 'item'],
    ('look', 'after'): ['care', 'for'],
    ('real', 'person'): ['contact', 'staff'],
    ('speak', 'to', 'someone'): ['contact', 'staff'],
    ('talk', 'to', 'someone'): ['contact', 'staff'],
    ('apple', 'pay'): ['payment', 'methods'],
    ('google', 'pay'): ['payment', 'methods'],
    ('tune', 'up'): ['service'],
    ('stopped', 'working'): ['defective', 'warranty'],
    ('not', 'working'): ['defective'],
    ('quit', 'working'): ['defective', 'warranty'],
    ('doesnt', 'work'): ['defective'],
    ('get', 'here'): ['arrive', 'delivery'],
    ('gets', 'here'): ['arrive', 'delivery'],
}
WORDS = {
    'wetty': 'wetsuit', 'wetties': 'wetsuit', 'wettie': 'wetsuit', 'steamer': 'wetsuit',
    'reg': 'regulator', 'regs': 'regulator', 'octo': 'octopus',
    'bc': 'bcd', 'bcds': 'bcd', 'flippers': 'fins', 'goggles': 'mask',
    'login': 'sign in', 'signin': 'sign in', 'pw': 'password', 'pwd': 'password', 'passcode': 'password',
    'swap': 'exchange', 'postage': 'shipping', 'freight': 'shipping', 'courier': 'carrier',
    'package': 'parcel', 'packages': 'parcel', 'promo': 'sale', 'coupon': 'sale', 'discount': 'sale',
    'reimburse': 'refund', 'reimbursement': 'refund', 'chargeback': 'refund', 'cancellation': 'cancel',
    'busted': 'damaged', 'broken': 'damaged', 'faulty': 'defective', 'gst': 'tax', 'hst': 'tax',
    'pst': 'tax', 'qst': 'tax', 'vat': 'tax',
    # related terms found by rag/eval/related-terms.yaml (2026-12-08)
    'paypal': 'payment methods', 'venmo': 'payment methods', 'interac': 'payment methods',
    'smashed': 'damaged', 'crushed': 'damaged', 'cracked': 'damaged', 'ripped': 'damaged', 'torn': 'damaged',
    'dented': 'damaged', 'stuck': 'delayed', 'human': 'staff', 'agent': 'staff', 'trade': 'exchange',
    'octopus': 'octopus second stage', 'neoprene': 'neoprene wetsuit',
    'zipper': 'zipper defective', 'seam': 'seam defective',
}
# a WORDS entry that is also a place: "tax in BC" is British Columbia, "my BC inflator" is a BCD
PLACE_WORDS = frozenset({'bc'})
PLACE_BEFORE = frozenset({'in', 'to', 'from', 'of', 'across', 'within', 'into'})

# never corrected, never used as search terms (English stop words plus frequent question words)
STOP_WORDS = frozenset("""
a about above after again against all also am an and any are as at be because been before being below
between both but by can cannot could did do does doing done down during each few for from further get
got had has have having he her here hers herself him himself his how i if in into is it its itself just
let me more most my myself no nor not now of off on once only or other our ours ourselves out over own
same she should so some such than that the their theirs them themselves then there these they this
those through to too under until up very was we were what whats when where which while who whom why
will with would you your yours yourself yourselves want wants need needs know tell please thanks thank
hello hi hey still really much many way something anything thing things give make take come go going
like help yes okay ok wont dont cant didnt doesnt isnt im ive
""".split())
# common English words that are not in the documents but must not be "corrected" into them
COMMON_WORDS = frozenset("""
able answer ask asked back bad best better big book bought bring brother brought buy buying call called
capital car city country daughter day days different does early easy else end enough even ever every
family father fine first friend friends gave good great guess happy hard head home hope hour house idea
important job keep kind last late left life little live long look looking lot love mean money month
morning mother name never new next nice night old open part people person place point present problem
put question quite read ready real reason right said same saw say school second see seem send sent set show
side since sister small son sorry start started still stop story sure talk team than thought time today
told tomorrow took tried try trying turn understand use used using wait week weekend well went whole
wife work world write wrong year years yesterday young
stuck cash stuff stopped apple spot spots till worth colour color zipper zip broke months weeks hours
dad mom mum kids kid boyfriend girlfriend husband partner present gift trip travel holiday vacation
beach ocean lake river winter summer spring autumn fall cold warm hot rent rental rented borrow
sell selling sold seller cheap cheaper week tune""".split())


@dataclass
class Vocabulary:
    """Words of the indexed documents with the share of chunks each appears in."""
    words: frozenset
    chunk_share: dict

    @classmethod
    def from_texts(cls, texts):
        counts = Counter()
        for text in texts:
            counts.update(set(_WORD.findall(text.lower())))
        total = max(len(texts), 1)
        return cls(frozenset(counts), {word: count / total for word, count in counts.items()})

    def is_word_form(self, token):
        """True for an inflection of a document word ("collect" / "collected", "lens" / "lenses")."""
        if any(word.startswith(token) for word in self.words):
            return True
        return any(token.endswith(suffix) and token[:-len(suffix)] in self.words
                   for suffix in _SUFFIXES)

    def correctable(self, token):
        """An unknown word that might be a misspelling (not a stop, common or document word form)."""
        return not (not self.words or token in self.words or token in STOP_WORDS or token in COMMON_WORDS
                    or len(token) < 3 or not token.isalpha() or self.is_word_form(token))

    @cached_property
    def targets(self):
        """Words a misspelling may become: document words and common English."""
        return self.words | COMMON_WORDS

    def correct(self, token, previous=()):
        """The closest document or common word for an unknown token, or the token itself.

        previous: the tokens before it (already corrected). A candidate that completes a phrase
        in PHRASES with them wins a tie ("money bak" -> "money back"). Three-letter tokens are
        corrected only into such a phrase: too many short real words sit one edit from others.
        """
        if not self.correctable(token):
            return token
        limit = 1 if len(token) <= 6 else 2
        best, best_key = token, None
        for word in self.targets:
            if abs(len(word) - len(token)) > limit:
                continue
            d = distance(token, word, limit)
            if d <= limit:
                phrase = _completes_phrase(previous, word)
                if len(token) == 3 and not phrase:
                    continue
                # closest, then completes a phrase, then not a stop word ("mony" is "money", not
                # "many"), then most common in the documents, then a-z
                key = (d, not phrase, word in STOP_WORDS, -self.chunk_share.get(word, 0), word)
                if best_key is None or key < best_key:
                    best, best_key = word, key
        return best

    @staticmethod
    def search_terms(query):
        """Words worth ranking on: [a-z0-9] tokens but stop words (retrieval.py weights them by IDF).

        Order references (ar-000123) are left out: they are never in the documents.
        """
        return sorted({t for t in _TOKEN.findall(query)
                       if t.isalnum() and t not in STOP_WORDS and (len(t) > 1 or t.isdigit())})


def distance(a, b, limit=None):
    """Optimal string alignment distance (a transposition counts as one edit).

    With limit, stops early and returns limit + 1 once the distance must exceed it.
    """
    if limit is not None and abs(len(a) - len(b)) > limit:
        return limit + 1
    previous2 = None
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            current[j] = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost)
            if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                current[j] = min(current[j], previous2[j - 2] + 1)
        if limit is not None and min(current) > limit:
            return limit + 1
        previous2, previous = previous, current
    return previous[-1]


def _completes_phrase(previous, word):
    """True when previous + [word] ends with a whole PHRASES key ("money" + "back")."""
    for key in PHRASES:
        head = key[:-1]
        if key[-1] == word and len(head) <= len(previous) and tuple(previous[len(previous) - len(head):]) == head:
            return True
    return False


def _apply_synonyms(tokens):
    out, i = [], 0
    while i < len(tokens):
        for size in (3, 2):
            key = tuple(tokens[i:i + size])
            if len(key) == size and key in PHRASES:
                out.extend(PHRASES[key])
                i += size
                break
        else:
            token = tokens[i]
            parts = WORDS.get(token, token).split()
            if token in PLACE_WORDS and out and out[-1] in PLACE_BEFORE:
                out.append(token)
            elif parts[0] == token and tokens[i + 1:i + len(parts)] == parts[1:]:
                # already expanded ("neoprene wetsuit" on normalise's second pass): don't add it twice
                out.append(token)
            else:
                out.extend(parts)
            i += 1
    return out


def plain(question):
    """The question lowercased with punctuation dropped (what normalise returns when it changes nothing)."""
    return ' '.join(_TOKEN.findall(question.lower()))


def normalise(question, vocabulary):
    """Lowercased question with slang replaced and misspellings corrected, punctuation dropped."""
    tokens = _apply_synonyms(_TOKEN.findall(question.lower()))
    corrected, attempts = [], 0
    for token in tokens:
        # each attempt scans the vocabulary; a long question only gets its first few corrected
        if attempts < MAX_CORRECTIONS and vocabulary.correctable(token):
            attempts += 1
            token = vocabulary.correct(token, corrected)
        corrected.append(token)
    return ' '.join(_apply_synonyms(corrected))
