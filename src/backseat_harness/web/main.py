"""Web app factory (steps 3-8): localhost allowlist + homepage, workspace, search,
task, chat, shell routes."""

from __future__ import annotations

import logging
from collections.abc import Iterable

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse

from backseat_harness.web.routes import ask as ask_routes
from backseat_harness.web.routes import chat as chat_routes
from backseat_harness.web.routes import files as files_routes
from backseat_harness.web.routes import index as index_routes
from backseat_harness.web.routes import plan as plan_routes
from backseat_harness.web.routes import search as search_routes
from backseat_harness.web.routes import shell as shell_routes
from backseat_harness.web.routes import task as task_routes
from backseat_harness.web.routes import workspace as workspace_routes
from backseat_harness.web.security import HostOriginAllowlistMiddleware

#: Unhandled web errors log here with their traceback (5.5): the 2026-11-15
#: 500 on the task page reached no log, so it was undiagnosable. The
#: ``daemon.web`` logger propagates to ``daemon``, whose handler appends to
#: ``~/.backseat/daemon.log`` when the web app runs inside the daemon; a
#: standalone ``web`` process has no daemon handler, so the record falls
#: through to stderr.
_web_errors = logging.getLogger("daemon.web")


def _log_unhandled_error(request: Request, exc: Exception) -> PlainTextResponse:
    """Log an unhandled error's traceback, then return the default 500 body.

    ``exc_info`` is passed explicitly: Starlette runs a sync handler in a
    worker thread, where the implicit ``sys.exc_info()`` context is empty.
    Starlette's error middleware re-raises after this returns, so what the
    client sees and what uvicorn does with the exception are unchanged; this
    handler's only job is the durable traceback.
    """
    _web_errors.error(
        "unhandled error serving %s %s",
        request.method,
        request.url.path,
        exc_info=exc,
    )
    return PlainTextResponse("Internal Server Error", status_code=500)


def create_app(port: int = 8090, extra_hosts: Iterable[str] = ()) -> FastAPI:
    """Create the web FastAPI app with localhost-only allowlist.

    ``extra_hosts`` adds Host/Origin strings beyond localhost (caddy mode's
    site addresses); empty keeps the localhost-only allowlist.
    """
    app = FastAPI(title="backseat-harness web")
    app.add_middleware(HostOriginAllowlistMiddleware, port=port, extra_hosts=tuple(extra_hosts))
    app.add_exception_handler(Exception, _log_unhandled_error)
    app.include_router(index_routes.router)
    app.include_router(workspace_routes.router)
    app.include_router(files_routes.router)
    app.include_router(search_routes.router)
    app.include_router(task_routes.router)
    app.include_router(ask_routes.router)
    app.include_router(plan_routes.router)
    app.include_router(chat_routes.router)
    app.include_router(shell_routes.router)
    return app
