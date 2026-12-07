"""Keeps the guest order link's secret out of every log.

The guest order link /orders/guest/<id>/<hmac>/ is a bearer secret (orders/links.py): anyone with
it sees the order. Django logs the request path on errors ("Internal Server Error: /orders/guest/..")
and a traceback can quote it, so the settings LOGGING console handler and gunicorn's error log
(gunicorn.conf.py) both run records through RedactingFilter. The order id stays, for support.
The email-verification link /verify-email/<token>/ is redacted the same way (its token
confirms an address, so it must not be replayable from a log).

No Django imports: gunicorn.conf.py loads this before Django is set up.
"""
import logging
import re

GUEST_LINK_SECRET = re.compile(r'(/orders/guest/\d+/)[^/?#\s"\']+')
# the email-verification link (accounts/verification.py) carries a bearer token too
VERIFY_LINK_SECRET = re.compile(r'(/verify-email/)[^/?#\s"\']+')


def redact(value):
    if not isinstance(value, str):
        return value
    value = GUEST_LINK_SECRET.sub(r'\g<1>[redacted]', value)
    return VERIFY_LINK_SECRET.sub(r'\g<1>[redacted]', value)


class RedactingFilter(logging.Filter):
    """Removes the guest-link secret from a log record: the message, its %-format arguments, the
    traceback and the stack info. Attach it to handlers so records from child loggers are covered."""

    def filter(self, record):
        record.msg = redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(redact(arg) for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {key: redact(arg) for key, arg in record.args.items()}
        if record.exc_info and not record.exc_text:
            # Formatter.format renders the traceback after filters run; render it now so it is redacted
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True
