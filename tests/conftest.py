"""Shared fixtures.

The environment is configured here, at import time and before any application module
is imported, because ``config.py`` reads the environment when it is imported.
``load_dotenv()`` does not override variables that are already set, so a developer's
local ``.env`` cannot leak real credentials into the test run.

Storage is faked at the ``S3Connector`` level: the tests exercise routing,
authorisation, validation and error mapping, all of which live above the S3 client.
"""

import base64
import json
import os
import sys
from pathlib import Path

# The application modules live in the repository root. `pytest.ini` puts that root on
# sys.path through `pythonpath`; this line makes the suite independent of how pytest was
# invoked. It matters because the `pytest` console script does not add the current
# directory to sys.path while `python -m pytest` does, and that difference once turned
# CI red on `import main` while every local run was green.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

TEST_PASSWORD = "correct battery horse"

os.environ.update(
    {
        "BASE__APP_NAME": "relay-tests",
        "LOGGER__LOG_LEVEL": "40",
        "LOGGER__LOG_TO_FILE": "false",
        "AUTH__USERS": json.dumps({"focal": {"alice": TEST_PASSWORD}}),
        "S3__SERVICES": json.dumps(
            {
                name: {
                    "host_base": "https://s3.invalid.test",
                    "host_bucket": f"bucket-{name}",
                    "access_key": "test-access-key",
                    "secret_key": "test-secret-key",
                }
                for name in ("era5", "eobs", "landsat", "focal")
            }
        ),
        # Each restricted path is listed on its own: matching stops at a directory
        # boundary, so "nukleus" does NOT cover "nukleus-indices". See
        # config.auth_scope_for and tests/test_config.py::test_a_sibling_path_*.
        "RELAY__PROTECTED_PREFIXES": json.dumps(
            {
                "focal": [
                    "nukleus",
                    "nukleus-indices",
                    "up-wf3-test/nukleus_monthly",
                ]
            }
        ),
        "RELAY__MAX_RANGE_BYTES": "4096",
    }
)

import pytest  # noqa: E402  (imported after the environment is prepared)
from sanic_testing import TestManager  # noqa: E402
from sanic_testing.reusable import ReusableClient  # noqa: E402

import main  # noqa: E402
from s3_connector import S3Connector  # noqa: E402


def basic_auth(username: str, password: str) -> dict:
    token = base64.b64encode(f"{username}:{password}".encode()).decode()

    return {"Authorization": f"Basic {token}"}


class FakeStream:
    """Stand-in for botocore's StreamingBody."""

    def __init__(self, payload: bytes = b""):
        self._payload = payload
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        chunk, self._payload = self._payload[:size], self._payload[size:]

        return chunk

    def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def fake_storage(monkeypatch):
    """Keep every request away from a real S3 endpoint."""

    def generate_presigned_url(self, key, expires_in=3600):
        return f"https://s3.invalid.test/{self.bucket}/{key}?X-Amz-Signature=deadbeef"

    def head_object(self, key):
        return {"ContentLength": 42, "ContentType": "image/tiff"}

    def fetch_range_from_tar(self, key, offset, size):
        return FakeStream(b"x" * size)

    monkeypatch.setattr(S3Connector, "generate_presigned_url", generate_presigned_url)
    monkeypatch.setattr(S3Connector, "head_object", head_object)
    monkeypatch.setattr(S3Connector, "fetch_range_from_tar", fetch_range_from_tar)


@pytest.fixture(scope="session")
def client():
    """One server for the whole session; a new one per request takes ~10s."""

    # ReusableClient needs the TestClient descriptors registered on the app.
    TestManager(main.app)

    with ReusableClient(main.app) as reusable:
        yield reusable


@pytest.fixture
def auth():
    """Build a Basic auth header: auth("alice", TEST_PASSWORD)."""

    return basic_auth


@pytest.fixture(scope="session")
def valid_auth() -> dict:
    return basic_auth("alice", TEST_PASSWORD)
