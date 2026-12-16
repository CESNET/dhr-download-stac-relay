"""Access control for protected S3 key paths.

The exact case that used to leak is
test_protected_path_cannot_be_bypassed_with_an_empty_segment: authorisation was tied
to which route matched, and ``GET /focal//nukleus/x.tif`` matched the public
``/focal/<path>`` route, which happily produced a presigned URL for the protected
object.
"""

import pytest

PROTECTED = [
    "/focal/nukleus/x.tif",
    "/focal/nukleus/a/b/c.tif",  # any depth below the listed path
    "/focal/nukleus-indices/x.tif",  # listed separately, not covered by "nukleus"
    "/focal/up-wf3-test/nukleus_monthly/x.tif",
]


@pytest.mark.parametrize("url", PROTECTED)
def test_protected_path_requires_credentials(client, url):
    _, response = client.get(url)

    assert response.status_code == 401
    assert "WWW-Authenticate" in response.headers


@pytest.mark.parametrize("url", PROTECTED)
def test_head_on_protected_path_requires_credentials(client, url):
    # A HEAD must not leak object size or content type either.
    _, response = client.head(url)

    assert response.status_code == 401


@pytest.mark.parametrize("url", PROTECTED)
def test_protected_path_allows_valid_credentials(client, url, valid_auth):
    _, response = client.get(url, headers=valid_auth, follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["location"].startswith(
        "https://s3.invalid.test/bucket-focal/"
    )


@pytest.mark.parametrize(
    "url",
    [
        # The bypass that worked before: Sanic collapsed the empty segment and the
        # public /focal/<path> route served the protected key.
        "/focal//nukleus/x.tif",
        "/focal//nukleus-indices/x.tif",
        # Trailing/duplicated slashes must not change the verdict either.
        "/focal///nukleus/x.tif",
        "/focal/./nukleus/x.tif",
        "/focal/up-wf3-test/nukleus_monthly/../nukleus_monthly/x.tif",
    ],
)
def test_protected_path_cannot_be_bypassed_with_an_empty_segment(client, url):
    _, response = client.get(url, follow_redirects=False)

    assert response.status_code == 401


def test_wrong_password_is_rejected(client, auth):
    _, response = client.get("/focal/nukleus/x.tif", headers=auth("alice", "wrong"))

    assert response.status_code == 401


def test_unknown_user_is_rejected(client, auth):
    _, response = client.get("/focal/nukleus/x.tif", headers=auth("mallory", "hunter2"))

    assert response.status_code == 401


def test_malformed_authorization_header_is_rejected(client):
    _, response = client.get(
        "/focal/nukleus/x.tif", headers={"Authorization": "Basic not-base64!!!"}
    )

    assert response.status_code == 401


def test_unparsable_credentials_are_rejected(client):
    # "Basic Zm9v" decodes to "foo", i.e. no "user:password" separator.
    _, response = client.get(
        "/focal/nukleus/x.tif", headers={"Authorization": "Basic Zm9v"}
    )

    assert response.status_code == 401


@pytest.mark.parametrize(
    "url",
    [
        # The reason matching stops at a directory boundary: none of these is the
        # listed path or below it, so none of them is protected.
        "/focal/nukleus-extra/x.tif",
        "/focal/nukleus_extra/x.tif",
        "/focal/nukleusx/x.tif",
        "/focal/up-wf3-test/other_product/x.tif",
        "/focal/public/nukleus/x.tif",  # the name appears, but not at the root
    ],
)
def test_a_path_that_only_looks_like_a_protected_one_stays_public(client, url):
    _, response = client.get(url, follow_redirects=False)

    assert response.status_code == 302


def test_other_services_are_not_affected_by_the_focal_rules(client):
    _, response = client.get("/era5/nukleus/x.tif", follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["location"].startswith("https://s3.invalid.test/bucket-era5/")
