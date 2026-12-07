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

_CLAIMS = (
    # "I have refunded", "I've cancelled", "I just processed", "I went ahead and changed", "I updated"
    re.compile(r"\bI(?:\s*['’]ve|\s+have|\s+had)?" + _ADVERBS + r'\s+(?:' + _DONE + r')\b'),
    # "we have issued", "we've cancelled", "we just refunded" (simple "we refund ..." is policy talk)
    re.compile(r"\b[Ww]e(?:\s*['’]ve|\s+have|\s+just|\s+went ahead and|\s+have gone ahead and)" + _ADVERBS
               + r'\s+(?:' + _DONE + r')\b'),
    # "I'll cancel", "I will refund", "I'm going to change", "let me cancel"
    re.compile(r"\b(?:I\s*['’]ll|I\s+will|I\s*['’]m\s+going\s+to|I\s+am\s+going\s+to|[Ll]et\s+me)"
               r"(?:\s+(?:now|just|also|go ahead and|right away))*\s+(?:" + _DO + r')\b'),
    # "... has been cancelled by me / by Aria"
    re.compile(r'\b(?:' + _DONE + r")\s+(?:\w+\s+){0,3}?by\s+(?:me|Aria)\b(?!['’]s)"),
)
# a claim word right after one of these is a condition or a description of policy, not a claim
_CONDITION = re.compile(r'\b(?:once|when|after|if|until|before|as soon as|unless|whenever)\s+$', re.I)
# a sentence ends at . ! ? (plus closing quotes/brackets) followed by space, or at a line break
_BOUNDARY = re.compile(r'(?<=[.!?])["\'”’)\]]*\s+|\n+')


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
        if not claims_action(sentence):
            return sentence
        if self.replaced:
            return ''
        self.replaced = True
        return NO_ACTIONS_LINE + sentence[len(sentence.rstrip()):]  # keep the space before the next sentence
