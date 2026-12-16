"""Safe, structured WebSocket disconnect telemetry.

This module deliberately extracts protocol metadata only. It never reads close
reasons, headers, payloads, or exception messages.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

_SAFE_TYPE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,79}$")


def safe_exception_type(exception: BaseException | None) -> str | None:
    if exception is None:
        return None
    name = type(exception).__name__
    if _SAFE_TYPE_RE.fullmatch(name):
        return name
    return "Other"


def _close_code(close: Any) -> int | None:
    code = getattr(close, "code", None)
    if isinstance(code, bool) or not isinstance(code, int):
        return None
    return int(code)


def _protocol(websocket: Any) -> Any:
    return getattr(websocket, "protocol", None)


def _os_error_errno(exception: BaseException | None, websocket: Any) -> int | None:
    candidates = [exception]
    if exception is not None:
        candidates.extend(
            [
                getattr(exception, "__cause__", None),
                getattr(exception, "__context__", None),
            ]
        )
    candidates.extend(
        [
            getattr(websocket, "recv_exc", None),
            getattr(_protocol(websocket), "parser_exc", None),
        ]
    )
    seen: set[int] = set()
    for candidate in candidates:
        if candidate is None or id(candidate) in seen:
            continue
        seen.add(id(candidate))
        if isinstance(candidate, OSError) and isinstance(candidate.errno, int):
            return int(candidate.errno)
    return None


def _close_order(protocol: Any) -> str:
    order = getattr(protocol, "close_rcvd_then_sent", None)
    if order is True:
        return "received_then_sent"
    if order is False:
        return "sent_then_received"
    return "unknown"


def build_close_event(
    *,
    session_id: str | None,
    started_monotonic: float | None,
    websocket: Any,
    exception: BaseException | None = None,
) -> dict[str, Any]:
    protocol = _protocol(websocket)
    received = getattr(protocol, "close_rcvd", None)
    sent = getattr(protocol, "close_sent", None)
    if started_monotonic is None:
        age_seconds = None
    else:
        age_seconds = round(max(0.0, time.monotonic() - started_monotonic), 3)
    return {
        "event": "websocket_connection_closed",
        "session_id": session_id,
        "age_seconds": age_seconds,
        "received_close_code": _close_code(received),
        "sent_close_code": _close_code(sent),
        "close_order": _close_order(protocol),
        "exception_type": safe_exception_type(exception),
        "os_error_errno": _os_error_errno(exception, websocket),
    }


def emit_connection_close(
    logger: Any,
    *,
    session_id: str | None,
    started_monotonic: float | None,
    websocket: Any,
    exception: BaseException | None = None,
    tag: str = "connection",
) -> dict[str, Any]:
    event = build_close_event(
        session_id=session_id,
        started_monotonic=started_monotonic,
        websocket=websocket,
        exception=exception,
    )
    serialized = json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    safe_message = serialized.replace("{", "{{").replace("}", "}}")
    logger.bind(tag=tag).info(f"websocket_connection_closed {safe_message}", **event)
    return event
