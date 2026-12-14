"""Who an email was for, and the choice when someone else is signed in (2026-12-14).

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
  as before; someone else - ``switch_page``.
- **The choice.** ``switch_page`` parks ``{to, you, next}`` (``hub/parked.py``: a server-side row,
  so no address or invitation token sits in a URL) and sends the browser to minty-web's
  ``/login/switch?m=<key>``. That page reads the two addresses from ``GET /auth/switch``
  (``hub/public.py``) and offers "Sign in as <to>" - a form POST to ``/auth/switch-account``
  (``hub/handoffs.py``), which signs out and goes back to the email's link, now meeting nobody
  signed in - or "Stay as <you>", the company list.

The invitation link (``front_door.invitation_accept_page``) makes the same choice: it no longer
signs the other person out unasked.
"""

from __future__ import annotations

import logging
import uuid
from urllib.parse import urlencode

from django.conf import settings
from django.core import signing
from django.http import HttpRequest, HttpResponseRedirect
from minty_db.models import User

from hub.links import handoff_origin
from hub.parked import park, peek, redeem

logger = logging.getLogger("minty-accounts-api")

RECIPIENT_SALT = "minty-email-recipient"
HINT_PARAM = "for"
SWITCH_SALT = "email-switch"
SWITCH_MAX_AGE = 15 * 60
SWITCH_PAGE = "/login/switch"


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


def switch_page(request: HttpRequest, to_email: str, user: User, next_path: str) -> HttpResponseRedirect:
    """minty-web's "This email was sent to <to>. You're signed in as <you>." for ``next_path``."""
    key = park({"to": to_email, "you": address_of(user), "next": next_path}, salt=SWITCH_SALT,
               max_age=SWITCH_MAX_AGE)
    logger.info("Email link for another account opened while signed in as %s: offered the switch", user.id)
    origin = handoff_origin(request, "my", settings.MINTY_WEB_URL)
    return HttpResponseRedirect(f"{origin}{SWITCH_PAGE}?{urlencode({'m': key})}")


def peek_switch(key: str | None) -> dict | None:
    return peek(key, salt=SWITCH_SALT, max_age=SWITCH_MAX_AGE, what="Email switch") if key else None


def redeem_switch(key: str | None) -> dict | None:
    return redeem(key, salt=SWITCH_SALT, max_age=SWITCH_MAX_AGE, what="Email switch") if key else None
