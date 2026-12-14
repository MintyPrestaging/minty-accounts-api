"""Who an email was for (2026-12-14).

Every email button checks WHO is signed in, not only THAT someone is:

- **The hint.** subscription-api's buttons carry ``for=<signed>`` - ``{"u": <user id>}`` signed
  with Django's ``signing`` under ``RECIPIENT_SALT`` and the ``SECRET_KEY`` all five backends
  share (subscription-api's ``billing/services/notify.py`` ``recipient_hint`` signs the same way;
  a golden test in each repo pins the format). It names the account the email is about (the
  payer, the company's creator, a transfer's other party), not the mailbox it went to: a trial or
  a payment email can go to a business or billing address. Not a credential and never expires: it
  only stops an edited id from showing whose address a link was for.
- **The gate** (``front_door.signed_in_or_door``, so every hand-off GET): nobody signed in - the
  sign-in page with that person's email filled in and the link as ``next``; the same person - on,
  as before; someone else - signed out, then that same sign-in page. (A "This email was for
  someone else" page offering the choice lived for a few hours on 2026-12-14; the owner dropped it.)
  The invitation link (``front_door.invitation_accept_page``) signs someone else out the same way.
"""

from __future__ import annotations

import logging
import uuid

from django.core import signing
from django.http import HttpRequest
from minty_db.models import User

logger = logging.getLogger("minty-accounts-api")

RECIPIENT_SALT = "minty-email-recipient"
HINT_PARAM = "for"


def address_of(user: User) -> str:
    """The address an account is known by - subscription-api's ``recipient_for`` order."""
    return (user.email or user.xero_email or user.username or "").strip()


def sign_recipient(user_id) -> str:
    return signing.dumps({"u": str(user_id)}, salt=RECIPIENT_SALT)


def read_recipient(token: str | None) -> User | None:
    """The account a ``for=`` hint names, or None (no hint; a forged one or an unknown account is
    logged and then ignored - the link behaves as it did before hints)."""
    if not token:
        return None
    try:
        data = signing.loads(token, salt=RECIPIENT_SALT)
        user_id = uuid.UUID(str(data["u"]))
    except signing.BadSignature:
        logger.warning("Email link: the recipient hint's signature did not verify, ignored")
        return None
    except (KeyError, TypeError, ValueError):
        logger.warning("Email link: a signed recipient hint that names no user id, ignored")
        return None
    user = User.objects.filter(id=user_id).first()
    if user is None or not address_of(user):
        logger.warning("Email link: the recipient hint names no account with an address (%s), ignored", user_id)
        return None
    return user


def recipient_of(request: HttpRequest) -> User | None:
    return read_recipient(request.GET.get(HINT_PARAM))
