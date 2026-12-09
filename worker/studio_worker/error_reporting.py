"""Sanitized API errors that keep server filesystem paths out of HTTP responses."""

from __future__ import annotations

import logging

from fastapi import HTTPException

logger = logging.getLogger(__name__)


def sanitized_detail(message: str, exc: BaseException) -> str:
    """Log the full exception internally; return a curated message plus exception type."""
    logger.error("%s: %s", message, exc, exc_info=exc)
    return f"{message} ({type(exc).__name__})"


def http_error(status_code: int, message: str, exc: BaseException) -> HTTPException:
    """Build an HTTPException whose detail never exposes server filesystem paths."""
    return HTTPException(status_code=status_code, detail=sanitized_detail(message, exc))
