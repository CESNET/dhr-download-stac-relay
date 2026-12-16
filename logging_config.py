"""Logging setup: one format, one place.

Every line the application writes looks the same::

    2026-12-16 12:30:01 [INFO] [6392] [3f2a1b] file_routes: Redirecting key=era5/x.nc
                                 |        |          |
                                 |        |          +-- module that logged
                                 |        +-- request id ("-" outside a request)
                                 +-- process id, to tell Sanic workers apart

Two rules keep it consistent:

* **Callers never format their own prefix.** The request id used to be spliced into
  every message by hand (``"[%s] ..." % request.id``), which drifted: some lines had
  it, some did not, and two different sources for the same value were in use. It is
  injected by :class:`RequestContextFilter` instead, so it cannot be forgotten.
* **Use lazy ``%s`` arguments**, never f-strings: ``logger.info("x=%s", x)``. With an
  f-string the message is built even when the level is disabled.

stdout is always configured; a rotating file is opt-in. See ``LOGGER__`` settings in
``config.py``.
"""

import contextvars
import logging
import logging.config

from config import config

#: Current request id. A ContextVar, because asyncio gives each request its own task
#: and therefore its own copy: setting it while handling a request cannot leak into a
#: concurrent request, which a plain module-level variable would.
_request_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "request_id",
    default="-",
)

#: Shown for log lines written outside of a request (start-up, background work).
NO_REQUEST_ID = "-"


def set_request_id(value: str) -> None:
    """Tag the current task, so every log line it writes carries this request id.

    Called from the request middleware in ``main.py``. There is no matching reset:
    the value lives in the request's own task context and disappears with it.
    """

    _request_id.set(value)


def get_request_id() -> str:
    return _request_id.get()


class RequestContextFilter(logging.Filter):
    """Attach the current request id to every record.

    Attached to the handlers, not to a single logger, so it also covers records that
    propagate in from Sanic's own loggers.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = _request_id.get()

        return True


def setup_logging() -> logging.Logger:
    """Configure root logging from ``config`` and return the root logger.

    Must run before anything else logs. Idempotent: Sanic workers re-import the app,
    and ``dictConfig`` replaces the handlers rather than stacking them.
    """

    formatter = {
        "format": (
            "%(asctime)s [%(levelname)s] [%(process)d] "
            "[%(request_id)s] %(name)s: %(message)s"
        ),
        "datefmt": "%Y-%m-%d %H:%M:%S",
    }

    handlers: dict[str, dict] = {
        "console": {
            "class": "logging.StreamHandler",
            "level": config.LOG_LEVEL,
            "formatter": "standard",
            "filters": ["request_id"],
            "stream": "ext://sys.stdout",
        },
    }

    root_handlers = ["console"]

    if config.LOG_TO_FILE:
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)

        handlers["file"] = {
            "class": "logging.handlers.TimedRotatingFileHandler",
            "level": config.LOG_LEVEL,
            "formatter": "standard",
            "filters": ["request_id"],
            "filename": str(config.LOG_DIR / config.LOG_FILE),
            "when": "midnight",
            "backupCount": 30,
            "encoding": "utf-8",
        }

        root_handlers.append("file")

    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {"standard": formatter},
            "filters": {
                "request_id": {"()": "logging_config.RequestContextFilter"},
            },
            "handlers": handlers,
            "loggers": {},
            "root": {
                "level": config.LOG_LEVEL,
                "handlers": root_handlers,
            },
        }
    )

    root_logger = logging.getLogger()
    root_logger.debug("Logging system initialized.")

    return root_logger
