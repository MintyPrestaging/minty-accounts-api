# Usage and error tracking (`ui_event`)

The user, 2026-12-22. Page changes and errors from every app, signed in or not, stored in Minty's
own database: `pettycashv3.ui_event` (minty-db v0.39, `patches/2026-12-22_ui_event.sql`). The team's
admin console (minty-admin) reads the table. **It is built on these columns and rules: tell the
owner before changing any of them.**

No clicks, no `data-track` ids, no `feature_used` (scope of 2026-12-22). No screen recording.

## The rows

| `event_type` | Written by | What it says |
|---|---|---|
| `page_view` | a front end | a page opened: `screen`, `from_screen` (the previous template), `duration_ms` = load time (navigation start until no spinner is left; `props.incomplete` after 30 s) |
| `page_leave` | a front end | a page left: `duration_ms` = the time it was visible |
| `error_shown` | a front end | an error the person saw (toast, banner, field message): `error_code`, `request_id` of the failed call |
| `js_error` | a front end | a browser error: `error_class`, `error_location`, `stack_hash`, scrubbed `error_message`, `props.source` = `window` / `promise` / `boundary` |
| `api_error` | each of the 5 APIs | a request that failed: every 5xx and every 4xx except 401 and 404 - `endpoint` (the route template), `http_method`, `http_status`, `error_code`, `error_class`, `error_location`, `stack_hash`, scrubbed `error_message`, `request_id`, `duration_ms`, `user_id` / `entity_id` / `session_id` |
| `job_error` | each of the 5 APIs | work outside a request that failed: `job_name`, the error fields, `entity_id`, `props.attempt` |

`app` is `petty_cash`, `payment_request`, `minty_web` (the hub, sign-in and sign-up), `onboarding`,
`www` (later) or `api`. `screen` is always the route TEMPLATE (`/entity/[ref]/[slug]/petty-cash`),
never the address; onboarding's wizard is one route, so each step is `/step/<step-name>`.

`props` keeps only `attempt`, `repeat_count`, `incomplete` and `source`.

**Never stored:** the IP address, the full user agent, real URLs, request or response bodies,
amounts, names, notes, supplier or file names, bank details, emails, tokens, or anything typed.
`error_message` is the first line only, with numbers, emails, UUIDs, URLs and quoted values
replaced by placeholders, cut to 300 characters (`minty_shared.errorinfo.scrub`, and `scrub` in
`@minty/shared/tracker`, which match); left empty when unsure.

## The front ends - `@minty/shared/tracker` (v0.74)

Each web draws `components/ui/UsageTrackerHost.tsx` once in its root layout, beside
`SessionExpiredHost`. The ids: `client_event_id` (a new UUID per event), `session_id` (per tab,
sessionStorage), `anonymous_id` (localStorage, kept across sign-in). `device` comes from the
window's width; `app_version` is the build's commit (`VERCEL_GIT_COMMIT_SHA`, `dev` locally).

Page events go in batches by `navigator.sendBeacon` (a `text/plain` body, so no preflight) every
15 s and when the page is hidden; errors go at once. A failed send is dropped; nothing waits on it.

Errors reach it from: the shared `InlineAlert` (danger) and `Field` (`errorCode`, else
`unspecified` / `field_invalid`); each app's error toast (`trackErrorToast`: the code and request id
of the call that failed in the 3 s before it, else `toast_error`); each app's API client, which
sends a fresh `X-Request-ID` and the tab's `X-Minty-Session` on every call and notes a failure
(`noteFailure`); and the crash screen, `app/error.tsx` and `app/global-error.tsx` =
`@minty/shared/errorBoundary` (the house sentence and Try again). An error from before the
tracker started (a crash on the first render) is held and sent once it has.

## Ingest - `POST /api/v1/ui-events` (this service, `hub/ui_events.py`)

From the four front ends only (403 otherwise; the WARNING names the request's Origin, `origin=None` when it has none, since 2026-12-24). Refuses a whole batch over 64 KB (413), not JSON or
not the shape, with an unknown `app` or event type, or over 50 events (400), and past 600 events
per tab or 3,000 per address in 10 minutes (429 - the address is hashed in memory, never stored).
A single bad event is dropped and counted. Duplicates are dropped by `client_event_id`.

The server fills `user_id` (the bearer, else the session cookie, else nobody - never a 401),
`entity_id` (only a company the person may open), `received_at`, `is_internal`
(`@oliveandvinehk.com` / `@dailyminty.com`), `entity_role`, `xero_connected` and `plan_phase`.

Open past the Terms gate (`hub/terms_gate.py`).

## The APIs' rows - `minty_shared.django.ui_events` (minty-shared-py v0.39)

`ApiErrorEventMiddleware` in all five APIs (`MINTY_UI_EVENT_SERVICE` names each one). Every API
reads `X-Request-ID` or makes one, sends it back, and puts it on its rows; each API's CORS allows
`X-Request-ID` and `X-Minty-Session`. `record_job_error(job_name, exc, ...)` writes a `job_error`.
Writing a row never fails the request or the job: a failed write is one ERROR log line. A row is
written in its own savepoint, so code that rolls back records after the rollback.

**Storms:** more than 20 rows a minute for the same failure (service, type, job or endpoint, stack
hash, code) write nothing more that minute; the next minute's first row carries
`props.repeat_count`, the number left out.

The jobs (`job_name`):

| Service | Jobs |
|---|---|
| accounts-api | `xero_sync`, `xero_token_refresh`, `email_sign_in_code`, `email_invitation`, `email_contact`, `ui_event_prune` |
| petty-cash-api | `xero_publish_report` |
| payment-request-api | `xero_publish_bill`, `xero_sync_request` |
| subscription-api | `email_<event>` (`email_billing` for an unknown event), `scheduler_<step>` |
| onboarding-api | none yet |

There are no Stripe webhooks (charges are synchronous), so no webhook or bounce rows.

## Retention

By `received_at`: page events 90 days, errors (`error_shown`, `js_error`, `api_error`,
`job_error`) 180 days. The first batch a worker takes after 24 hours prunes in the background in
batches of 5,000, under an advisory lock; `python manage.py prune_ui_events` does it by hand. A
failed prune is a `job_error` row (`ui_event_prune`).

## Open points

- No consent gate: the privacy and cookie policies cover usage data, but the cookie policy calls
  analytics optional "where appropriate" - flagged for the owner and legal review.
- payment-request-api still pins minty-db v0.28; its `ui_event` writes go through raw SQL, so it
  works, but its test suite cannot run against a v0.39 database until the pin moves.
