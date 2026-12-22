"""Minty's own team hidden from customers (the owner, 2026-12-21; ``minty_shared.staff``).

A person on ``@oliveandvinehk.com`` or ``@dailyminty.com`` - by ``email``, ``username`` or
``xero_email``, case ignored - is left out of a customer's member and invitation lists, is a 404 when
a customer acts on them by id, and is "Minty Support" with no email wherever a record names them. A
team viewer sees everything as before. Nothing stored changes.

The one exception (the owner, 2026-12-22): a team member who is the entity's subscriber
(``entities.subscriber_user_id``) is shown to that entity like anyone else - listed, acted on, named,
counted as an admin - until they stop being its subscriber."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from django.core import mail
from minty_db.models import Entity, EntityFunction, Invitation, User, UserEntity

from hub import invitations
from hub.tests.test_company import call, invite, member, users_page


def pending(entity, email, inviter, role="cashier"):
    return Invitation.objects.create(entity_id=entity.id, email=email, role=role, token=uuid.uuid4().hex,
                                     status="pending", invited_by=inviter.id,
                                     expires_at=datetime(2099, 1, 1, tzinfo=UTC))


@pytest.fixture
def team(shop):
    """Olive & Vine (a customer) with three of Minty's team on it - one by email, one by username
    only, one by Xero login only - and a pending invitation to a team address."""
    entity = shop["entity"]
    by_email = member(entity, "Support@DailyMinty.com", "admin")
    by_username = member(entity, "ops@test.com", "accountant", username="ops@OliveAndVineHK.com")
    User.objects.filter(id=by_username.id).update(email=None)
    by_username.refresh_from_db()
    by_xero = member(entity, "xero.helper@test.com", "cashier", xero_email="helper@dailyminty.com")
    staff_invite = pending(entity, "Help@DailyMinty.com", by_email)
    customer_invite = pending(entity, "friend@test.com", shop["admin"])
    return {**shop, "by_email": by_email, "by_username": by_username, "by_xero": by_xero,
            "staff_invite": staff_invite, "customer_invite": customer_invite}


CUSTOMERS = {"admin@test.com", "acc@test.com", "mgr@test.com", "cash@test.com"}


# ---- Users tab --------------------------------------------------------------------------------


def test_a_customer_never_sees_the_team_in_the_users_tab(team):
    page = users_page(team["admin"], team["entity"])
    assert {m["email"] for m in page["members"]} == CUSTOMERS
    assert [i["email"] for i in page["invitations"]] == ["friend@test.com"]


def test_a_customer_with_a_subdomain_or_lookalike_address_is_still_a_customer(team):
    lookalike = member(team["entity"], "x@mail.dailyminty.com", "admin")
    page = users_page(lookalike, team["entity"])
    assert "Support@DailyMinty.com" not in {m["email"] for m in page["members"]}
    assert "x@mail.dailyminty.com" in {m["email"] for m in users_page(team["admin"], team["entity"])["members"]}


def test_the_team_still_see_everyone(team):
    page = users_page(team["by_email"], team["entity"])
    assert {m["email"] for m in page["members"]} == CUSTOMERS | {"Support@DailyMinty.com", "ops@OliveAndVineHK.com",
                                                                 "xero.helper@test.com"}
    assert {i["email"] for i in page["invitations"]} == {"Help@DailyMinty.com", "friend@test.com"}
    # by a username or a Xero login alone, too
    assert len(users_page(team["by_username"], team["entity"])["members"]) == 7


# ---- acting on a team member by id ------------------------------------------------------------


@pytest.mark.parametrize("who", ["by_email", "by_username", "by_xero"])
def test_a_customer_acting_on_a_team_member_is_told_there_is_no_such_person(team, who):
    target = team[who]
    unknown = call("delete", f"/api/me/company/users/{uuid.uuid4()}", team["admin"], team["entity"].id)
    removed = call("delete", f"/api/me/company/users/{target.id}", team["admin"], team["entity"].id)
    changed = call("patch", f"/api/me/company/users/{target.id}", team["admin"], team["entity"].id,
                   {"role": "cashier"})
    assert unknown.status_code == 404
    assert (removed.status_code, removed.json()) == (404, unknown.json())
    assert (changed.status_code, changed.json()) == (404, unknown.json())
    assert UserEntity.objects.filter(user_id=target.id, entity_id=team["entity"].id).exists()


def test_the_team_still_change_and_remove_team_members(team):
    by_email, entity = team["by_email"], team["entity"]
    changed = call("patch", f"/api/me/company/users/{team['by_xero'].id}", by_email, entity.id, {"role": "shop_manager"})
    assert changed.status_code == 200, changed.json()
    removed = call("delete", f"/api/me/company/users/{team['by_username'].id}", by_email, entity.id)
    assert removed.status_code == 200, removed.json()


@pytest.mark.parametrize("verb", ["cancel", "resend"])
def test_a_customer_managing_a_team_invitation_finds_none(team, verb):
    resp = call("post", f"/api/me/company/invitations/{team['staff_invite'].id}/{verb}", team["admin"],
                team["entity"].id)
    assert (resp.status_code, resp.json()) == (404, {"error": "Hmm, I couldn't find that invitation."})
    assert str(Invitation.objects.get(id=team["staff_invite"].id).status) == "pending"


def test_the_team_still_manage_team_invitations(team):
    resp = call("post", f"/api/me/company/invitations/{team['staff_invite'].id}/cancel", team["by_email"],
                team["entity"].id)
    assert resp.status_code == 200, resp.json()


# ---- onboarding's invitation list -------------------------------------------------------------


@pytest.fixture
def wizard(team):
    """The same company still onboarding, set up by its (customer) admin."""
    EntityFunction.objects.get_or_create(function_code="PAYMENT_REQUEST",
                                         defaults={"id": uuid.uuid4(), "function_name": "Payment Request"})
    Entity.objects.filter(id=team["entity"].id).update(status="onboarding", subscriber_user_id=team["admin"].id)
    return team


def test_onboarding_hides_team_invitations_from_a_customer(wizard):
    from hub.tests.test_xero_disconnect_and_onboarding import onboard

    listed = onboard("get", "/api/onboarding/invite", wizard["admin"], entity_id=str(wizard["entity"].id))
    assert [i["email"] for i in listed.json()["invitations"]] == ["friend@test.com"]
    for verb in ("cancel", "resend"):
        resp = onboard("post", f"/api/onboarding/invite/{verb}", wizard["admin"],
                       {"invitation_id": str(wizard["staff_invite"].id)})
        assert (resp.status_code, resp.json()) == (404, {"error": "Invitation not found."})
    assert str(Invitation.objects.get(id=wizard["staff_invite"].id).status) == "pending"


def test_onboarding_shows_a_team_superuser_every_invitation(wizard):
    from hub.tests.test_xero_disconnect_and_onboarding import onboard

    User.objects.filter(id=wizard["by_email"].id).update(system_role="superadmin")
    listed = onboard("get", "/api/onboarding/invite", User.objects.get(id=wizard["by_email"].id),
                     entity_id=str(wizard["entity"].id))
    assert {i["email"] for i in listed.json()["invitations"]} == {"Help@DailyMinty.com", "friend@test.com"}


# ---- the entity list --------------------------------------------------------------------------


def test_the_entity_list_names_a_team_member_minty_support_to_a_customer(team, monkeypatch):
    from core import subscription_client
    from hub.tests.test_entities import get

    monkeypatch.setattr(subscription_client, "attention", lambda ids: {})
    entity = team["entity"]
    User.objects.filter(id=team["by_email"].id).update(first_name="Sam", last_name="Support")
    Entity.objects.filter(id=entity.id).update(last_accessed_by_user_id=team["by_email"].id,
                                               last_accessed_at=datetime.now(UTC), status="onboarding",
                                               subscriber_user_id=team["accountant"].id)

    def row(person):
        return next(e for e in get(person).json()["entities"] if e["id"] == str(entity.id))

    seen = row(team["admin"])
    assert (seen["last_accessed_by"], seen["setup_contact"]) == ("Minty Support", "Acc Member, acc@test.com")
    teammate = row(team["by_xero"])
    assert teammate["last_accessed_by"] == "Sam Support"
    # nothing stored changes
    assert Entity.objects.get(id=entity.id).last_accessed_by_user_id == team["by_email"].id


# ---- invitation mail --------------------------------------------------------------------------


def test_an_invitation_from_the_team_to_a_customer_says_minty_support(team):
    User.objects.filter(id=team["by_email"].id).update(first_name="Sam", last_name="Support")
    sent = invite(User.objects.get(id=team["by_email"].id), team["entity"], email="newcomer@test.com")
    assert sent.status_code == 201, sent.json()
    message, = mail.outbox
    assert "Minty Support" in message.body and "Sam Support" not in message.body


def test_an_invitation_from_the_team_to_the_team_names_the_inviter(team):
    User.objects.filter(id=team["by_email"].id).update(first_name="Sam", last_name="Support")
    sent = invite(User.objects.get(id=team["by_email"].id), team["entity"], email="colleague@dailyminty.com")
    assert sent.status_code == 201, sent.json()
    message, = mail.outbox
    assert "Sam Support" in message.body and "Minty Support" not in message.body


def test_an_invitation_from_a_customer_names_the_customer(team):
    invitations.reset_cooldowns()
    sent = invite(team["admin"], team["entity"], email="colleague@test.com")
    assert sent.status_code == 201, sent.json()
    assert "Ada Admin" in mail.outbox[0].body


# ---- inviting the team (the owner, 2026-12-21) ------------------------------------------------


@pytest.mark.parametrize("address", ["brand.new@dailyminty.com", "Support@DailyMinty.com", "help@dailyminty.com",
                                     "OPS@oliveandvinehk.com"])
def test_a_customer_cannot_invite_the_team_and_learns_nothing(team, address):
    """A new team address, a team member already in, a pending team invitation: one answer."""
    before = Invitation.objects.count()
    resp = invite(team["admin"], team["entity"], email=address)
    assert (resp.status_code, resp.json()) == (400, {"error": invitations.TEAM_ADDRESS_REFUSED})
    assert Invitation.objects.count() == before and not mail.outbox


def test_the_team_still_invite_the_team(team):
    resp = invite(team["by_email"], team["entity"], email="brand.new@dailyminty.com")
    assert resp.status_code == 201, resp.json()


def test_onboarding_refuses_a_customer_inviting_the_team(wizard):
    from hub.tests.test_xero_disconnect_and_onboarding import onboard

    resp = onboard("post", "/api/onboarding/invite", wizard["admin"],
                   {"entity_id": str(wizard["entity"].id), "email": "brand.new@dailyminty.com", "role": "cashier",
                    "first_name": "New", "last_name": "Person"})
    assert (resp.status_code, resp.json()) == (400, {"error": invitations.TEAM_ADDRESS_REFUSED})


# ---- the last admin (the owner, 2026-12-21) ---------------------------------------------------


def test_a_team_admin_is_not_the_customers_other_admin(team):
    """The customer's only admin can't be removed or demoted while only a team admin would remain."""
    by_email, entity, admin = team["by_email"], team["entity"], team["admin"]
    removed = call("delete", f"/api/me/company/users/{admin.id}", by_email, entity.id)
    demoted = call("patch", f"/api/me/company/users/{admin.id}", by_email, entity.id, {"role": "accountant"})
    assert removed.status_code == 409 and "only admin" in removed.json()["error"]
    assert demoted.status_code == 409 and "only admin" in demoted.json()["error"]
    assert UserEntity.objects.get(user_id=admin.id, entity_id=entity.id).role == "admin"


def test_a_team_admin_still_goes_while_a_customer_admin_remains(team):
    lead = member(team["entity"], "lead@dailyminty.com", "admin")
    removed = call("delete", f"/api/me/company/users/{team['by_email'].id}", lead, team["entity"].id)
    assert removed.status_code == 200, removed.json()


# ---- the entity's subscriber is shown (the owner, 2026-12-22) ---------------------------------


def subscribe(team, who="by_email"):
    Entity.objects.filter(id=team["entity"].id).update(subscriber_user_id=team[who].id)


def test_a_team_subscriber_is_listed_to_the_customers_with_the_tag(team):
    subscribe(team)
    page = users_page(team["admin"], team["entity"])
    rows = {m["email"]: m for m in page["members"]}
    assert set(rows) == CUSTOMERS | {"Support@DailyMinty.com"}, "the rest of the team stay hidden"
    assert rows["Support@DailyMinty.com"]["subscriber"] is True
    assert [i["email"] for i in page["invitations"]] == ["friend@test.com"], "team invitations stay hidden"


def test_a_team_subscriber_is_hidden_again_once_they_hand_it_over(team):
    subscribe(team)
    subscribe(team, "by_xero")
    page = users_page(team["admin"], team["entity"])
    assert {m["email"] for m in page["members"]} == CUSTOMERS | {"xero.helper@test.com"}


def test_a_customer_acts_on_a_team_subscriber_by_the_normal_rules(team):
    subscribe(team, "by_xero")
    changed = call("patch", f"/api/me/company/users/{team['by_xero'].id}", team["admin"], team["entity"].id,
                   {"role": "shop_manager"})
    assert changed.status_code == 200, changed.json()
    removed = call("delete", f"/api/me/company/users/{team['by_xero'].id}", team["admin"], team["entity"].id)
    assert removed.status_code == 409 and "subscriber" in removed.json()["error"]


def test_a_team_subscriber_is_the_customers_other_admin(team):
    subscribe(team)
    demoted = call("patch", f"/api/me/company/users/{team['admin'].id}", team["by_email"], team["entity"].id,
                   {"role": "accountant"})
    assert demoted.status_code == 200, demoted.json()


def test_the_entity_list_names_a_team_subscriber_for_real(team, monkeypatch):
    from core import subscription_client
    from hub.tests.test_entities import get

    monkeypatch.setattr(subscription_client, "attention", lambda ids: {})
    entity = team["entity"]
    User.objects.filter(id=team["by_email"].id).update(first_name="Sam", last_name="Support")
    Entity.objects.filter(id=entity.id).update(last_accessed_by_user_id=team["by_email"].id,
                                               last_accessed_at=datetime.now(UTC), status="onboarding",
                                               subscriber_user_id=team["by_email"].id)
    seen = next(e for e in get(team["admin"]).json()["entities"] if e["id"] == str(entity.id))
    assert (seen["last_accessed_by"], seen["setup_contact"]) == ("Sam Support", "Sam Support, Support@DailyMinty.com")


def test_an_invitation_from_a_team_subscriber_names_them(team):
    subscribe(team)
    User.objects.filter(id=team["by_email"].id).update(first_name="Sam", last_name="Support")
    sent = invite(User.objects.get(id=team["by_email"].id), team["entity"], email="newcomer@test.com")
    assert sent.status_code == 201, sent.json()
    message, = mail.outbox
    assert "Sam Support" in message.body and "Minty Support" not in message.body


def test_a_customer_still_cannot_invite_a_team_subscribers_address(team):
    subscribe(team)
    resp = invite(team["admin"], team["entity"], email="Support@DailyMinty.com")
    assert (resp.status_code, resp.json()) == (400, {"error": invitations.TEAM_ADDRESS_REFUSED})


def test_a_customer_cashier_sees_the_team_subscriber_but_not_the_team(team):
    subscribe(team)
    page = users_page(team["cashier"], team["entity"])
    assert {m["email"] for m in page["members"]} == CUSTOMERS | {"Support@DailyMinty.com"}
    assert page["invitations"] == []
