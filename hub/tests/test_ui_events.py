"""``POST /api/v1/ui-events`` (``hub/ui_events.py``): usage events from the front ends."""

from __future__ import annotations

import json
import time
import uuid
from datetime import timedelta

import pytest
from django.conf import settings
from django.db import connection
from django.test import Client
from minty_db.models import Entity, EntityModuleSubscription, UiEvent, UserEntity

from hub import ui_events
from hub.tests.test_handoffs import login
from hub.tests.test_public_and_transport import make_user, token

URL = "/api/v1/ui-events"
PETTY = settings.PETTY_CASH_WEB_URL
HUB = settings.MINTY_WEB_URL


@pytest.fixture(autouse=True)
def _fresh_limits():
    ui_events.reset_limits()
    yield
    ui_events.reset_limits()


@pytest.fixture
def shop(db):
    owner, stranger = make_user("owner@test.com"), make_user("stranger@test.com")
    staff = make_user("ops@dailyminty.com")
    entity = Entity.objects.create(id=uuid.uuid4(), name="Vine Café", status="connected", xero_org_id="t-1",
                                   business_type="general")
    other = Entity.objects.create(id=uuid.uuid4(), name="Elsewhere", status="onboarding")
    for person in (owner, staff):
        UserEntity.objects.create(user_id=person.id, entity_id=entity.id, role="admin", approved=True)
    EntityModuleSubscription.objects.create(
        entity_id=entity.id, function_code="PETTY_CASH", phase="trial", trial_end="2027-01-31T00:00:00Z"
    )
    return {"owner": owner, "stranger": stranger, "staff": staff, "entity": entity, "other": other}


def now_ms() -> int:
    return int(time.time() * 1000)


def event(kind="page_view", **fields):
    base = {"id": str(uuid.uuid4()), "t": now_ms(), "type": kind, "screen": "/entity/[ref]/[slug]/petty-cash"}
    if kind in ("page_view", "page_leave"):
        base["duration_ms"] = 840
    base.update(fields)
    return base


def js_error(**fields):
    return event("js_error", **{"error_class": "TypeError", "stack_hash": "a1b2c3d4e5f60718", **fields})


def batch(*events, app="petty_cash", **extra):
    body = {
        "v": 1,
        "app": app,
        "session_id": str(uuid.uuid4()),
        "anonymous_id": str(uuid.uuid4()),
        "app_version": "abc123",
        "device": "mobile",
        "sent_at": now_ms(),
        "events": list(events) or [event()],
    }
    body.update(extra)
    return body


def send(client: Client, body, origin=PETTY):
    raw = body if isinstance(body, str | bytes) else json.dumps(body)
    return client.post(URL, raw, content_type="text/plain;charset=UTF-8", headers={"Origin": origin})


# ---- who ---------------------------------------------------------------------------------------


def test_a_signed_out_visit_is_stored_without_a_person_or_company(db):
    body = batch(event(screen="/signup", from_screen="/login"), event("page_leave", screen="/login", duration_ms=12_000),
                 app="minty_web")
    resp = send(Client(), body, origin=HUB)
    assert resp.status_code == 204
    rows = {r.event_type: r for r in UiEvent.objects.all()}
    assert set(rows) == {"page_view", "page_leave"}
    for r in rows.values():
        assert r.user_id is None and r.entity_id is None and r.is_internal is False
        assert str(r.anonymous_id) == body["anonymous_id"] and str(r.session_id) == body["session_id"]
        assert r.device == "mobile" and r.app_version == "abc123" and r.module_code is None
        assert r.service is None and r.request_id is None
    assert (rows["page_view"].screen, rows["page_view"].from_screen, rows["page_view"].duration_ms) == (
        "/signup", "/login", 840)
    assert (rows["page_leave"].from_screen, rows["page_leave"].duration_ms) == (None, 12_000)


def test_a_module_token_names_the_person_and_company_and_the_server_fills_the_context(shop):
    jwt = token(shop["owner"].id, entity_id=str(shop["entity"].id), sid="sid-x")
    resp = send(Client(), batch(event(), token=jwt))
    assert resp.status_code == 204
    row = UiEvent.objects.get()
    assert row.user_id == shop["owner"].id and row.entity_id == shop["entity"].id
    assert row.module_code == "PETTY_CASH"
    assert row.entity_role == "admin" and row.xero_connected is True and row.plan_phase == "trial"
    assert row.is_internal is False


def test_the_beacon_never_touches_the_sign_in(shop, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("a usage event kept a sign-in alive")

    monkeypatch.setattr("hub.session_store.touch", boom)
    jwt = token(shop["owner"].id, entity_id=str(shop["entity"].id), sid="sid-y")
    assert send(Client(), batch(event(), token=jwt)).status_code == 204


def test_a_company_the_person_cannot_open_is_dropped_never_trusted(shop):
    jwt = token(shop["stranger"].id, entity_id=str(shop["entity"].id))
    send(Client(), batch(event(), token=jwt))
    hub = token(shop["owner"].id)
    send(Client(), batch(event(), token=hub, entity_id=str(shop["other"].id), app="minty_web"), origin=HUB)
    rows = {r.user_id: r for r in UiEvent.objects.all()}
    assert rows[shop["stranger"].id].entity_id is None
    assert rows[shop["owner"].id].entity_id is None
    assert rows[shop["owner"].id].entity_role is None


def test_the_hub_company_comes_from_the_body_when_the_person_may_open_it(shop):
    hub = token(shop["owner"].id)
    send(Client(), batch(event(), token=hub, entity_id=str(shop["entity"].id), app="minty_web"), origin=HUB)
    row = UiEvent.objects.get()
    assert row.entity_id == shop["entity"].id and row.module_code is None and row.plan_phase is None


def test_a_bad_or_expired_token_is_an_anonymous_visit_not_a_refusal(shop):
    send(Client(), batch(event(), token="not.a.token"))
    import jwt as pyjwt

    expired = pyjwt.encode({"user_id": str(shop["owner"].id), "exp": 1}, settings.SECRET_KEY, algorithm="HS256")
    send(Client(), batch(event(), token=expired))
    assert UiEvent.objects.count() == 2
    assert set(UiEvent.objects.values_list("user_id", flat=True)) == {None}


def test_the_session_cookie_names_the_person(shop):
    client = login(Client(), shop["owner"])
    assert send(client, batch(event(), app="minty_web"), origin=HUB).status_code == 204
    assert UiEvent.objects.get().user_id == shop["owner"].id


def test_our_own_team_is_marked_internal(shop):
    send(Client(), batch(event(), token=token(shop["staff"].id, entity_id=str(shop["entity"].id))))
    assert UiEvent.objects.get().is_internal is True


# ---- errors from the browser ------------------------------------------------------------------


def test_an_error_shown_keeps_its_code_and_the_failed_calls_request_id(db):
    call = uuid.uuid4()
    send(Client(), batch(event("error_shown", error_code="XERO_TIMEOUT", request_id=str(call), duration_ms=5)))
    row = UiEvent.objects.get()
    assert (row.event_type, row.error_code, row.request_id) == ("error_shown", "XERO_TIMEOUT", call)
    assert row.duration_ms is None and row.error_message is None


def test_a_js_error_is_scrubbed_again_on_the_server(db):
    call = uuid.uuid4()
    send(Client(), batch(js_error(
        error_location="app/reports/[id]/page.tsx:42",
        error_message="Cannot read 'Wellcome HKD 120.50' of user anna@shop.hk\nat Foo (x.js:1)",
        request_id=str(call), props={"source": "boundary"},
    )))
    row = UiEvent.objects.get()
    assert (row.error_class, row.stack_hash, row.error_location) == (
        "TypeError", "a1b2c3d4e5f60718", "app/reports/[id]/page.tsx:42")
    assert row.error_message == "Cannot read <value> of user <email>"
    assert row.request_id == call and row.props == {"source": "boundary"}


def test_page_fields_never_ride_on_errors_nor_error_fields_on_pages(db):
    send(Client(), batch(
        event(error_code="X", error_class="TypeError", stack_hash="a1b2c3", request_id=str(uuid.uuid4())),
        event("error_shown", error_code="HTTP_502", from_screen="/x", duration_ms=40),
    ))
    rows = {r.event_type: r for r in UiEvent.objects.all()}
    page, shown = rows["page_view"], rows["error_shown"]
    assert (page.error_code, page.error_class, page.stack_hash, page.request_id) == (None, None, None, None)
    assert (shown.from_screen, shown.duration_ms) == (None, None)


# ---- refusals ---------------------------------------------------------------------------------


def test_only_the_front_ends_may_send(db):
    assert send(Client(), batch(), origin="https://evil.example").status_code == 403
    assert UiEvent.objects.count() == 0


def test_a_refusal_names_the_origin_it_came_from(db, caplog):
    # Production saw bursts of these from real browsers (2026-12-23); the Origin says which host.
    with caplog.at_level("WARNING"):
        send(Client(), batch(), origin="https://evil.example")
        Client().post(URL, json.dumps(batch()), content_type="text/plain;charset=UTF-8")
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("ui-events refused")]
    assert lines == [
        "ui-events refused: not from a front end (origin='https://evil.example')",
        "ui-events refused: not from a front end (origin=None)",
    ]


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        [],
        {**batch(), "v": 2},
        {**batch(), "app": "api"},
        {**batch(), "app": "elsewhere"},
        {**batch(), "session_id": "nope"},
        batch(event("api_error", endpoint="/x", http_status=500)),
        batch(event("job_error", job_name="xero_sync", error_class="X")),
        batch(event("click", element="report.continue")),
        batch(event("screen_view")),
        {**batch(), "events": []},
        {**batch(), "events": [event() for _ in range(51)]},
    ],
)
def test_a_batch_off_the_rules_is_refused_whole(db, body):
    assert send(Client(), body).status_code == 400
    assert UiEvent.objects.count() == 0


def test_a_body_over_64_kb_is_refused(db):
    big = batch(event(props={"pad": "x" * 70_000}))
    assert send(Client(), big).status_code == 413


def test_events_that_break_their_types_rules_are_dropped_and_the_rest_kept(db):
    body = batch(
        event(),
        event(duration_ms=None),  # a page_view needs its load time
        event("page_leave", duration_ms=None),  # and a leave its visible time
        event("page_leave", duration_ms=3_600_001),  # over an hour
        event("error_shown"),  # no code
        event("error_shown", error_code="Couldn't reach Xero"),  # a message, not a code
        js_error(),
        js_error(stack_hash=None),  # no hash
        js_error(error_class="Cannot read 'x' of undefined"),  # a message, not a class
        event(screen="https://my.dailyminty.com/entities?x=1"),  # a real URL
    )
    assert send(Client(), body).status_code == 204
    kinds = sorted(UiEvent.objects.values_list("event_type", flat=True))
    assert kinds == ["js_error", "page_view"]


def test_a_real_url_never_becomes_from_screen(db):
    send(Client(), batch(event(from_screen="https://my.dailyminty.com/entity/abc?x=1")))
    assert UiEvent.objects.get().from_screen is None


def test_a_retried_send_is_stored_once(db):
    body = batch(event(), event("error_shown", error_code="HTTP_500"))
    send(Client(), body)
    send(Client(), body)
    assert UiEvent.objects.count() == 2


def test_props_keep_only_the_allow_list(db):
    sneaky = {"incomplete": True, "source": "window", "supplier": "Wellcome", "amount": 120.5,
              "attempt": 3, "repeat_count": 9}
    send(Client(), batch(event(props=sneaky), js_error(props=sneaky)))
    rows = {r.event_type: r.props for r in UiEvent.objects.all()}
    assert rows == {"page_view": {"incomplete": True}, "js_error": {"source": "window"}}
    assert ui_events.clean_props({"supplier": "x"}, "page_view") is None
    assert ui_events.clean_props({"incomplete": "yes"}, "page_view") is None
    assert ui_events.clean_props({"source": "console"}, "js_error") is None
    assert ui_events.clean_props({"incomplete": True}, "page_leave") is None


def test_the_browser_clock_is_corrected_by_its_own_offset_and_old_events_dropped(db):
    skew = 3 * 3600 * 1000  # the browser is 3 hours fast
    t = now_ms() + skew
    body = batch(event(t=t - 5000), event(t=t - 25 * 3600 * 1000), sent_at=t)
    send(Client(), body)
    row = UiEvent.objects.get()
    age = (time.time() - row.occurred_at.timestamp())
    assert 4 <= age <= 30


def test_one_tab_cannot_flood(db, monkeypatch):
    monkeypatch.setattr(ui_events, "PER_SESSION", 60)
    body = batch(*[event() for _ in range(50)])
    assert send(Client(), body).status_code == 204
    again = {**batch(*[event() for _ in range(20)]), "session_id": body["session_id"]}
    assert send(Client(), again).status_code == 429
    assert UiEvent.objects.count() == 50


def test_one_address_cannot_flood_and_is_never_stored(db, monkeypatch):
    monkeypatch.setattr(ui_events, "PER_ADDRESS", 30)
    assert send(Client(), batch(*[event() for _ in range(25)])).status_code == 204
    assert send(Client(), batch(*[event() for _ in range(10)])).status_code == 429
    columns = {f.name for f in UiEvent._meta.get_fields()}
    assert not columns & {"ip", "ip_address", "user_agent", "url"}


def test_a_person_who_owes_the_terms_is_still_counted(shop):
    from minty_db.models import TermsConsent

    TermsConsent.objects.filter(user_id=shop["owner"].id).delete()
    client = login(Client(), shop["owner"], agreed=False)
    assert send(client, batch(event(), app="minty_web"), origin=HUB).status_code == 204


def test_get_is_refused_and_options_answers_cors(db):
    assert Client().get(URL).status_code == 405
    resp = Client().options(URL, headers={"Origin": HUB})
    assert resp.status_code == 204 and resp["Access-Control-Allow-Origin"] == HUB


# ---- retention ----------------------------------------------------------------------------------


def _aged(event_type: str, days: int, **fields) -> None:
    from django.utils import timezone

    row = UiEvent.objects.create(
        client_event_id=uuid.uuid4(), occurred_at=timezone.now(), app=fields.pop("app", "petty_cash"),
        event_type=event_type, session_id=uuid.uuid4(), **{"screen": "/x", **fields},
    )
    UiEvent.objects.filter(id=row.id).update(received_at=timezone.now() - timedelta(days=days))


@pytest.mark.skipif(connection.vendor != "postgresql", reason="advisory locks and intervals are Postgres")
def test_prune_keeps_page_events_90_days_and_errors_180(db):
    _aged("page_view", 91, duration_ms=1)
    _aged("page_leave", 89, duration_ms=1)
    _aged("error_shown", 91, error_code="HTTP_500")
    _aged("js_error", 181, error_class="TypeError", stack_hash="a1b2c3")
    _aged("api_error", 179, app="api", service="petty-cash-api", endpoint="/x", http_status=500, screen=None)
    _aged("job_error", 181, app="api", service="accounts-api", job_name="xero_sync", error_class="X", screen=None)
    assert ui_events.prune() == 3
    assert sorted(UiEvent.objects.values_list("event_type", flat=True)) == ["api_error", "error_shown", "page_leave"]


@pytest.mark.skipif(connection.vendor != "postgresql", reason="the INSERT reads the real schema")
def test_a_failed_prune_is_a_job_error_row_and_raised(db, monkeypatch):
    def broken():
        raise RuntimeError("lock table gone")

    monkeypatch.setattr(ui_events, "_prune", broken)
    with pytest.raises(RuntimeError):
        ui_events.prune()
    row = UiEvent.objects.get()
    assert (row.event_type, row.service, row.job_name, row.error_class) == (
        "job_error", "accounts-api", "ui_event_prune", "RuntimeError")


def test_the_prune_runs_once_a_day_per_worker(db, monkeypatch):
    calls = []
    monkeypatch.setattr(ui_events, "prune", lambda: calls.append(1) or 0)
    monkeypatch.setattr(ui_events, "_last_prune", 0.0)
    ui_events.maybe_prune(background=False)
    ui_events.maybe_prune(background=False)
    assert calls == [1]


# ---- api_error / job_error rows (minty_shared.django.ui_events, installed here) ------------------


@pytest.fixture
def no_storm():
    from minty_shared.django import ui_events as shared

    shared.storm.reset()
    yield
    shared.storm.reset()


@pytest.mark.skipif(connection.vendor != "postgresql", reason="the INSERT reads the real schema")
def test_a_job_error_row_is_written_with_the_context_read_in_the_same_insert(shop, no_storm):
    from minty_shared import logctx
    from minty_shared.django import ui_events as shared

    logctx.start_trace()
    logctx.bind(user=shop["staff"].id, entity=shop["entity"].id)
    try:
        shared.record_job_error("xero_sync", ConnectionError("Xero returned 503 for tenant t-1"), attempt=2)
        trace = logctx.request_uuid()
    finally:
        logctx.reset()
    row = UiEvent.objects.get(event_type="job_error")
    assert row.app == "api" and row.service == "accounts-api" and row.job_name == "xero_sync"
    assert row.error_class == "ConnectionError" and row.error_message == "Xero returned <n> for tenant t-<n>"
    assert row.request_id == trace and row.props == {"attempt": 2}
    assert row.user_id == shop["staff"].id and row.entity_id == shop["entity"].id
    assert row.is_internal is True and row.entity_role == "admin" and row.xero_connected is True


@pytest.mark.skipif(connection.vendor != "postgresql", reason="the INSERT reads the real schema")
def test_a_hub_crash_writes_an_api_error_row_with_its_class_place_and_request_id(shop, monkeypatch, no_storm):
    def crash(*a, **k):
        raise KeyError("boom")

    monkeypatch.setattr("hub.profile.entity_context", crash)
    sent = uuid.uuid4()
    client = Client(raise_request_exception=False)
    resp = client.get(f"/api/me/profile?entity={shop['entity'].id}",
                      headers={"Authorization": f"Bearer {token(shop['owner'].id)}", "X-Request-ID": str(sent)})
    assert resp.status_code == 500 and resp["X-Request-ID"] == sent.hex
    row = UiEvent.objects.get(event_type="api_error")
    assert row.endpoint == "/api/me/profile" and row.error_class == "KeyError" and row.http_status == 500
    assert row.http_method == "GET" and row.request_id == sent and row.stack_hash
    assert row.error_location and row.error_location.startswith("hub.")
    assert row.user_id == shop["owner"].id


@pytest.mark.skipif(connection.vendor != "postgresql", reason="the INSERT reads the real schema")
def test_a_refusal_writes_a_row_without_a_message_and_401_404_write_none(shop, no_storm):
    client = Client()
    tab = uuid.uuid4()
    resp = client.get(f"/api/me/profile?entity={shop['other'].id}",
                      headers={"Authorization": f"Bearer {token(shop['owner'].id)}", "X-Minty-Session": str(tab)})
    assert resp.status_code == 403
    assert client.get("/api/me/profile").status_code == 401
    assert client.get("/no/such/path").status_code == 404
    row = UiEvent.objects.get(event_type="api_error")
    assert row.http_status == 403 and row.error_message is None and row.session_id == tab


@pytest.mark.skipif(connection.vendor != "postgresql", reason="the INSERT reads the real schema")
def test_a_refused_batch_writes_no_api_error_row_a_flood_never_becomes_writes(db, monkeypatch):
    monkeypatch.setattr(ui_events, "PER_ADDRESS", 1)
    assert send(Client(), {**batch(), "app": "elsewhere"}).status_code == 400
    assert send(Client(), batch(event(), event())).status_code == 429
    assert UiEvent.objects.count() == 0


# ---- job_error hooks ----------------------------------------------------------------------------


@pytest.mark.skipif(connection.vendor != "postgresql", reason="the INSERT reads the real schema")
def test_xero_failures_are_job_error_rows(db, monkeypatch, no_storm):
    import requests

    from xero.services import sync, tokens

    class Answer:
        status_code, text = 503, "busy"

    monkeypatch.setattr(requests, "get", lambda *a, **k: Answer())
    assert sync.fetch_active_accounts("token", "org-1") is None

    def unreachable(*a, **k):
        raise requests.ConnectionError("no route to https://identity.xero.com/connect/token")

    monkeypatch.setattr(requests, "post", unreachable)
    assert tokens.request_refresh("refresh") is None
    rows = {r.job_name: r for r in UiEvent.objects.filter(event_type="job_error")}
    assert (rows["xero_sync"].error_class, rows["xero_sync"].error_code) == ("XeroAnswered", "XERO_HTTP_503")
    assert rows["xero_token_refresh"].error_class == "ConnectionError"
    assert rows["xero_token_refresh"].error_message == "no route to <url>"


@pytest.mark.skipif(connection.vendor != "postgresql", reason="the INSERT reads the real schema")
def test_a_sign_in_code_that_could_not_go_is_a_job_error_row_kept_past_the_rollback(db, monkeypatch, no_storm):
    from django.core.mail import EmailMessage
    from minty_db.models import EmailOtp

    from hub import email_signin

    def down(self, *a, **k):
        raise ConnectionRefusedError("SMTP refused anna@shop.hk")

    monkeypatch.setattr(EmailMessage, "send", down)
    sent, error = email_signin.request_email_otp("anna@shop.hk")
    assert sent is False and error
    assert not EmailOtp.objects.filter(email="anna@shop.hk").exists()
    row = UiEvent.objects.get(event_type="job_error")
    assert row.job_name == "email_sign_in_code" and row.error_class == "ConnectionRefusedError"
    assert row.error_message == "SMTP refused <email>"
