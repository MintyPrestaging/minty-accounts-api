"""``POST /api/v1/ui-events``: the front ends' page events and errors into ``ui_event`` (the
user, 2026-12-22; scope of 2026-12-22: page changes and errors only, no clicks).

``@minty/shared``'s tracker sends a batch with ``navigator.sendBeacon`` - a ``text/plain`` body,
no custom header, the browser's cookie - from every app, signed in or not::

    {"v": 1, "app": "petty_cash", "session_id": "<uuid>", "anonymous_id": "<uuid>",
     "app_version": "1a2b3c4d5e6f", "device": "mobile", "sent_at": 1766400000000,
     "token": "<the app's bearer, if any>", "entity_id": "<the hub's company, if any>",
     "events": [{"id": "<uuid>", "t": 1766399990000, "type": "page_view", "screen": "/reports/[id]",
                 "from_screen": "/dashboard", "duration_ms": 840}, ...]}

Event types and what each needs (``ck_uie_shape``): ``page_view`` (``screen``, ``duration_ms`` =
the new page's load time; ``from_screen``; ``props.incomplete`` when it never finished loading),
``page_leave`` (``screen``, ``duration_ms`` = visible time), ``error_shown`` (``screen``,
``error_code``; ``request_id`` of the failed call) and ``js_error`` (``screen``, ``error_class``,
``stack_hash``; ``error_location``, ``error_message``, ``request_id``, ``props.source`` =
window / promise / boundary). ``error_message`` is scrubbed again here (``errorinfo.scrub``).

**Who** is the server's to say, never the browser's: the bearer's signature and expiry (the
sign-in behind it is not touched - a beacon is not activity), else the session cookie, else
nobody. A company is kept only when a module token names it or the person may open it. The
server fills ``user_id``, ``entity_id``, ``received_at``, ``is_internal`` and the context at that
moment: ``entity_role``, ``xero_connected``, ``plan_phase``.

**Refused** (the whole batch): not from a front end (403), over 64 KB (413), not JSON or not the
shape above, an unknown ``app`` or event ``type``, more than 50 events (400), too many events from
one tab or one address (429 - the address is hashed in memory only, never stored or logged). A
single event that breaks its type's rules is dropped and counted. ``props`` keeps only the
allow-listed keys and types. Duplicates (a retried send) are dropped by ``client_event_id``.

**Clocks**: ``occurred_at`` is the event's browser time moved by the browser's own offset
(``sent_at`` against the server's now); an event older than 24 hours is dropped.

**Retention** by ``received_at``: page events 90 days, errors (``error_shown``, ``js_error``,
``api_error``, ``job_error``) 180 days. The first batch a worker takes after 24 hours prunes in
the background, under an advisory lock so one worker does it (``manage.py prune_ui_events`` by
hand); a failed prune is itself a ``job_error`` row. One log line per batch; never an id.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import UTC, datetime, timedelta

import jwt
from django.conf import settings
from django.db import close_old_connections, connection
from django.http import HttpRequest, HttpResponse
from minty_db.models import Entity, EntityModuleSubscription, UiEvent, User, UserEntity
from minty_shared import errorinfo, logctx, tokens
from minty_shared.django import ui_events as api_error_rows
from minty_shared.staff import is_staff

from hub.handoffs import _from_a_front_end
from hub.policy import has_entity_access
from hub.session import signed_in_user

logger = logging.getLogger("minty-accounts-api")

# ---- the rules (the admin console is built on these: tell the owner before changing one) --------

APPS = frozenset({"petty_cash", "payment_request", "minty_web", "onboarding", "www"})
EVENT_TYPES = frozenset({"page_view", "page_leave", "error_shown", "js_error"})
PAGE_EVENTS = ("page_view", "page_leave")
ERROR_EVENTS = ("error_shown", "js_error", "api_error", "job_error")
DEVICES = frozenset({"desktop", "tablet", "mobile"})
MODULES = frozenset({"PETTY_CASH", "PAYMENT_REQUEST"})
APP_MODULE = {"petty_cash": "PETTY_CASH", "payment_request": "PAYMENT_REQUEST"}
#: Where a browser error was caught (``props.source``).
SOURCES = frozenset({"window", "promise", "boundary"})

MAX_BODY_BYTES = 64 * 1024
MAX_EVENTS = 50
MAX_PROPS_BYTES = 1024
MAX_DURATION_MS = 3_600_000
MAX_AGE = timedelta(hours=24)
PAGE_RETENTION = timedelta(days=90)
ERROR_RETENTION = timedelta(days=180)
PRUNE_EVERY_SECONDS = 24 * 3600
PRUNE_BATCH = 5000
#: pg advisory lock key: "ui_event prune" (any fixed number every worker agrees on).
PRUNE_LOCK = 0x75695F7072756E65

#: A sliding 10-minute window: events per tab, events per address.
WINDOW_SECONDS = 600
PER_SESSION = 600
PER_ADDRESS = 3000

_SCREEN = re.compile(r"/[A-Za-z0-9_\-/\[\].]{0,119}")
_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_.:#\-]{0,63}")
_CLASS = re.compile(r"[A-Za-z_$][A-Za-z0-9_$.]{0,79}")
_LOCATION = re.compile(r"[A-Za-z0-9_$.:/\-\[\]@]{1,160}")
_HASH = re.compile(r"[0-9a-f]{6,16}")
_VERSION = re.compile(r"[A-Za-z0-9._\-]{1,32}")


# ---- the endpoint -------------------------------------------------------------------------------


def ui_events(request: HttpRequest) -> HttpResponse:
    # Its refusals are cheap to provoke: an api_error row each would turn a flood into writes.
    api_error_rows.skip(request)
    if request.method == "OPTIONS":
        return _cors(request, HttpResponse(status=204))
    if request.method != "POST":
        return HttpResponse("Method Not Allowed", status=405, content_type="text/plain")
    if not _from_a_front_end(request):
        logger.warning(
            "ui-events refused: not from a front end (origin=%r)", (request.headers.get("Origin") or "")[:200] or None
        )
        return HttpResponse("Forbidden", status=403, content_type="text/plain")
    if len(request.body) > MAX_BODY_BYTES:
        return _refuse(request, "too large", 413)
    try:
        batch = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        return _refuse(request, "not JSON", 400)
    problem = _batch_problem(batch)
    if problem:
        return _refuse(request, problem, 400)

    events = batch["events"]
    session_id = _uuid(batch["session_id"])
    if not _allow(f"s:{session_id}", len(events), PER_SESSION) or not _allow(
        f"a:{_address_key(request)}", len(events), PER_ADDRESS
    ):
        return _refuse(request, "rate limited", 429)

    now = datetime.now(UTC)
    user, token_entity = _who(request, batch.get("token"))
    entity = _entity_for(user, token_entity, batch.get("entity_id"))
    context = _context(user, entity, events, batch["app"])
    rows, dropped = [], 0
    for event in events:
        row = _row(event, batch, session_id, now, user, entity, context)
        if row is None:
            dropped += 1
        else:
            rows.append(row)
    stored = len(UiEvent.objects.bulk_create(rows, ignore_conflicts=True)) if rows else 0
    logger.info(
        "ui-events app=%s n=%d kept=%d dropped=%d signed_in=%s",
        batch["app"], len(events), stored, dropped, "yes" if user else "no",
    )
    maybe_prune()
    return _cors(request, HttpResponse(status=204))


def _refuse(request: HttpRequest, why: str, status: int) -> HttpResponse:
    logger.warning("ui-events refused (%s): %s", status, why)
    return _cors(request, HttpResponse(status=status))


def _cors(request: HttpRequest, response: HttpResponse) -> HttpResponse:
    if _from_a_front_end(request):
        response["Access-Control-Allow-Origin"] = (request.headers.get("Origin") or "").rstrip("/")
        response["Access-Control-Allow-Credentials"] = "true"
        response["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        response["Access-Control-Allow-Headers"] = "Content-Type"
        response["Vary"] = "Origin"
    return response


# ---- the batch ----------------------------------------------------------------------------------


def _batch_problem(batch: object) -> str | None:
    if not isinstance(batch, dict):
        return "not an object"
    if batch.get("v") != 1:
        return "unknown version"
    if batch.get("app") not in APPS:
        return "unknown app"
    if _uuid(batch.get("session_id")) is None:
        return "no session"
    if batch.get("anonymous_id") is not None and _uuid(batch.get("anonymous_id")) is None:
        return "bad anonymous id"
    if not isinstance(batch.get("sent_at"), int | float):
        return "no sent_at"
    events = batch.get("events")
    if not isinstance(events, list) or not events or len(events) > MAX_EVENTS:
        return "events"
    for event in events:
        if not isinstance(event, dict) or event.get("type") not in EVENT_TYPES:
            return "unknown event type"
    return None


def _uuid(value: object) -> uuid.UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _text(value: object, pattern: re.Pattern[str]) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _row(event: dict, batch: dict, session_id, now, user, entity, context) -> UiEvent | None:
    """One event as a row, or None when it breaks its type's rules (``ck_uie_shape``)."""
    client_id = _uuid(event.get("id"))
    t = event.get("t")
    if client_id is None or not isinstance(t, int | float) or isinstance(t, bool):
        return None
    occurred = datetime.fromtimestamp(t / 1000, UTC) + (now - datetime.fromtimestamp(batch["sent_at"] / 1000, UTC))
    occurred = min(occurred, now)
    if now - occurred > MAX_AGE:
        return None

    kind = event["type"]
    page, error = kind in PAGE_EVENTS, kind in ERROR_EVENTS
    screen = _text(event.get("screen"), _SCREEN)
    duration = event.get("duration_ms")
    if not (isinstance(duration, int) and not isinstance(duration, bool) and 0 <= duration <= MAX_DURATION_MS):
        duration = None
    error_code = _text(event.get("error_code"), _CODE)
    error_class = _text(event.get("error_class"), _CLASS)
    stack_hash = _text(event.get("stack_hash"), _HASH)

    needs = {
        "page_view": (screen, duration),
        "page_leave": (screen, duration),
        "error_shown": (screen, error_code),
        "js_error": (screen, error_class, stack_hash),
    }[kind]
    if any(v is None for v in needs):
        return None

    module = event.get("module") if event.get("module") in MODULES else APP_MODULE.get(batch["app"])
    return UiEvent(
        client_event_id=client_id,
        occurred_at=occurred,
        app=batch["app"],
        module_code=module,
        user_id=user.id if user else None,
        entity_id=entity.id if entity else None,
        session_id=session_id,
        anonymous_id=_uuid(batch.get("anonymous_id")),
        request_id=_uuid(event.get("request_id")) if error else None,
        event_type=kind,
        screen=screen,
        from_screen=_text(event.get("from_screen"), _SCREEN) if kind == "page_view" else None,
        duration_ms=duration if page else None,
        error_code=error_code if error else None,
        error_class=error_class if kind == "js_error" else None,
        error_location=_text(event.get("error_location"), _LOCATION) if kind == "js_error" else None,
        stack_hash=stack_hash if kind == "js_error" else None,
        error_message=errorinfo.scrub(event.get("error_message")) if kind == "js_error" else None,
        device=batch.get("device") if batch.get("device") in DEVICES else None,
        app_version=_text(batch.get("app_version"), _VERSION),
        entity_role=context["role"],
        xero_connected=context["xero"],
        plan_phase=context["phases"].get(module),
        props=clean_props(event.get("props"), kind),
        is_internal=context["internal"],
    )


def clean_props(props: object, kind: str) -> dict | None:
    """Only the allow-listed keys a browser may send, each of its type and event: ``incomplete``
    (a ``page_view`` that never finished loading) and ``source`` (a ``js_error``'s catcher).
    ``attempt`` and ``repeat_count`` are the servers' own (``job_error``, storms), never a
    browser's. Nothing left is None."""
    if not isinstance(props, dict):
        return None
    kept: dict[str, object] = {}
    if kind == "page_view" and props.get("incomplete") is True:
        kept["incomplete"] = True
    if kind == "js_error" and props.get("source") in SOURCES:
        kept["source"] = props["source"]
    if not kept or len(json.dumps(kept)) > MAX_PROPS_BYTES:
        return None
    return kept


# ---- who, which company, and the context at that moment -----------------------------------------


def _who(request: HttpRequest, raw: object) -> tuple[User | None, uuid.UUID | None]:
    """The bearer's person (and a module token's company), else the cookie's, else nobody. The
    token's sign-in is NOT touched: a beacon is not activity, and analytics never signs anyone in
    or keeps anyone signed in."""
    if isinstance(raw, str) and raw:
        try:
            claims = tokens.decode_bearer(raw, settings.SECRET_KEY)
        except jwt.PyJWTError:
            claims = None
        if claims:
            user_id = _uuid(claims.get("user_id"))
            user = User.objects.filter(id=user_id, approved=True).first() if user_id else None
            if user is not None:
                return user, _uuid(claims.get("entity_id"))
    try:
        return signed_in_user(request), None
    except Exception:  # a broken cookie row is an anonymous visit, not a lost batch
        logger.exception("ui-events: the session could not be read")
        return None, None


def _entity_for(user: User | None, token_entity, body_entity: object) -> Entity | None:
    if user is None:
        return None
    wanted = token_entity or _uuid(body_entity)
    if wanted is None or not has_entity_access(user, str(wanted)):
        return None
    return Entity.objects.filter(id=wanted).only("id", "xero_org_id", "status").first()


def _context(user: User | None, entity: Entity | None, events: list, app: str) -> dict:
    role = xero = None
    phases: dict[str, str] = {}
    if user is not None and entity is not None:
        role = UserEntity.objects.filter(user_id=user.id, entity_id=entity.id).values_list("role", flat=True).first()
        xero = bool(entity.xero_org_id) and entity.status != "disconnected"
        phases = dict(EntityModuleSubscription.objects.filter(entity_id=entity.id).values_list("function_code", "phase"))
    return {"role": role, "xero": xero, "phases": phases, "internal": is_staff(user) if user else False}


# ---- rate limit (per worker; the address only as a salted hash, in memory) -----------------------

_counts: dict[str, deque[tuple[float, int]]] = defaultdict(deque)
_counts_lock = threading.Lock()
_SALT = secrets.token_bytes(16)


def reset_limits() -> None:
    """Forget every count (tests)."""
    with _counts_lock:
        _counts.clear()


def _address_key(request: HttpRequest) -> str:
    forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    address = forwarded or request.META.get("REMOTE_ADDR") or ""
    return hashlib.sha256(_SALT + address.encode()).hexdigest()[:16]


def _allow(key: str, n: int, limit: int) -> bool:
    now = time.monotonic()
    with _counts_lock:
        seen = _counts[key]
        while seen and now - seen[0][0] > WINDOW_SECONDS:
            seen.popleft()
        if sum(c for _, c in seen) + n > limit:
            return False
        seen.append((now, n))
        if len(_counts) > 50_000:  # a flood of new tabs: start the window again
            _counts.clear()
        return True


# ---- retention ----------------------------------------------------------------------------------

_last_prune = 0.0
_prune_lock = threading.Lock()


def maybe_prune(*, background: bool = True) -> None:
    global _last_prune
    with _prune_lock:
        now = time.monotonic()
        if _last_prune and now - _last_prune < PRUNE_EVERY_SECONDS:
            return
        _last_prune = now
    if background:
        threading.Thread(target=logctx.carry_context(_prune_in_thread), daemon=True).start()
    else:
        prune()


def _prune_in_thread() -> None:
    try:
        prune()
    except Exception:
        logger.exception("ui_event prune failed")
    finally:
        close_old_connections()
        connection.close()


def prune() -> int:
    """Delete page events received more than 90 days ago and errors more than 180 days ago, 5000
    at a time, under an advisory lock (one worker at a time; another worker skips). Returns the
    rows deleted, or -1 when skipped. A failure is logged and kept as a ``job_error`` row
    (``ui_event_prune``), then raised."""
    with api_error_rows.job("ui_event_prune"):
        return _prune()


def _prune() -> int:
    schema = settings.DB_SCHEMA
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [PRUNE_LOCK])
        if not cursor.fetchone()[0]:
            logger.info("ui_event prune skipped: another worker is pruning")
            return -1
        try:
            counts = {}
            for label, kinds, keep in (
                ("page", PAGE_EVENTS, PAGE_RETENTION),
                ("error", ERROR_EVENTS, ERROR_RETENTION),
            ):
                counts[label] = 0
                while True:
                    cursor.execute(
                        f"DELETE FROM {schema}.ui_event WHERE id IN (SELECT id FROM {schema}.ui_event "
                        f"WHERE event_type = ANY(%s) AND received_at < now() - %s::interval LIMIT %s)",
                        [list(kinds), f"{keep.days} days", PRUNE_BATCH],
                    )
                    counts[label] += cursor.rowcount
                    if cursor.rowcount < PRUNE_BATCH:
                        break
            logger.info(
                "ui_event prune: %d page events older than %d days, %d errors older than %d days deleted",
                counts["page"], PAGE_RETENTION.days, counts["error"], ERROR_RETENTION.days,
            )
            return counts["page"] + counts["error"]
        finally:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [PRUNE_LOCK])
