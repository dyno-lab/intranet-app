from __future__ import annotations

import logging


def _strip_access_query(record: logging.LogRecord) -> bool:
    # Uvicorn's AccessFormatter builds the request line from args, before rendering.
    args = record.args
    if (
        isinstance(args, tuple)
        and len(args) == 5
        and isinstance(args[2], str)
        and "?" in args[2]
        and isinstance(record.msg, str)
        and " HTTP/" in record.msg
    ):
        client, method, target, version, status = args
        record.args = (client, method, target.partition("?")[0], version, status)
    return True


def install_access_log_filter() -> None:
    """Remove query strings from Uvicorn HTTP access logs before any handler runs."""
    logging.getLogger("uvicorn.access").addFilter(_strip_access_query)
