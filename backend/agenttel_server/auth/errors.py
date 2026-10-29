"""Refusals with a code the UI can act on.

    403 forbidden_role ──▶ the user's role can't do this (require_role, require_platform_admin)
    403 read_only_demo ──▶ READ_ONLY_DEMO refuses every change (middleware/read_only_demo.py)

The body is the API envelope with ``error`` as ``{code, message}``, plus ``detail``
repeating the message, so a client that shows ``detail`` (FastAPI's error key)
still shows a sentence.
"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse

FORBIDDEN_ROLE = "forbidden_role"
READ_ONLY_DEMO = "read_only_demo"


def coded_error(code: str, message: str) -> dict:
    return {"data": None, "error": {"code": code, "message": message}, "detail": message}


class ForbiddenRole(HTTPException):
    """403: the signed-in user's role can't do this. ``detail`` is the message."""

    def __init__(self, message: str) -> None:
        super().__init__(status_code=status.HTTP_403_FORBIDDEN, detail=message)


async def _forbidden_role(request: Request, exc: ForbiddenRole) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=coded_error(FORBIDDEN_ROLE, exc.detail))


def register_auth_error_handlers(app: FastAPI) -> None:
    """Without it (an app that doesn't call this), ForbiddenRole is a plain 403 ``{"detail": ...}``."""
    app.add_exception_handler(ForbiddenRole, _forbidden_role)
