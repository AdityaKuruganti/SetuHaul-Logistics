"""Public endpoints of the api (no sign-in): the page configuration and the portal's customer lookup live elsewhere."""
from __future__ import annotations

from fastapi import APIRouter, Request

from setuhaul.api import present
from setuhaul.api import schemas as m
from setuhaul.api.deps import settings_of

router = APIRouter(tags=["config"])


@router.get("/config", response_model=m.ConfigOut)
def page_config(request: Request) -> dict:
    """What every page needs before it renders: poll and refresh intervals, the driver message cap and fallback texts,
    whether Swagger is on, which roles may open traces and costs, the sentences for every result code and the value
    lists for filters. No secrets and no personal data."""
    s = settings_of(request)
    return {
        "console_poll_seconds": s.console_poll_seconds, "driver_poll_seconds": s.driver_poll_seconds,
        "portal_refresh_s": s.portal_refresh_s, "max_driver_message_chars": s.max_driver_message_chars,
        "driver_reply_busy": s.driver_reply_busy, "driver_reply_failed": s.driver_reply_failed,
        "api_docs_enabled": s.docs_enabled, "trace_cost_roles": list(s.trace_cost_roles),
        "default_timezone": s.default_timezone, "messages": present.MESSAGES,
        "enums": {"step_labels": present.STEP_LABELS, "board_statuses": list(present.BOARD_STATUSES),
                  "board_alerts": list(present.BOARD_ALERTS), "escalation_triggers": list(present.ESCALATION_TRIGGERS),
                  "resolution_codes": list(present.RESOLUTION_CODES), "trace_kinds": list(present.TRACE_KINDS),
                  "case_types": list(present.CASE_TYPES)},
    }
