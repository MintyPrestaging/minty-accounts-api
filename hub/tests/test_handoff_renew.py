"""``POST /api/handoff/renew`` (2026-12-24): Petty Cash web and Payment Request web swap their 30-minute
module token for a fresh one shortly before it runs out - only while the Minty sign-in behind it is open, and without
counting as activity, so the app still signs out when Minty does (Phase 9's S1/S2)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from django.conf import settings
from django.contrib.sessions.models import Session
from django.test import Client
from minty_db.models import Entity, User, UserEntity

from hub import handoffs
from hub.session_store import session_key_for
from hub.tests.test_handoffs import HUB, ONB, PAY, PETTY, login, shop  # noqa: F401 - shop is the fixture

RENEW = "/api/handoff/renew"


def signed_in(user: User) -> str:
    """A signed-in sign-in (its session row) for ``user``; its sid."""
    sid = f"sid-{uuid.uuid4().hex}"
    login(Client(), user, sid=sid)
    return sid


def module_token(shop, signin: str, /, *, user=None, minutes: int | None = None, **overrides) -> str:  # noqa: F811
    """A Petty Cash module token for the sign-in ``signin``; ``minutes`` left and any claim ``overrides``."""
    user = user or shop["owner"]
    token = handoffs.module_token(None, user.id, shop["entity"].id, "t-1", "admin", False, True, sid=signin)
    if minutes is None and not overrides:
        return token
    claims = jwt.decode(token, settings.SECRET_KEY, algorithms=["HS256"])
    if minutes is not None:
        claims["exp"] = datetime.now(UTC) + timedelta(minutes=minutes)
    claims.update(overrides)
    return jwt.encode(claims, settings.SECRET_KEY, algorithm="HS256")


def renew(token: str | None, origin: str | None = PETTY):
    headers = {}
    if token is not None:
        headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    if origin is not None:
        headers["HTTP_ORIGIN"] = origin
    return Client().post(RENEW, "{}", content_type="application/json", **headers)


def decoded(resp) -> dict:
    return jwt.decode(resp.json()["token"], settings.SECRET_KEY, algorithms=["HS256"])


def test_an_open_sign_in_gets_a_fresh_token_for_the_same_company_and_sign_in(shop):  # noqa: F811
    sid = signed_in(shop["owner"])
    resp = renew(module_token(shop, sid, minutes=1))
    assert resp.status_code == 200
    assert resp["Access-Control-Allow-Origin"] == PETTY
    assert resp["Cache-Control"] == "no-store"
    fresh = decoded(resp)
    assert fresh["sid"] == sid and fresh["user_id"] == str(shop["owner"].id)
    assert fresh["entity_id"] == str(shop["entity"].id) and fresh["module"] == handoffs.MODULE_TOKEN_CLAIM
    left = fresh["exp"] - datetime.now(UTC).timestamp()
    assert 29 * 60 < left <= 30 * 60


def test_the_role_and_modules_are_read_again_not_copied_from_the_old_token(shop):  # noqa: F811
    sid = signed_in(shop["owner"])
    shop["modules"]("PETTY_CASH", "PAYMENT_REQUEST")
    fresh = decoded(renew(module_token(shop, sid, role="cashier", billing_enabled=False)))
    assert fresh["role"] == "admin" and fresh["billing_enabled"] is True and fresh["petty_cash_enabled"] is True


def test_renewing_is_not_activity_the_idle_limit_does_not_move(shop):  # noqa: F811
    sid = signed_in(shop["owner"])
    key = session_key_for(sid)
    soon = datetime.now(UTC) + timedelta(minutes=5)
    Session.objects.filter(session_key=key).update(expire_date=soon)
    assert renew(module_token(shop, sid)).status_code == 200
    assert Session.objects.get(session_key=key).expire_date == soon


@pytest.mark.parametrize("how", ["signed_out", "idle"])
def test_an_ended_sign_in_gets_no_token_and_says_session_expired(shop, how):  # noqa: F811
    sid = signed_in(shop["owner"])
    rows = Session.objects.filter(session_key=session_key_for(sid))
    if how == "signed_out":
        rows.delete()
    else:
        rows.update(expire_date=datetime.now(UTC) - timedelta(seconds=1))
    resp = renew(module_token(shop, sid))
    assert resp.status_code == 401
    assert resp.json()["reason"] == "session_expired"
    assert resp["Access-Control-Allow-Origin"] == PETTY


def test_another_persons_sign_in_does_not_renew_this_token(shop):  # noqa: F811
    sid = signed_in(shop["stranger"])
    assert renew(module_token(shop, sid)).status_code == 401


@pytest.mark.parametrize("token", [
    None, "not-a-jwt",
    "expired", "no_sid", "onboarding", "wrong_key", "no_entity",
])
def test_anything_but_a_live_module_token_with_a_sid_is_refused(shop, token):  # noqa: F811
    sid = signed_in(shop["owner"])
    sent = {
        None: None, "not-a-jwt": "not-a-jwt",
        "expired": module_token(shop, sid, minutes=-5),
        "no_sid": module_token(shop, sid, sid=""),
        "onboarding": handoffs.onboarding_token(shop["owner"].id, sid),
        "wrong_key": jwt.encode(jwt.decode(module_token(shop, sid), settings.SECRET_KEY, algorithms=["HS256"]),
                                "another-secret-another-secret-another", algorithm="HS256"),
        "no_entity": module_token(shop, sid, entity_id=""),
    }[token]
    resp = renew(sent)
    assert resp.status_code == 401
    assert "token" not in resp.json()
    assert "reason" not in resp.json()


@pytest.mark.parametrize("origin", [None, "https://evil.example", "https://my.example"])
def test_only_the_two_apps_may_renew(shop, origin):  # noqa: F811
    sid = signed_in(shop["owner"])
    resp = renew(module_token(shop, sid), origin=origin)
    assert resp.status_code == 403
    assert "token" not in resp.json()


def test_payment_request_web_gets_a_fresh_token_like_its_entry_mints(shop):  # noqa: F811
    sid = signed_in(shop["owner"])
    shop["modules"]("PAYMENT_REQUEST")
    resp = renew(module_token(shop, sid, minutes=1), origin=PAY)
    assert resp.status_code == 200
    assert resp["Access-Control-Allow-Origin"] == PAY
    fresh = decoded(resp)
    assert fresh["sid"] == sid and fresh["entity_id"] == str(shop["entity"].id)
    assert fresh["billing_enabled"] is True and fresh["petty_cash_enabled"] is False
    assert 29 * 60 < fresh["exp"] - datetime.now(UTC).timestamp() <= 30 * 60


def test_the_origin_decides_which_module_must_be_on(shop):  # noqa: F811
    sid = signed_in(shop["owner"])
    token = module_token(shop, sid)
    shop["modules"]("PETTY_CASH")
    assert renew(token, origin=PAY).status_code == 403
    assert renew(token, origin=PETTY).status_code == 200
    shop["modules"]("PAYMENT_REQUEST")
    assert renew(token, origin=PETTY).status_code == 403
    assert renew(token, origin=PAY).status_code == 200


def test_payment_request_web_refuses_a_non_member_and_an_archived_company(shop):  # noqa: F811
    shop["modules"]("PAYMENT_REQUEST")
    sid = signed_in(shop["owner"])
    token = module_token(shop, sid)
    Entity.objects.filter(id=shop["entity"].id).update(archived_at=datetime.now(UTC))
    assert renew(token, origin=PAY).status_code == 403
    Entity.objects.filter(id=shop["entity"].id).update(archived_at=None)
    stranger_sid = signed_in(shop["stranger"])
    assert renew(module_token(shop, stranger_sid, user=shop["stranger"]), origin=PAY).status_code == 403


@pytest.mark.parametrize("origin", [PETTY, PAY])
def test_an_unapproved_membership_gets_no_token_from_either_app(shop, origin):  # noqa: F811
    shop["modules"]("PETTY_CASH", "PAYMENT_REQUEST")
    sid = signed_in(shop["owner"])
    token = module_token(shop, sid)
    UserEntity.objects.filter(user_id=shop["owner"].id, entity_id=shop["entity"].id).update(approved=False)
    resp = renew(token, origin=origin)
    assert resp.status_code == 403
    assert "token" not in resp.json()


def test_payment_request_preflight_names_its_origin(shop):  # noqa: F811
    pre = Client().options(RENEW, HTTP_ORIGIN=PAY)
    assert pre.status_code == 204 and pre["Access-Control-Allow-Origin"] == PAY


def test_a_company_the_person_may_no_longer_open_gets_no_token(shop):  # noqa: F811
    sid = signed_in(shop["owner"])
    token = module_token(shop, sid)
    shop["modules"]()  # Petty Cash switched off
    assert renew(token).status_code == 403
    shop["modules"]("PETTY_CASH")
    Entity.objects.filter(id=shop["entity"].id).update(status="onboarding")
    assert renew(token).status_code == 403
    Entity.objects.filter(id=shop["entity"].id).update(status="connected", archived_at=datetime.now(UTC))
    assert renew(token).status_code == 403


def test_a_person_switched_off_gets_no_token(shop):  # noqa: F811
    sid = signed_in(shop["owner"])
    User.objects.filter(id=shop["owner"].id).update(approved=False)
    assert renew(module_token(shop, sid)).status_code == 401


def test_renew_is_a_post_with_a_preflight(shop):  # noqa: F811
    pre = Client().options(RENEW, HTTP_ORIGIN=PETTY)
    assert pre.status_code == 204 and pre["Access-Control-Allow-Origin"] == PETTY
    assert "Authorization" in pre["Access-Control-Allow-Headers"]
    assert Client().get(RENEW, HTTP_ORIGIN=PETTY).status_code == 405


def test_a_refusal_is_one_info_line_with_its_reason_and_no_django_warning(shop, caplog):  # noqa: F811
    sid = signed_in(shop["owner"])
    Session.objects.filter(session_key=session_key_for(sid)).delete()
    with caplog.at_level("INFO"):
        assert renew(module_token(shop, sid)).status_code == 401
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
    refusals = [r.getMessage() for r in caplog.records if "token renewal refused" in r.getMessage()]
    assert refusals == ["token renewal refused (401): its sign-in has ended"]


def test_the_token_is_never_logged(shop, caplog):  # noqa: F811
    sid = signed_in(shop["owner"])
    old = module_token(shop, sid)
    resp = renew(old)
    text = caplog.text
    assert old not in text and resp.json()["token"] not in text and sid not in text


# ---- the hub and onboarding (2026-12-25: they reloaded on a lapsed token) ----------------------


def test_the_hub_renews_its_company_token_with_the_company_read_again(shop):  # noqa: F811
    sid = signed_in(shop["owner"])
    shop["modules"]("PETTY_CASH", "PAYMENT_REQUEST")
    resp = renew(module_token(shop, sid, minutes=1, role="cashier", billing_enabled=False), origin=HUB)
    assert resp.status_code == 200
    assert resp["Access-Control-Allow-Origin"] == HUB
    fresh = decoded(resp)
    assert fresh["sid"] == sid and fresh["entity_id"] == str(shop["entity"].id)
    assert fresh["role"] == "admin" and fresh["billing_enabled"] is True and fresh["petty_cash_enabled"] is True
    assert 29 * 60 < fresh["exp"] - datetime.now(UTC).timestamp() <= 30 * 60


def test_the_hub_renews_its_entity_list_token_with_no_company(shop):  # noqa: F811
    sid = signed_in(shop["owner"])
    resp = renew(module_token(shop, sid, entity_id="", role="", xero_org_id=""), origin=HUB)
    assert resp.status_code == 200
    fresh = decoded(resp)
    assert fresh["entity_id"] == "" and fresh["role"] == "" and fresh["xero_org_id"] == ""
    assert fresh["sid"] == sid and fresh["module"] == handoffs.MODULE_TOKEN_CLAIM


def test_the_hub_refuses_a_company_the_person_may_no_longer_open(shop):  # noqa: F811
    sid = signed_in(shop["owner"])
    token = module_token(shop, sid)
    UserEntity.objects.filter(user_id=shop["owner"].id, entity_id=shop["entity"].id).update(approved=False)
    assert renew(token, origin=HUB).status_code == 403
    UserEntity.objects.filter(user_id=shop["owner"].id, entity_id=shop["entity"].id).update(approved=True)
    Entity.objects.filter(id=shop["entity"].id).update(archived_at=datetime.now(UTC))
    assert renew(token, origin=HUB).status_code == 403
    stranger_sid = signed_in(shop["stranger"])
    assert renew(module_token(shop, stranger_sid, user=shop["stranger"]), origin=HUB).status_code == 403


@pytest.mark.parametrize("origin", [HUB, ONB])
def test_an_ended_sign_in_renews_nothing_for_the_hub_or_onboarding(shop, origin):  # noqa: F811
    sid = signed_in(shop["owner"])
    token = module_token(shop, sid) if origin == HUB else handoffs.onboarding_token(shop["owner"].id, sid)
    Session.objects.filter(session_key=session_key_for(sid)).delete()
    resp = renew(token, origin=origin)
    assert resp.status_code == 401
    assert resp.json()["reason"] == "session_expired"
    assert "token" not in resp.json()


def test_onboarding_renews_its_onboarding_token(shop):  # noqa: F811
    sid = signed_in(shop["owner"])
    resp = renew(handoffs.onboarding_token(shop["owner"].id, sid), origin=ONB)
    assert resp.status_code == 200
    assert resp["Access-Control-Allow-Origin"] == ONB
    fresh = decoded(resp)
    assert fresh["scope"] == "onboarding" and fresh["sid"] == sid and fresh["user_id"] == str(shop["owner"].id)
    assert "module" not in fresh and "entity_id" not in fresh
    assert 29 * 60 < fresh["exp"] - datetime.now(UTC).timestamp() <= 30 * 60


@pytest.mark.parametrize("token", ["module", "no_sid", "expired", "another_person"])
def test_onboarding_renews_only_a_live_onboarding_token_of_its_own_sign_in(shop, token):  # noqa: F811
    sid = signed_in(shop["owner"])
    stranger_sid = signed_in(shop["stranger"])
    now = datetime.now(UTC)
    sent = {
        "module": module_token(shop, sid),
        "no_sid": handoffs.onboarding_token(shop["owner"].id, ""),
        "expired": jwt.encode({"user_id": str(shop["owner"].id), "scope": "onboarding", "sid": sid,
                               "iat": now - timedelta(hours=1), "exp": now - timedelta(minutes=5)},
                              settings.SECRET_KEY, algorithm="HS256"),
        "another_person": handoffs.onboarding_token(shop["owner"].id, stranger_sid),
    }[token]
    resp = renew(sent, origin=ONB)
    assert resp.status_code == 401
    assert "token" not in resp.json()


def test_an_onboarding_token_renews_nowhere_but_onboarding(shop):  # noqa: F811
    sid = signed_in(shop["owner"])
    token = handoffs.onboarding_token(shop["owner"].id, sid)
    for origin in (HUB, PETTY, PAY):
        assert renew(token, origin=origin).status_code == 401


@pytest.mark.parametrize("origin", [HUB, ONB])
def test_the_hub_and_onboarding_preflights_name_their_origin(shop, origin):  # noqa: F811
    pre = Client().options(RENEW, HTTP_ORIGIN=origin)
    assert pre.status_code == 204 and pre["Access-Control-Allow-Origin"] == origin
