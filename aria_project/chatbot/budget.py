"""Site-wide daily cap on chat-model calls (cost guardrail; docs/deploy.md "Keeping Azure costs low").

Every call to the chat model, policy answers (chatbot/views.py) and AI wording of catalogue answers
(assistant/views.py), first takes one of ARIA_LLM_DAILY_CALLS slots for the current UTC day. With
no slot left, or with ARIA_LLM_PROVIDER=off, nothing is sent to the model and consent is not asked:
policy questions get the cited source excerpts with a note, catalogue answers keep their facts.

    mode()       'on' | 'off' (provider off) | 'paused' (today's cap used up)
    reserve()    take one call for today; False when the cap is reached (the caller must not call)
    calls_today()

Counting is global across processes and replicas because it lives in the shared cache
(DatabaseCache in production, settings.CACHES). The cache's incr() is read-then-write (Django's
BaseCache.incr; docs/deploy.md "Shared cache"), so it is not used for this count. Instead each call
claims slot n with cache.add('llm-calls:<day>:<n>'): add() is atomic (DatabaseCache relies on the
table's primary key, locmem on its lock), so two replicas can never claim the same slot and at most
ARIA_LLM_DAILY_CALLS calls are made per UTC day. A "next" hint only says where to start looking
(it only ever moves up); a stale or lost hint costs extra add() attempts, not an extra call. Keys
live two days. Two limits: the cap is site-wide only with a shared cache (locmem without DEBUG
makes it per process), and DatabaseCache culling past MAX_ENTRIES can delete slot keys that add()
then claims again, so on a busy cache the day's total can go somewhat over the cap.

The day is the UTC date (same as the per-account ARIA_CHAT_DAILY_LIMIT), so the cap resets at
00:00 UTC, which is 16:00 or 17:00 the previous evening in Vancouver.
"""
import datetime
import logging

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

OFF = 'off'
KEY_TTL = 2 * 24 * 60 * 60


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _day():
    return _now().date().isoformat()


def _slot_key(day, n):
    return f'llm-calls:{day}:{n}'


def _next_key(day):
    return f'llm-calls:{day}:next'


def _cap():
    return max(0, int(settings.ARIA_LLM_DAILY_CALLS))


def model_enabled():
    return settings.ARIA_LLM_PROVIDER != OFF


def calls_today():
    """Calls taken today (from the hint: exact unless the hint was culled or raced)."""
    return min(cache.get(_next_key(_day())) or 0, _cap())


def exhausted():
    """True when today's cap is (very probably) used up. reserve() is the authoritative check."""
    cap = _cap()
    return cap == 0 or (cache.get(_next_key(_day())) or 0) >= cap


def mode():
    if not model_enabled():
        return 'off'
    return 'paused' if exhausted() else 'on'


def _raise_hint(day, value):
    """Move the "next" hint up to `value`, never down: a process that started from an old hint and
    found a low free slot must not undo another process's progress (read, then write if larger;
    a lost race only leaves the hint low, which costs extra add() attempts, never a call)."""
    if (cache.get(_next_key(day)) or 0) < value:
        cache.set(_next_key(day), value, timeout=KEY_TTL)


def reserve():
    """Take one chat-model call for today. True: the caller may make exactly one model call."""
    cap = _cap()
    day = _day()
    start = min(max(0, cache.get(_next_key(day)) or 0), cap)
    for n in range(start, cap):
        if cache.add(_slot_key(day, n), 1, timeout=KEY_TTL):
            _raise_hint(day, n + 1)
            if n + 1 == cap:
                # the day's last call: logged once (docs/deploy.md weekly checklist)
                logger.warning('daily chat-model cap reached: %s calls on %s UTC; '
                               'AI answers paused until 00:00 UTC', cap, day)
            return True
    if cap:
        cache.set(_next_key(day), cap, timeout=KEY_TTL)
    return False
