"""Application entry point: build the Sanic app and wire the cross-cutting parts.

Everything that applies to *every* request lives here - logging setup, request
tagging, the health endpoint and the global error handler. The dataset routes and
their behaviour are in :mod:`file_routes`.

Run in production with::

    sanic main:app --workers=4

``python main.py`` works too but starts a single development worker.
"""

import logging

from sanic import Sanic
from sanic.exceptions import HTTPException
from sanic.response import json as json_response
from sanic.response import text

from config import config
from file_routes import bp as file_bp
from logging_config import set_request_id, setup_logging

# Initialize logging before importing anything that logs.
setup_logging()
logger = logging.getLogger(__name__)

#: Unauthenticated, storage-free endpoint used as the liveness/readiness probe.
HEALTH_PATH = "/health"

# Global app instance.
app_name = config.APP_NAME
app = Sanic(app_name)

# Register blueprints.
app.blueprint(file_bp)

# Forward Sanic logs to the root logger. Sanic configures its own handlers when the
# app instance is created, so this has to happen after Sanic(...).
for logger_name in [
    "sanic.root",
    "sanic.error",
    "sanic.access",
    "sanic.server",
    "sanic.websockets",
]:
    sanic_logger = logging.getLogger(logger_name)
    sanic_logger.handlers.clear()
    sanic_logger.propagate = True

# Configuration problems were collected during import, before logging existed.
config.log_startup_messages(logger)
logger.info("Starting %s", config.summary())


@app.get(HEALTH_PATH)
async def health(request):
    """Liveness/readiness probe.

    Must not touch S3: a storage outage makes downloads fail, it does not mean this
    process is broken, and restarting pods would not fix the storage. It is also
    unauthenticated because Kubernetes probes cannot send credentials.
    """

    return json_response({"status": "ok", "app": app_name})


@app.middleware("request")
async def log_request(request):
    """One access line per request, and the request id for every later log line.

    The request id is what connects a storage error, an auth denial and the access
    line for one download; without it, concurrent requests interleave into noise.
    """

    set_request_id(str(getattr(request, "id", None) or "-"))

    if request.path == HEALTH_PATH:
        # Probe traffic would otherwise dominate the log (~8 600 lines per pod per
        # day at a 10 s interval) and says nothing about real usage.
        return

    logger.info(
        "access %s %s %s",
        request.method,
        request.path,
        f"from {request.client_ip}" if request.client_ip else "",
    )


@app.exception(Exception)
async def handle_exception(request, exception):
    """Last line of defence: turn anything unhandled into a real HTTP response.

    Returning an exception object instead of a response is what previously produced
    ``ServerError(... (need HTTPResponse))`` and a 500 for ordinary client mistakes.
    """

    if isinstance(exception, HTTPException):
        # 400/404/405 are the client's problem, and are reported as such. Logging
        # them at ERROR would make routine probing indistinguishable from an
        # incident; Sanic already logs them on its own logger.
        return text(
            str(exception) or type(exception).__name__,
            status=exception.status_code,
            headers=exception.headers or None,
        )

    # An exception reaching this point had no handler, so the traceback written here
    # is the only record of it. Failures that a handler already reported are not
    # duplicated: file_routes answers those with a response instead of raising.
    logger.error(
        "Unhandled error",
        exc_info=(type(exception), exception, exception.__traceback__),
    )

    return text("Internal Server Error", status=500)


if __name__ == "__main__":
    # Development only. In production, use: sanic main:app --workers=N
    app.run(
        host=config.SANIC_HOST,
        port=config.SANIC_PORT,
        debug=False,
        # Left off: log_request() above is the access log, and Sanic's own would
        # print a second, less useful line for every request.
        access_log=False,
        auto_reload=False,
    )
