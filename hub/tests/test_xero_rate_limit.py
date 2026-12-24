"""Xero's limits in accounts-api's sync (2026-12-24).

On 23 Dec 2026 LOVE AND PEACE's syncs got XERO_HTTP_429 at the same minutes as its bulk publish in
Payment Request: the sync, Petty Cash's publish and Payment Request's publish all spend one
organisation's 60 calls a minute. Now every call here takes its turn in the budget they share
(``minty_shared.django.xero_gate``) and waits out a short 429 (``minty_shared.ratelimit``).
"""

from __future__ import annotations

from contextlib import contextmanager

import pytest
import requests
from minty_shared import ratelimit
from minty_shared.django import xero_gate

from xero.services import connect, sync

ORG = "a6481110-b014-4d1b-a957-437455e73510"


class Answer:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self._body = body or {}
        self.headers = headers or {}
        self.text = "" if status == 429 else "{}"

    def json(self):
        return self._body


@pytest.fixture
def slept(monkeypatch) -> list[float]:
    waits: list[float] = []
    monkeypatch.setattr(ratelimit, "sleep", waits.append)
    return waits


def _answers(monkeypatch, *answers):
    queue = list(answers)
    sent = []

    def get(url, **kwargs):
        sent.append((url, kwargs.get("headers", {}).get("Xero-Tenant-Id")))
        return queue.pop(0)

    monkeypatch.setattr(requests, "get", get)
    return sent


def test_a_short_limit_on_the_accounts_is_waited_out(monkeypatch, slept):
    _answers(monkeypatch, Answer(429, headers={"Retry-After": "2"}), Answer(200, {"Accounts": [{"Code": "6000"}]}))
    assert sync.fetch_active_accounts("token", ORG) == [{"Code": "6000"}]
    assert slept == [2.0]


def test_a_short_limit_on_a_contacts_page_is_waited_out(monkeypatch, slept):
    _answers(monkeypatch, Answer(429, headers={"Retry-After": "1"}), Answer(200, {"Contacts": [{"Name": "A"}]}))
    assert sync.fetch_contacts("token", ORG) == [{"Name": "A"}]
    assert slept == [1.0]


@pytest.mark.django_db
def test_a_long_limit_is_not_waited_for_while_a_person_waits(monkeypatch, slept):
    sent = _answers(monkeypatch, Answer(429, headers={"Retry-After": "40"}))
    assert sync.fetch_active_accounts("token", ORG) is None
    assert slept == [] and len(sent) == 1


def test_every_call_takes_its_turn_in_the_organisations_budget(monkeypatch, settings, slept):
    settings.MINTY_XERO_GATE = True
    turns = []

    @contextmanager
    def turn(org):
        turns.append(org)
        yield

    monkeypatch.setattr(xero_gate, "turn", turn)
    _answers(
        monkeypatch,
        Answer(200, {"Accounts": []}),
        Answer(200, {"Contacts": []}),
        Answer(404),
        Answer(200, {"Organisations": [{"OrganisationID": ORG, "FinancialYearEndDay": 31,
                                        "FinancialYearEndMonth": 3, "BaseCurrency": "HKD", "Name": "Co"}]}),
    )
    sync.fetch_active_accounts("token", ORG)
    sync.fetch_contacts("token", ORG)
    assert sync.contact_by_id("token", ORG, "c-1") is None
    connect.organisation_facts("token", ORG)
    assert turns == [ORG] * 4
