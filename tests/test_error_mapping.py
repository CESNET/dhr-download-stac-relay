"""Storage failures must be reported as themselves, not as an opaque 500.

Before this change every storage problem (including "this object does not exist")
became a 500 with a full traceback, so ordinary client behaviour - asking for a
missing asset, probing a path, sending a HEAD - filled the error log and could not be
distinguished from a real incident.
"""

from botocore.exceptions import ClientError, ReadTimeoutError

import file_routes
from s3_connector import S3Connector


def client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "from s3"}}, "HeadObject")


def test_missing_object_is_404(client, monkeypatch):
    def head_object(self, key):
        raise client_error("NoSuchKey")

    monkeypatch.setattr(S3Connector, "head_object", head_object)

    _, response = client.head("/era5/missing.nc")

    assert response.status_code == 404


def test_unsatisfiable_range_is_416(client, monkeypatch):
    def fetch_range_from_tar(self, key, offset, size):
        raise client_error("InvalidRange")

    monkeypatch.setattr(S3Connector, "fetch_range_from_tar", fetch_range_from_tar)

    _, response = client.get(
        "/landsat/scene.tar?tarMemberFile=band1.tif&offset=999999999&size=10"
    )

    assert response.status_code == 416


def test_storage_side_credentials_are_502(client, monkeypatch):
    # Our own access keys were rejected: that is an upstream/config fault on our
    # side, not something the caller can fix with different credentials.
    def head_object(self, key):
        raise client_error("AccessDenied")

    monkeypatch.setattr(S3Connector, "head_object", head_object)

    _, response = client.head("/era5/foo.nc")

    assert response.status_code == 502


def test_unreachable_storage_is_504(client, monkeypatch):
    def head_object(self, key):
        raise ReadTimeoutError(endpoint_url="https://s3.invalid.test")

    monkeypatch.setattr(S3Connector, "head_object", head_object)

    _, response = client.head("/era5/foo.nc")

    assert response.status_code == 504


def test_unconfigured_service_is_503(client, monkeypatch):
    def create_s3_connector(service_name):
        raise LookupError(f"S3 configuration not found for service '{service_name}'")

    monkeypatch.setattr(file_routes, "create_s3_connector", create_s3_connector)

    _, response = client.get("/era5/foo.nc", follow_redirects=False)

    assert response.status_code == 503


def test_unexpected_failure_is_500(client, monkeypatch):
    def generate_presigned_url(self, key, expires_in=3600):
        raise RuntimeError("boom")

    monkeypatch.setattr(S3Connector, "generate_presigned_url", generate_presigned_url)

    _, response = client.get("/era5/foo.nc", follow_redirects=False)

    assert response.status_code == 500
    assert response.content == b"Internal Server Error"


def test_real_error_is_still_logged(client, monkeypatch, caplog):
    import logging

    def generate_presigned_url(self, key, expires_in=3600):
        raise RuntimeError("boom")

    monkeypatch.setattr(S3Connector, "generate_presigned_url", generate_presigned_url)

    with caplog.at_level(logging.ERROR):
        _, response = client.get("/era5/foo.nc", follow_redirects=False)

    assert response.status_code == 500

    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]

    assert any("foo.nc" in record.getMessage() for record in errors)
    # The traceback has to reach the log, not just the client-facing status.
    assert any(record.exc_info for record in errors)
