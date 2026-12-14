"""The front door - Flask's ``auth/routes/home.py``, ``register.py``, ``dashboard.py`` and
Flask-Login's ``login_required`` (Phase 6 of the Flask retirement, 2026-11-06).

- ``GET /``: signed in, ``next`` when it is a path on this site, else the company list
  (``/entity``); otherwise minty-web's sign-in page with ``next`` (where the person was being
  sent), ``expired=1`` when the door said so, and anything flashed on the way. The apps' "Your
  session has expired" pop-up sends the person here with their hand-off as ``next`` (2026-11-19).
- ``GET /register``: sign-up is minty-web's ``/signup``; nothing is made here.
- ``GET /index``: the company list (old links and redirects still name it).
- ``signed_in_or_door(request)``: Flask-Login's gate - the signed-in person, or a redirect to ``/``
  with ``next`` (this request's path and query) and "Please log in to access this page." (info) -
  or, when the cookie names a sign-in that has ended (``sign_in_ended``: 60 minutes without
  activity, signed out), ``expired=1`` instead of the message: the sign-in page then says "Your
  session has expired" (2026-11-19).
  An email's link carries ``for=`` (``hub/recipient.py``, 2026-12-14): nobody signed in - the
  sign-in page with that person's email filled in; someone else signed in - minty-web's
  "This email was sent to ..." choice instead of the page; the same person - on, as before.
"""

from __future__ import annotations

from urllib.parse import urlencode

from django.http import HttpRequest, HttpResponse, HttpResponseNotAllowed, HttpResponseRedirect
from minty_db.models import User

from hub.links import hub_login_url
from hub.recipient import address_of, recipient_of, switch_page
from hub.session import flash, refresh_presence, safe_internal_path, sign_in_ended, signed_in_user

LOGIN_MESSAGE = "Please log in to access this page."


def signed_in_or_door(request: HttpRequest) -> tuple[HttpResponse | None, User | None]:
    user = signed_in_user(request)
    recipient = recipient_of(request)
    if user is not None:
        if recipient is not None and recipient.id != user.id:
            return switch_page(request, address_of(recipient), user, request.get_full_path()), None
        refresh_presence(request, user)
        return None, user
    if recipient is not None:
        # An email's link with nobody signed in: the sign-in page for the person it was sent to.
        expired = sign_in_ended(request)
        if not expired:
            flash(request, LOGIN_MESSAGE, "info")
        return HttpResponseRedirect(hub_login_url(request, next_path=request.get_full_path(),
                                                  email=address_of(recipient), expired=expired)), None
    query = {"next": request.get_full_path()}
    if sign_in_ended(request):
        # An app renewing its token after the hub sign-in ended (60 idle minutes, or signed out):
        # the sign-in page says "Your session has expired" (2026-11-19) - and only that.
        query["expired"] = "1"
    else:
        flash(request, LOGIN_MESSAGE, "info")
    return HttpResponseRedirect("/?" + urlencode(query)), None


def home(request: HttpRequest) -> HttpResponse:
    if request.method not in ("GET", "HEAD"):
        return HttpResponseNotAllowed(["GET"])
    if signed_in_user(request) is not None:
        # Signed in already (again, in another tab): straight on to ``next``, else the list.
        return HttpResponseRedirect(safe_internal_path(request.GET.get("next")) or "/entity")
    return HttpResponseRedirect(hub_login_url(request, next_path=request.GET.get("next"),
                                              expired=request.GET.get("expired") == "1"))


def register(request: HttpRequest) -> HttpResponse:
    if request.method not in ("GET", "HEAD", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])
    return HttpResponseRedirect(hub_login_url(request, mode="signup"))


def index(request: HttpRequest) -> HttpResponse:
    if request.method not in ("GET", "HEAD"):
        return HttpResponseNotAllowed(["GET"])
    early, _user = signed_in_or_door(request)
    return early or HttpResponseRedirect("/entity")


def invitation_accept_page(request: HttpRequest, token: str) -> HttpResponse:
    """``GET /invitation/accept/<token>``: the invitation email's link, bounced to the hub's sign-in
    page for that address (the code sign-in then accepts it). A used or expired link says so on
    the sign-in page; someone else signed in is never accepted as the invitee: they are offered
    the choice every email link offers (``hub/recipient.py``) - sign in as the invited address, or
    stay - and never signed out unasked (2026-12-14)."""
    from datetime import UTC, datetime

    from minty_db.models import Invitation

    if request.method not in ("GET", "HEAD"):
        return HttpResponseNotAllowed(["GET"])
    invitation = Invitation.objects.filter(token=token, status="pending").first()
    if invitation is None:
        flash(request, "This invitation doesn't work anymore — it may have already been used.", "warning")
        return HttpResponseRedirect("/")
    if invitation.expires_at is not None and datetime.now(UTC) > invitation.expires_at:
        Invitation.objects.filter(id=invitation.id).update(status="expired")
        flash(request, "This invitation has expired — please ask for a new one.", "warning")
        return HttpResponseRedirect("/")
    user = signed_in_user(request)
    if user is not None:
        invited = invitation.email.strip().lower()
        owned = {(v or "").strip().lower() for v in (user.email, user.xero_email, user.username)} - {""}
        if invited not in owned:
            return switch_page(request, invitation.email, user, request.get_full_path())
    return HttpResponseRedirect(hub_login_url(
        request, invite=token, email=invitation.email, first_name=(request.GET.get("fn") or "").strip(),
        last_name=(request.GET.get("ln") or "").strip()))
