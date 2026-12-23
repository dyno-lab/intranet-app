from __future__ import annotations

import logging


def _redact_access_target(record: logging.LogRecord) -> bool:
    # Uvicorn's AccessFormatter builds the request line from args, before rendering.
    args = record.args
    if (
        isinstance(args, tuple)
        and len(args) == 5
        and isinstance(args[2], str)
        and isinstance(record.msg, str)
        and " HTTP/" in record.msg
    ):
        client, method, target, version, status = args
        path = target.partition("?")[0]
        redacted = "/".join("{id}" if part.isdecimal() else part for part in path.split("/"))
        record.args = (client, method, redacted, version, status)
    return True


def install_access_log_filter() -> None:
    """Remove queries and mask numeric path segments in Uvicorn HTTP access logs."""
    logging.getLogger("uvicorn.access").addFilter(_redact_access_target)
