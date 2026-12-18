"""
Sentry options and the hook that strips each event down to the error type,
code locations and route. Settings import this module while Django loads,
so it must not import models.
"""

import logging
from typing import Any
from urllib.parse import urlsplit

from django.urls import resolve
from sentry_sdk.integrations.atexit import AtexitIntegration
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.integrations.excepthook import ExcepthookIntegration
from sentry_sdk.integrations.logging import LoggingIntegration

_LOGGER = "litigant_portal"


def _from_allowed_logger(record: logging.LogRecord) -> bool:
    if getattr(record, "source", None) == "browser":
        return False
    return record.name == _LOGGER or record.name.startswith(f"{_LOGGER}.")


def _lp_logger_exception(record: logging.LogRecord) -> dict | None:
    """Rebuild the exception lp_logger reports as code locations only."""
    error = getattr(record, "error", None)
    if not error or not error.get("stack"):
        return None
    return {
        "type": str(getattr(record, "event_type", "")).rpartition(".")[2],
        "stacktrace": {
            "frames": [
                {
                    "filename": frame["file"],
                    "function": frame["function"],
                    "lineno": frame["line"],
                }
                for frame in error["stack"]
            ]
        },
    }


def _route(url: str) -> str | None:
    try:
        return "/" + resolve(urlsplit(url).path).route
    except Exception:
        # A failing hook drops the event; an unknown path should not.
        return None


def before_send(event: dict[str, Any], hint: dict[str, Any]) -> dict | None:
    record = hint.get("log_record")
    if record is not None and not _from_allowed_logger(record):
        return None

    request = event.get("request")
    if request:
        route = _route(request.get("url", ""))
        event["request"] = {"method": request.get("method")}
        if route:
            event["request"]["url"] = route

    # The SDK falls back to the real path when it cannot resolve one.
    if (event.get("transaction_info") or {}).get("source") != "route":
        event.pop("transaction", None)

    for exception in (event.get("exception") or {}).get("values", []):
        exception.pop("value", None)
    if record is not None and "exception" not in event:
        exception = _lp_logger_exception(record)
        if exception:
            event["exception"] = {"values": [exception]}

    if "logentry" in event:
        event["logentry"] = {"message": event["logentry"].get("message")}
    event.pop("extra", None)
    return event


def sentry_options(*, dsn: str, environment: str, release: str) -> dict:
    return {
        "dsn": dsn,
        "environment": environment,
        "release": release,
        "before_send": before_send,
        "send_default_pii": False,
        "include_local_variables": False,
        "max_request_body_size": "never",
        "max_breadcrumbs": 0,
        "default_integrations": False,
        "auto_enabling_integrations": False,
        "integrations": [
            DjangoIntegration(),
            LoggingIntegration(level=None, event_level=logging.ERROR),
            ExcepthookIntegration(),
            AtexitIntegration(),
        ],
    }
