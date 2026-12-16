"""Logging consistency.

The point of these tests is the format contract: one shape for every line, with the
request id and the module attached automatically so that a caller cannot forget.
Both are easy to undo by accident - a new handler without the filter, or a format
string that drops a field - and the failure is silent (a missing id, or a
``KeyError`` while formatting), so it is pinned here instead.
"""

import io
import logging
import tempfile
from pathlib import Path

import pytest

import logging_config


@pytest.fixture(autouse=True)
def clean_request_id():
    """A request id set by one test must not follow the others around."""

    logging_config.set_request_id(logging_config.NO_REQUEST_ID)

    yield

    logging_config.set_request_id(logging_config.NO_REQUEST_ID)


@pytest.fixture
def restore_logging():
    """Undo handler/format changes so a test cannot affect the rest of the suite."""

    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    saved_filters = [(handler, list(handler.filters)) for handler in root.handlers]

    yield

    root.setLevel(saved_level)
    root.handlers[:] = saved_handlers

    for handler, filters in saved_filters:
        handler.filters[:] = filters


def test_filter_stamps_the_current_request_id():
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "message", (), None)

    logging_config.RequestContextFilter().filter(record)

    assert record.request_id == logging_config.NO_REQUEST_ID


def test_filter_uses_the_value_set_for_the_task():
    logging_config.set_request_id("abc123")
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "message", (), None)

    logging_config.RequestContextFilter().filter(record)

    assert record.request_id == "abc123"


def test_request_ids_do_not_leak_between_tasks():
    # Two concurrent requests run in parallel; a shared variable would show request
    # A's id on request B's lines, which makes a log unreadable under load.
    import asyncio

    seen: dict[str, str] = {}

    async def handle(name: str) -> None:
        logging_config.set_request_id(name)
        await asyncio.sleep(0)  # let the other task run
        seen[name] = logging_config.get_request_id()

    async def main() -> None:
        await asyncio.gather(handle("first"), handle("second"))

    asyncio.run(main())

    assert seen == {"first": "first", "second": "second"}


def test_the_shipped_format_names_every_field(restore_logging):
    logging_config.setup_logging()
    root = logging.getLogger()

    assert root.handlers, "setup_logging() configured no handlers"

    for handler in root.handlers:
        # The format asks for %(request_id)s, so the filter has to be attached:
        # without it, every single line raises KeyError while being formatted.
        assert any(
            isinstance(f, logging_config.RequestContextFilter) for f in handler.filters
        ), f"handler {handler!r} is missing the request id filter"

        fmt = handler.formatter._fmt

        for field in (
            "%(asctime)s",
            "%(levelname)s",
            "%(process)d",
            "%(request_id)s",
            "%(name)s",
        ):
            assert field in fmt, f"{handler!r} format is missing {field}"


def test_a_line_renders_with_level_module_and_request_id(restore_logging):
    # End-to-end through the real formatter, because the interesting failures happen
    # at format time rather than in the call site.
    logging_config.setup_logging()
    root = logging.getLogger()
    shipped = root.handlers[0].formatter

    # The suite runs with the log level raised (LOGGER__LOG_LEVEL=40), so a WARNING
    # would be dropped before it ever reached the handler.
    root.setLevel(logging.WARNING)

    stream = io.StringIO()
    probe = logging.StreamHandler(stream)
    probe.setFormatter(logging.Formatter(shipped._fmt, shipped.datefmt))
    probe.addFilter(logging_config.RequestContextFilter())
    root.handlers[:] = [probe]

    logging_config.set_request_id("req-42")
    logging.getLogger("my_module").warning("hello %s", "world")

    out = stream.getvalue()

    assert "[WARNING]" in out
    assert "[req-42]" in out
    assert "my_module: hello world" in out
    # The id is stamped, not interpolated into the message by the caller.
    assert "req-42" not in out.split("my_module")[1]


def test_the_file_handler_is_configured_the_same_way(restore_logging, monkeypatch):
    # docker-compose turns file logging on. A file handler that renders the same
    # format without the filter would raise KeyError for every line it writes, i.e.
    # the failure would appear only in the deployment that uses it.
    from config import config

    monkeypatch.setattr(config, "LOG_TO_FILE", True)
    monkeypatch.setattr(config, "LOG_DIR", Path(tempfile.mkdtemp()))

    logging_config.setup_logging()

    file_handlers = [
        h for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler)
    ]

    assert len(file_handlers) == 1

    for handler in logging.getLogger().handlers:
        assert any(
            isinstance(f, logging_config.RequestContextFilter) for f in handler.filters
        )
        assert "%(request_id)s" in handler.formatter._fmt


def test_denied_request_is_logged_once(client, caplog, auth):
    # authenticate() states the reason; the router must not report the same event
    # again as a second warning.
    with caplog.at_level(logging.INFO):
        _, response = client.get("/focal/nukleus/x.tif", headers=auth("alice", "wrong"))

    assert response.status_code == 401

    def is_denial(record):
        return record.levelno >= logging.WARNING and "Invalid credentials" in record.getMessage()

    denials = [record for record in caplog.records if is_denial(record)]

    assert len(denials) == 1
