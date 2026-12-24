"""A sync Xero answers 403 (2026-12-24, the LOVE AND PEACE gap).

From 15:48 HKT on 23 Dec every sync of LOVE AND PEACE got 403 AuthenticationUnsuccessful from Xero,
yet the company still read "connected" and nobody was told. Now a 403 asks Xero's own list of
connections, as Petty Cash's publish does: an organisation no longer listed marks the company
disconnected (never the other way) and the route answers 409 reconnect; still listed, or the list not
answering, keeps the status and is logged as an error.
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
import requests
from django.conf import settings
from django.test import Client
from minty_db.models import Entity, UserToken

from xero.services import sync
from xero.tests.test_internal_token import TENANT, make_entity, make_user

pytestmark = pytest.mark.skipif(not os.environ.get("MINTY_TEST_PG_URI"), reason="Postgres only (the sync lock)")


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.text, self.headers = status, body, str(body), {}

    def json(self):
        return self._body


class RefusingXero:
    """Accounts (or contacts) answer 403; ``/connections`` lists ``listed`` (None = it fails)."""

    def __init__(self, listed: list[str] | None, refuse: str = "Accounts"):
        self.listed, self.refuse, self.asked = listed, refuse, []

    def get(self, url, headers=None, params=None, timeout=None, **_):
        name = url.rsplit("/", 1)[-1]
        self.asked.append(name)
        if name == "connections":
            assert "Xero-Tenant-Id" not in headers
            if self.listed is None:
                return _Resp(500, {})
            return _Resp(200, [{"tenantId": t} for t in self.listed])
        if name == self.refuse:
            return _Resp(403, {"Title": "Forbidden", "Detail": "AuthenticationUnsuccessful"})
        return _Resp(200, {"Accounts": []} if name == "Accounts" else {"Contacts": []})


def _company(status="connected"):
    entity = make_entity()
    Entity.objects.filter(id=entity.id).update(status=status)
    return Entity.objects.get(id=entity.id)


def _status(entity) -> str:
    return Entity.objects.get(id=entity.id).status


def test_a_403_for_an_organisation_xero_no_longer_lists_marks_the_company_disconnected(db, monkeypatch, caplog):
    xero = RefusingXero(listed=[str(uuid.uuid4())])
    monkeypatch.setattr(requests, "get", xero.get)
    entity = _company()

    with caplog.at_level(logging.WARNING):
        result = sync.sync_company(entity.id, "tok", TENANT)

    assert result == {"accounts": None, "contacts": None, "reconnect": True}
    assert _status(entity) == "disconnected"
    assert xero.asked == ["Accounts", "connections"], "no more calls once Xero refused"
    assert any("marked disconnected" in r.getMessage() for r in caplog.records)


def test_a_403_on_the_contacts_does_the_same(db, monkeypatch):
    monkeypatch.setattr(requests, "get", RefusingXero(listed=[], refuse="Contacts").get)
    entity = _company()
    assert sync.sync_company(entity.id, "tok", TENANT)["reconnect"] is True
    assert _status(entity) == "disconnected"


def test_a_403_while_xero_still_lists_the_organisation_keeps_the_status_and_says_so(db, monkeypatch, caplog):
    monkeypatch.setattr(requests, "get", RefusingXero(listed=[TENANT]).get)
    entity = _company()

    with caplog.at_level(logging.ERROR):
        result = sync.sync_company(entity.id, "tok", TENANT)

    assert result == {"accounts": None, "contacts": None}
    assert _status(entity) == "connected"
    assert any("403" in r.getMessage() and r.levelno == logging.ERROR for r in caplog.records)


def test_a_403_when_the_connections_list_does_not_answer_keeps_the_status(db, monkeypatch):
    monkeypatch.setattr(requests, "get", RefusingXero(listed=None).get)
    entity = _company()
    assert sync.sync_company(entity.id, "tok", TENANT) == {"accounts": None, "contacts": None}
    assert _status(entity) == "connected"


def test_a_company_still_onboarding_is_left_to_onboarding(db, monkeypatch):
    monkeypatch.setattr(requests, "get", RefusingXero(listed=[]).get)
    entity = _company(status="onboarding")
    assert sync.sync_company(entity.id, "tok", TENANT) == {"accounts": None, "contacts": None}
    assert _status(entity) == "onboarding"


def test_the_route_answers_reconnect_once_the_company_is_marked_disconnected(db, monkeypatch):
    monkeypatch.setattr(requests, "get", RefusingXero(listed=[]).get)
    owner = make_user()
    entity = make_entity(connected_by=owner)
    Entity.objects.filter(id=entity.id).update(status="connected")
    UserToken.objects.create(id=uuid.uuid4(), user_id=owner.id, access_token="tok", refresh_token="r",
                             access_token_expires_in=1800, access_token_obtained_at=datetime.now(UTC))
    assertion = jwt.encode({"entity_id": str(entity.id), "scope": "xero-sync",
                            "exp": datetime.now(UTC) + timedelta(minutes=1)}, settings.SECRET_KEY, algorithm="HS256")

    resp = Client().post("/api/internal/xero/sync", HTTP_AUTHORIZATION="Bearer " + assertion)

    assert (resp.status_code, resp.json()) == (409, {"error": "Xero needs to be connected again.", "reconnect": True})
    assert _status(entity) == "disconnected"
