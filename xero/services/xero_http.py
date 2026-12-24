"""Every call accounts-api makes to Xero's accounting API goes through ``send`` (2026-12-24): first a
turn in the organisation's budget that every Minty service and worker shares
(``minty_shared.django.xero_gate``: Xero allows 60 calls a minute and 5 at once per organisation,
and Payment Request's publish, Petty Cash's publish and this sync all spend it), then Xero's own 429
waited out where ``minty_shared.ratelimit`` allows. A turn too far off answers as Xero's 429 does,
without calling Xero, so each caller's existing refusal path applies.
"""

from __future__ import annotations

import requests
from minty_shared.django import xero_gate


def send(verb: str, url: str, **kwargs) -> requests.Response:
    """``requests.<verb>(url, **kwargs)`` in the organisation's shared Xero budget. Raises
    ``requests.RequestException`` when Xero can't be reached."""
    return xero_gate.send(verb, url, **kwargs)
