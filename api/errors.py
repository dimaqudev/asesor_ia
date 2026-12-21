"""One error format for every route: {"error": {code, message, trace_id?, request_id?}}, message in Spanish and with
no internals (SPEC-api, Errores). Domain exceptions are mapped here, so routes contain no try/except."""
from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from advisor.agent import AlreadyDecided, ApprovalNotFound, ApprovalPending, SessionBusy, UnknownSession
from knowledge.build import BuildError
from knowledge.catalog import CatalogError
from knowledge.repo import NoData, UnknownTicker
from ops.store import InvalidClientData, PortfolioChanged, UnknownClient, UnknownTicket

log = logging.getLogger(__name__)


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra: str | None):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.extra = {k: v for k, v in extra.items() if v}


NOT_FOUND = {
    UnknownSession: "La conversación no existe.", ApprovalNotFound: "No hay una orden por confirmar con ese id.",
    UnknownClient: "El cliente no existe.", UnknownTicket: "La orden no existe.",
    UnknownTicker: "El activo no está en el catálogo.",
}
CONFLICT = {
    AlreadyDecided: ("already_decided", "Esa orden ya fue confirmada o rechazada."),
    SessionBusy: ("session_busy", "La respuesta anterior sigue en curso. Espera a que termine."),
    PortfolioChanged: ("conflict", "La cartera cambió mientras la editabas. Recárgala y vuelve a intentarlo."),
}


def _body(status: int, code: str, message: str, **extra) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message, **extra}}, status_code=status)


def _validation_message(e: RequestValidationError) -> str:
    """Names the fields, never echoes the values."""
    fields = dict.fromkeys(".".join(str(p) for p in err["loc"][1:]) or "cuerpo" for err in e.errors())
    return f"Revisa estos campos: {', '.join(fields)}."


def install(app: FastAPI) -> None:
    """Every error leaves the API in one format: {"error": {"code", "message", ...}}."""
    _domain_handlers(app)
    _table_handlers(app)
    _framework_handlers(app)


def _domain_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def api_error(_: Request, e: ApiError) -> JSONResponse:
        return _body(e.status, e.code, e.message, **e.extra)

    @app.exception_handler(ApprovalPending)
    async def approval_pending(_: Request, e: ApprovalPending) -> JSONResponse:
        return _body(409, "approval_pending", "Hay una orden por confirmar: confírmala o recházala primero.",
                     request_id=e.request_id)

    @app.exception_handler(NoData)
    async def no_data(_: Request, e: NoData) -> JSONResponse:
        return _body(404, "not_found", "No hay datos estructurados de ese activo.")

    @app.exception_handler(BuildError)
    async def build_error(_: Request, e: BuildError) -> JSONResponse:
        log.error("knowledge.db rebuild failed: %s", e)
        return _body(503, "rebuild_failed", "No se pudo reconstruir la base de empresas; el cambio se deshizo. "
                                            "Intenta de nuevo en un momento.")


def _table_handlers(app: FastAPI) -> None:
    """Domain errors whose answer comes from the NOT_FOUND and CONFLICT tables, and invalid input."""
    async def not_found(_: Request, e: Exception) -> JSONResponse:
        return _body(404, "not_found", NOT_FOUND[type(e)])

    async def conflict(_: Request, e: Exception) -> JSONResponse:
        return _body(409, *CONFLICT[type(e)])

    async def invalid(_: Request, e: Exception) -> JSONResponse:
        return _body(422, "validation_error", f"{str(e)[:1].upper()}{str(e)[1:]}.")

    for exc in NOT_FOUND:
        app.add_exception_handler(exc, not_found)
    for exc in CONFLICT:
        app.add_exception_handler(exc, conflict)
    for exc in (InvalidClientData, CatalogError):
        app.add_exception_handler(exc, invalid)


def _framework_handlers(app: FastAPI) -> None:
    @app.exception_handler(RequestValidationError)
    async def validation(_: Request, e: RequestValidationError) -> JSONResponse:
        return _body(422, "validation_error", _validation_message(e))

    @app.exception_handler(HTTPException)
    async def http(_: Request, e: HTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(e.status_code, "http_error")
        return _body(e.status_code, code, "La ruta no existe." if e.status_code == 404 else "Petición no admitida.")

    @app.exception_handler(Exception)
    async def unexpected(_: Request, e: Exception) -> JSONResponse:
        log.error("unhandled error", exc_info=e)
        return _body(500, "internal_error", "Ocurrió un error interno.")
