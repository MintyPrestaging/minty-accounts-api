"""A failed call to Xero as a ``job_error`` row in ``ui_event`` (the user, 2026-12-22): errors
readable from the database alone. The caller logs as before and carries on as before; the row
never fails it (``minty_shared.django.ui_events.record_job_error``)."""

from __future__ import annotations

from minty_shared.django.ui_events import record_job_error


class XeroAnswered(Exception):
    """Xero answered, but not with what was asked: a status other than 200, or a body that was not
    JSON. Never raised: it names the row (``error_class``, ``error_code`` ``XERO_HTTP_<status>``)."""

    def __init__(self, what: str, status: int | None = None):
        super().__init__(f"Xero answered {status} for {what}" if status else f"Xero's {what} was not JSON")
        self.code = f"XERO_HTTP_{status}" if status else "XERO_NOT_JSON"


def failed(job_name: str, exc: BaseException) -> None:
    """One job_error row; the company and person are the ones bound to the log line, if any."""
    record_job_error(job_name, exc)
