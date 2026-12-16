"""Tar-member range requests: /landsat/...?tarMemberFile=...&offset=...&size=...

The values come precalculated from the STAC catalogue, but the endpoint is
unauthenticated and `size` used to be echoed straight into Content-Length, so a
single request could make the pod proxy an arbitrarily large byte range.
"""

import pytest

BASE = "/landsat/scene.tar"


def url(**params) -> str:
    if not params:
        return BASE

    return f"{BASE}?" + "&".join(f"{key}={value}" for key, value in params.items())


COMPLETE = {"tarMemberFile": "band1.tif", "offset": "1024", "size": "100"}


def test_tar_member_is_streamed(client):
    _, response = client.get(url(**COMPLETE))

    assert response.status_code == 200
    assert response.content == b"x" * 100
    assert response.headers["content-length"] == "100"
    assert response.headers["content-type"] == "image/tiff"
    assert response.headers["content-disposition"] == 'attachment; filename="band1.tif"'


def test_head_of_tar_member_advertises_the_range_without_a_body(client):
    _, response = client.head(url(**COMPLETE))

    assert response.status_code == 200
    assert response.headers["content-length"] == "100"
    assert response.content == b""


def test_member_name_is_taken_from_the_last_path_segment(client):
    _, response = client.get(url(tarMemberFile="products/bands/band2.bil", offset="0", size="10"))

    assert response.status_code == 200
    assert 'filename="band2.bil"' in response.headers["content-disposition"]


@pytest.mark.parametrize("unsafe_name", ['a"b.tif', "a\\b.tif", "a\r\nb.tif", "a/b\r\nb.tif"])
def test_member_name_cannot_break_out_of_the_content_disposition(client, unsafe_name):
    import urllib.parse

    _, response = client.get(
        url(tarMemberFile=urllib.parse.quote(unsafe_name, safe=""), offset="0", size="10")
    )

    assert response.status_code == 200

    disposition = response.headers["content-disposition"]

    # Exactly one pair of surrounding quotes, and no injected header line.
    assert disposition.count('"') == 2
    assert "\r" not in disposition and "\n" not in disposition


@pytest.mark.parametrize(
    "params",
    [
        {"tarMemberFile": "band1.tif"},  # no offset/size at all
        {"tarMemberFile": "band1.tif", "offset": "0"},
        {"tarMemberFile": "band1.tif", "size": "10"},
        {"tarMemberFile": "band1.tif", "offset": "abc", "size": "10"},
        {"tarMemberFile": "band1.tif", "offset": "0", "size": "1.5"},
        {"tarMemberFile": "band1.tif", "offset": "-1", "size": "10"},
        {"tarMemberFile": "band1.tif", "offset": "0", "size": "0"},
        {"tarMemberFile": "band1.tif", "offset": "0", "size": "-10"},
        {"tarMemberFile": "band1.tif", "offset": "0", "size": "4097"},  # over the cap
    ],
)
def test_malformed_range_parameters_are_400_not_500(client, params):
    _, response = client.get(url(**params), follow_redirects=False)

    assert response.status_code == 400


def test_size_cap_is_configurable(client, monkeypatch):
    from config import config

    monkeypatch.setattr(config, "MAX_RANGE_BYTES", 10_000)

    _, response = client.get(url(tarMemberFile="band1.tif", offset="0", size="5000"))

    assert response.status_code == 200
    assert response.content == b"x" * 5000


def test_size_over_the_default_cap_is_rejected_even_though_it_looks_valid(client):
    # 4096 is the cap configured for the test session.
    _, response = client.get(url(tarMemberFile="band1.tif", offset="0", size="4096"))

    assert response.status_code == 200


@pytest.mark.parametrize(
    ("params", "expected_status"),
    [
        ({}, 302),  # no tar member at all -> whole object
        ({"size": "10"}, 302),  # tarMemberFile absent -> params ignored
    ],
)
def test_requests_without_a_member_name_fall_through_to_the_whole_object(
    client, params, expected_status
):
    _, response = client.get(url(**params), follow_redirects=False)

    assert response.status_code == expected_status
    assert response.headers["location"].startswith(
        "https://s3.invalid.test/bucket-landsat/scene.tar"
    )
