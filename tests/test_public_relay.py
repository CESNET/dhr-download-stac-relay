"""Public datasets are relayed by redirecting to a presigned URL."""

import logging

import pytest


@pytest.mark.parametrize(
    ("url", "bucket"),
    [
        ("/era5/foo.nc", "bucket-era5"),
        ("/e-obs/foo.zarr", "bucket-eobs"),
        ("/landsat/foo.tar", "bucket-landsat"),
        ("/focal/foo.tif", "bucket-focal"),
    ],
)
def test_public_paths_redirect_to_a_presigned_url(client, url, bucket):
    _, response = client.get(url, follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["location"].startswith(f"https://s3.invalid.test/{bucket}/foo.")


def test_head_returns_object_metadata(client):
    _, response = client.head("/era5/foo.nc")

    assert response.status_code == 200
    assert response.headers["content-length"] == "42"
    assert response.headers["content-type"] == "image/tiff"


def test_unknown_path_is_404_not_500(client):
    _, response = client.get("/bogus/foo")

    assert response.status_code == 404


def test_root_is_404_not_500(client):
    _, response = client.get("/")

    assert response.status_code == 404


def test_unsupported_method_is_405_not_500(client):
    _, response = client.post("/era5/foo.nc")

    assert response.status_code == 405


def test_unsupported_method_on_protected_path_is_405(client):
    # Routing is decided before authorisation, and that is fine: the method is not
    # supported at all, so nothing about the protected object is revealed.
    _, response = client.post("/focal/nukleus/foo.tif")

    assert response.status_code == 405


def test_dot_dot_segments_are_normalised_instead_of_rejected(client):
    _, response = client.get("/era5/a/../b.nc", follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["location"].startswith(
        "https://s3.invalid.test/bucket-era5/b.nc"
    )


def test_two_dots_inside_a_file_name_are_allowed(client):
    # The old check `".." in path` rejected legitimate names such as "a..b.nc".
    _, response = client.get("/era5/a..b.nc", follow_redirects=False)

    assert response.status_code == 302
    assert "/a..b.nc" in response.headers["location"]


def test_presigned_url_signature_is_not_logged(client, caplog):
    # A presigned URL is a bearer credential for the object; logging it would turn
    # the log file into a source of valid, time-limited download links.
    with caplog.at_level(logging.INFO):
        _, response = client.get("/era5/foo.nc", follow_redirects=False)

    assert response.status_code == 302

    logged = "\n".join(record.getMessage() for record in caplog.records)

    assert "X-Amz-Signature" not in logged
    assert "foo.nc" in logged


def test_health_requests_are_not_logged(client, caplog):
    # Otherwise a 10s probe interval writes ~8600 lines per pod per day.
    with caplog.at_level(logging.INFO):
        _, response = client.get("/health")

    assert response.status_code == 200

    # Only the application's own loggers matter here: caplog also sees the httpx test
    # client's request line, which mentions the URL by definition.
    logged = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name in {"main", "file_routes", "auth"}
    )

    assert logged == ""


def test_every_request_writes_exactly_one_access_line(client, caplog):
    # The request id comes from a logging filter, so a request that logs several
    # things must still produce one access line - not zero, not two.
    with caplog.at_level(logging.INFO):
        _, response = client.get("/era5/foo.nc", follow_redirects=False)

    assert response.status_code == 302

    access = [
        message
        for message in (record.getMessage() for record in caplog.records)
        if message.startswith("access ")
    ]

    assert len(access) == 1
    assert "GET /era5/foo.nc" in access[0]
