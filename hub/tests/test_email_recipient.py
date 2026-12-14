"""Email buttons check WHO is signed in, not only THAT someone is (``hub/recipient.py``,
2026-12-14): the ``for=`` hint on a hand-off, the switch choice, and the invitation link making
the same choice."""

from __future__ import annotations

import logging
import uuid
from urllib.parse import parse_qs, urlsplit

import pytest
from django.conf import settings
from django.test import Client
from minty_db.models import User

from hub import recipient
from hub.tests.test_email_signin import ask, follow_handoff, invited, verify  # noqa: F401 (fixture)
from hub.tests.test_handoffs import HUB, landing, login, shop  # noqa: F401 (fixture)
from hub.tests.test_public_and_transport import make_user

# Minted once with Django's signing; subscription-api's test pins the same string. A change of
# salt or format on either side breaks one of the two.
GOLDEN_KEY = "golden-email-hint-key"
GOLDEN_USER = "00000000-0000-4000-8000-000000000001"
GOLDEN_HINT = ("eyJ1IjoiMDAwMDAwMDAtMDAwMC00MDAwLTgwMDAtMDAwMDAwMDAwMDAxIn0:1xd1WF:"
               "xVTfC6Yxb_fZPzQTpex5ZG5LxM1ER_i6OJDRx_N68k8")
NEXT = "/subscription/subscriptions/incoming"


def link(user):
    return f"/handoff/minty-web?next=%2Fsubscription%2Fsubscriptions%2Fincoming&for={recipient.sign_recipient(user.id)}"


def switch_key(resp):
    parts = urlsplit(resp["Location"])
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == HUB + "/login/switch", resp["Location"]
    query = parse_qs(parts.query)
    assert set(query) == {"m"}, query  # no address, no token: only the parked choice's key
    return query["m"][0]


def login_query(resp):
    parts = urlsplit(resp["Location"])
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == HUB + "/login", resp["Location"]
    return parse_qs(parts.query)


@pytest.fixture
def pair(shop):  # noqa: F811
    return shop["owner"], make_user("bee@test.com")


def test_the_hint_reads_the_format_subscription_api_signs(db, settings):
    settings.SECRET_KEY = GOLDEN_KEY
    User.objects.create(id=uuid.UUID(GOLDEN_USER), email="golden@test.com", username="golden@test.com",
                        password="x", first_name="G", last_name="H", approved=True)
    assert str(recipient.read_recipient(GOLDEN_HINT).id) == GOLDEN_USER
    assert recipient.RECIPIENT_SALT == "minty-email-recipient" and recipient.HINT_PARAM == "for"


def test_the_same_person_goes_straight_to_the_page(pair):
    owner, _bee = pair
    query = landing(login(Client(), owner).get(link(owner)), HUB)
    assert query["next"] == [NEXT]


def test_someone_else_signed_in_is_offered_the_choice_and_stays_signed_in(pair):
    owner, bee = pair
    client = login(Client(), owner)
    key = switch_key(client.get(link(bee)))
    answer = Client().get("/auth/switch", {"m": key}, HTTP_ORIGIN=HUB)
    assert answer.status_code == 200 and answer["Cache-Control"] == "no-store"
    assert answer["Access-Control-Allow-Origin"] == HUB
    assert answer.json() == {"to_email": "bee@test.com", "you_email": "owner@test.com"}
    assert client.get("/")["Location"] == "/entity"  # still signed in as the owner


def test_nobody_signed_in_opens_the_sign_in_page_for_that_person(pair):
    _owner, bee = pair
    query = login_query(Client().get(link(bee)))
    assert query["email"] == ["bee@test.com"] and query["next"] == [link(bee)]


def test_sign_in_as_them_signs_out_and_goes_back_to_the_link_then_on_to_the_page(pair):
    owner, bee = pair
    client = login(Client(), owner)
    key = switch_key(client.get(link(bee)))
    assert client.get("/auth/switch-account").status_code == 405
    assert client.post("/auth/switch-account", {"m": key}, HTTP_ORIGIN="https://evil.example").status_code == 403
    out = client.post("/auth/switch-account", {"m": key}, HTTP_ORIGIN=HUB)
    assert out["Location"] == link(bee)
    query = login_query(client.get(out["Location"]))  # signed out: the sign-in page for bee
    assert query["email"] == ["bee@test.com"]
    # bee signs in by code and lands where the email pointed
    assert ask(client, "bee@test.com", mode="login").status_code == 200
    verified = verify(client, "bee@test.com", next=query["next"][0])
    landed = client.get(follow_handoff(client, verified)["Location"])
    assert landing(landed, HUB)["next"] == [NEXT]
    # the choice is used up
    assert Client().get("/auth/switch", {"m": key}).status_code == 404


def test_a_used_or_forged_choice_signs_nobody_out(pair):
    owner, _bee = pair
    client = login(Client(), owner)
    out = client.post("/auth/switch-account", {"m": "forged"}, HTTP_ORIGIN=HUB)
    assert out["Location"] == "/" and client.get("/")["Location"] == "/entity"
    assert Client().get("/auth/switch", {"m": "forged"}).json() == {"message": "That link has run out. Open the email's button again."}


def test_a_forged_hint_is_logged_and_the_link_works_as_before(pair, caplog):
    owner, _bee = pair
    with caplog.at_level(logging.WARNING, logger="minty-accounts-api"):
        resp = login(Client(), owner).get("/handoff/minty-web?next=%2Fx&for=forged")
    assert landing(resp, HUB)["next"] == ["/x"]
    assert "recipient hint's signature did not verify" in caplog.text


def test_an_invitation_for_someone_else_offers_the_choice_instead_of_signing_out(invited):  # noqa: F811
    _company, invitation = invited
    other = make_user("other@test.com")
    client = login(Client(), other)
    key = switch_key(client.get(f"/invitation/accept/{invitation.token}?fn=Ivy&ln=Lee"))
    assert Client().get("/auth/switch", {"m": key}).json() == {"to_email": "invitee@test.com",
                                                               "you_email": "other@test.com"}
    assert client.get("/")["Location"] == "/entity"  # not signed out
    out = client.post("/auth/switch-account", {"m": key}, HTTP_ORIGIN=HUB)
    assert out["Location"] == f"/invitation/accept/{invitation.token}?fn=Ivy&ln=Lee"
    query = login_query(client.get(out["Location"]))
    assert query["invite"] == [invitation.token] and query["email"] == ["invitee@test.com"]


def test_the_choice_is_minty_webs_page(pair):
    owner, bee = pair
    location = login(Client(), owner).get(link(bee))["Location"]
    assert location.startswith(settings.MINTY_WEB_URL + "/login/switch?m=")
