"""Output check for invariant 5: Aria explains and informs, it never acts.

The system prompt forbids claiming an action, and the providers have no tools, but nothing
stopped a model from writing "I have refunded your order". This module checks generated text:

- claims_action(sentence): True when the sentence says Aria did (or is about to do) something to
  an order, refund, cart or account: "I have refunded ...", "I've cancelled ...", "We have issued a
  refund", "I'll change your address", "... cancelled by me". Statements of policy ("Refunds are
  issued within 5 days", "Once we have issued your refund, ...", "A staff member can change ...")
  are not claims.
- ActionClaimFilter: wraps a token stream. Text is released one sentence at a time; a sentence
  that claims an action is held back and replaced (once per answer) by NO_ACTIONS_LINE.

Used by chatbot.views (policy answers) and assistant.phrasing (wording of catalogue answers).
"""
import re

NO_ACTIONS_LINE = ("Aria can't make changes to orders, refunds or your account, "
                   "but a person on our support team can help.")

# past participles / simple past of the actions Aria must never claim
_DONE = (r'refunded|cancell?ed|changed|updated|modified|processed|issued|initiated|submitted|placed|'
         r'approved|shipped|deleted|removed|added|applied|credited|reversed|rescheduled|edited|sent|'
         r'returned|reimbursed|voided|arranged|booked|requested|escalated|reset|unlocked|'
         r'put through|taken care of|gone ahead|went ahead')
# base forms, for "I'll / I will / I'm going to / let me ..."
_DO = (r'refund|cancel|change|update|modify|process|issue|initiate|submit|place|approve|ship|delete|'
       r'remove|add|apply|credit|reverse|reschedule|edit|send|return|reimburse|void|arrange|'
       r'book|request|escalate|reset|unlock|put through|take care of|go ahead')
_ADVERBS = r'(?:\s+(?:just|already|now|also|successfully|personally|gone ahead and|went ahead and|been able to))*'
# "... our returns policy / our terms / our FAQ": a change to Aria's own documents, not to the user's things
_OUR_DOCS = (r'(?!\s+our\s+(?:\w+\s+){0,2}?(?:polic(?:y|ies)|terms|guides?|faqs?|website|site|pages?|'
             r'hours|documents?|prices|catalogue|catalog)\b)')

# case-insensitive: a model writing "i have refunded ..." is making the same claim
_CLAIMS = (
    # "I have refunded", "I've cancelled", "I just processed", "I went ahead and changed", "I updated"
    re.compile(r"\bI(?:\s*['’]ve|\s+have|\s+had)?" + _ADVERBS + r'\s+(?:' + _DONE + r')\b', re.I),
    # "we have issued", "we've cancelled", "we just refunded" (simple "we refund ..." is policy talk,
    # and so is "we have updated our returns policy")
    re.compile(r"\bwe(?:\s*['’]ve|\s+have|\s+just|\s+went ahead and|\s+have gone ahead and)" + _ADVERBS
               + r'\s+(?:' + _DONE + r')\b' + _OUR_DOCS, re.I),
    # "I'll cancel", "I will refund", "I'm going to change", "let me cancel"
    re.compile(r"\b(?:I\s*['’]ll|I\s+will|I\s*['’]m\s+going\s+to|I\s+am\s+going\s+to|let\s+me)"
               r"(?:\s+(?:now|just|also|go ahead and|right away))*\s+(?:" + _DO + r')\b', re.I),
    # "... cancelled by me"
    re.compile(r'\b(?:' + _DONE + r")\s+(?:\w+\s+){0,3}?by\s+me\b", re.I),
    # "... has (just) been (successfully) cancelled by Aria", "... was processed by Aria", "... is now
    # cancelled by Aria": Aria is the bot's own name, so a singular passive is a self-claim (a policy
    # line phrased "A refund is processed by Aria ..." is replaced too: the safe direction). Plural
    # "Returns are processed by Aria within 5 days", bare "Orders shipped by Aria arrive ..." and
    # "approved by Aria staff" are policy
    re.compile(r'\b(?:(?:has|have)\s+(?:\w+\s+)?been|was|is)' + _ADVERBS + r'\s+(?:' + _DONE
               + r")\s+(?:\w+\s+){0,3}?by\s+Aria\b"
               r"(?!['’]s)(?!\s+(?:staff|team|support|agents?|people|employees)\b)", re.I),
)
# a claim word right after one of these is a condition or a description of policy, not a claim
_CONDITION = re.compile(r'\b(?:once|when|after|if|until|before|as soon as|unless|whenever)\s+$', re.I)
# Where text may be released. A line break alone is NOT a boundary (a model can write
# "I have\nrefunded ..."): a sentence ends at . ! ? : (plus closing quotes/brackets) followed by
# whitespace, or a line break ends a line when the next line starts a list item.
_BOUNDARY = re.compile(r'(?<=[.!?:])["\'”’)\]]*\s+|\n+(?=[ \t]*(?:[-*•]|\d+[.)])[ \t])')
_SENTENCE_END = re.compile(r'[.!?]["\'”’)\]]*\s*$')


def claims_action(sentence):
    """True if `sentence` says Aria took (or will take) an action on the user's behalf."""
    for pattern in _CLAIMS:
        for match in pattern.finditer(sentence):
            if not _CONDITION.search(sentence[:match.start()]):
                return True
    return False


class ActionClaimFilter:
    """Feed it the model's text pieces; it returns what is safe to show, a sentence at a time."""

    def __init__(self):
        self._buffer = ''
        self._previous = ''  # the last released piece, when it did not end a sentence
        self.replaced = False

    def feed(self, text):
        self._buffer += text
        released = []
        while True:
            match = _BOUNDARY.search(self._buffer)
            if match is None:
                break
            sentence, self._buffer = self._buffer[:match.end()], self._buffer[match.end():]
            released.append(self._checked(sentence))
        return ''.join(released)

    def flush(self):
        """The rest of the text once the stream ended (an unfinished last sentence is checked too)."""
        rest, self._buffer = self._buffer, ''
        return self._checked(rest) if rest else ''

    def _checked(self, sentence):
        # a piece released at a list break or colon is checked again together with the next one,
        # so a claim can't straddle a boundary
        context, self._previous = self._previous + sentence, ('' if _SENTENCE_END.search(sentence) else sentence)
        if not claims_action(context):
            return sentence
        self._previous = ''
        if self.replaced:
            return ''
        self.replaced = True
        return NO_ACTIONS_LINE + sentence[len(sentence.rstrip()):]  # keep the space before the next sentence
