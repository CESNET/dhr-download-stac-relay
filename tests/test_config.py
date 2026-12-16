"""Configuration loading and key resolution (no HTTP involved)."""

import json
import logging

import pytest

from config import Config, ConfigError
from file_routes import create_s3_connector, resolve_key

COMPLETE_S3 = json.dumps(
    {
        "era5": {
            "host_base": "https://s3.invalid.test",
            "host_bucket": "bucket-era5",
            "access_key": "ak",
            "secret_key": "sk",
        }
    }
)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("foo/bar.nc", "foo/bar.nc"),
        ("/foo/bar.nc", "foo/bar.nc"),
        ("foo//bar.nc", "foo/bar.nc"),
        ("a/../b.nc", "b.nc"),
        ("./a.nc", "a.nc"),
        ("a..b.nc", "a..b.nc"),  # two dots inside a name are legal
        ("a/./b.nc", "a/b.nc"),
        ("../etc/passwd", None),
        ("a/../../etc/passwd", None),
        ("..", None),
        (".", None),
        ("", None),
    ],
)
def test_resolve_key(path, expected):
    assert resolve_key(path) == expected


def test_unknown_service_is_reported_clearly():
    # Used to be `KeyError: 'host_base'` because get_s3_config() returns {} and the
    # guard checked for None.
    with pytest.raises(LookupError, match="configuration not found"):
        create_s3_connector("service-that-does-not-exist")


def test_scope_names_are_matched_case_insensitively(monkeypatch):
    monkeypatch.setenv("AUTH__USERS", json.dumps({"Focal": {"u": "p"}}))
    monkeypatch.setenv("S3__SERVICES", COMPLETE_S3)
    monkeypatch.setenv("RELAY__PROTECTED_PREFIXES", json.dumps({"focal": ["nukleus"]}))

    cfg = Config()

    assert cfg.get_auth_users("focal") == {"u": "p"}
    assert cfg.get_auth_users("FOCAL") == {"u": "p"}


def test_incomplete_s3_service_is_dropped_with_an_error(monkeypatch):
    services = json.loads(COMPLETE_S3)
    services["broken"] = {"host_base": "https://x"}
    monkeypatch.setenv("S3__SERVICES", json.dumps(services))

    cfg = Config()

    assert cfg.get_s3_config("broken") is None
    assert cfg.get_s3_config("era5") is not None
    assert any(
        level == logging.ERROR and "broken" in message
        for level, message in cfg.messages
    )


def test_no_usable_s3_service_refuses_to_start(monkeypatch):
    monkeypatch.setenv("S3__SERVICES", "{}")

    with pytest.raises(ConfigError, match="refusing to start"):
        Config()


def test_unparseable_s3_services_refuses_to_start(monkeypatch):
    monkeypatch.setenv("S3__SERVICES", "{not json")

    with pytest.raises(ConfigError, match="S3__SERVICES"):
        Config()


def test_unparseable_protected_paths_refuse_to_start(monkeypatch):
    # Falling back to "no protected paths" would silently expose exactly the data
    # that the rule set was meant to guard.
    monkeypatch.setenv("S3__SERVICES", COMPLETE_S3)
    monkeypatch.setenv("RELAY__PROTECTED_PREFIXES", "{not json")

    with pytest.raises(ConfigError, match="RELAY__PROTECTED_PREFIXES"):
        Config()


def test_non_string_protected_path_refuses_to_start(monkeypatch):
    monkeypatch.setenv("S3__SERVICES", COMPLETE_S3)
    monkeypatch.setenv("RELAY__PROTECTED_PREFIXES", json.dumps({"focal": [42]}))

    with pytest.raises(ConfigError, match="non-empty"):
        Config()


def test_broken_auth_config_fails_closed_but_still_starts(monkeypatch):
    # A typo in the credentials must not take the public datasets offline; the
    # protected paths simply answer 401 (see auth.authenticate).
    monkeypatch.setenv("S3__SERVICES", COMPLETE_S3)
    monkeypatch.setenv("AUTH__USERS", "{not json")

    cfg = Config()

    assert cfg.get_auth_users("focal") == {}
    assert any(level == logging.ERROR for level, _ in cfg.messages)


def test_protected_path_without_users_is_reported(monkeypatch):
    monkeypatch.setenv("S3__SERVICES", COMPLETE_S3)
    monkeypatch.setenv("AUTH__USERS", "{}")
    monkeypatch.setenv("RELAY__PROTECTED_PREFIXES", json.dumps({"era5": ["secret"]}))

    cfg = Config()

    assert any(
        level == logging.ERROR and "era5" in message for level, message in cfg.messages
    )


def test_credentials_without_protected_paths_refuse_to_start(monkeypatch):
    # Half-migrated configuration: the credentials say something is restricted, the
    # rule set says nothing is. Starting anyway would serve protected data publicly.
    monkeypatch.setenv("S3__SERVICES", COMPLETE_S3)
    monkeypatch.setenv("AUTH__USERS", json.dumps({"focal": {"u": "p"}}))
    monkeypatch.setenv("RELAY__PROTECTED_PREFIXES", "{}")

    with pytest.raises(ConfigError, match="protects no paths"):
        Config()


def test_a_fully_public_deployment_still_starts(monkeypatch):
    monkeypatch.setenv("S3__SERVICES", COMPLETE_S3)
    monkeypatch.setenv("AUTH__USERS", "{}")
    monkeypatch.setenv("RELAY__PROTECTED_PREFIXES", "{}")

    assert Config().get_s3_config("era5") is not None


@pytest.mark.parametrize(
    ("service", "key", "expected"),
    [
        # The entry protects the path it names and everything below it.
        ("focal", "nukleus", "focal"),  # the path itself
        ("focal", "nukleus/x.tif", "focal"),
        ("focal", "nukleus/a/b/c.tif", "focal"),  # any depth
        ("focal", "up-wf3-test/nukleus_monthly/x.tif", "focal"),
        ("focal", "/nukleus/x.tif", "focal"),  # leading slash normalised
        # Sibling paths are separate decisions - this is the whole point of matching
        # on a directory boundary rather than with str.startswith().
        ("focal", "nukleus-indices/x.tif", None),
        ("focal", "nukleus-extra/x.tif", None),
        ("focal", "nukleus_extra/x.tif", None),
        ("focal", "nukleusx", None),
        # Not anchored at the key root, so not the protected path.
        ("focal", "public/nukleus/x.tif", None),
        ("focal", "up-wf3-test/other/x.tif", None),
        ("focal", "public/x.tif", None),
        ("era5", "nukleus/x.tif", None),  # no rules declared for era5
    ],
)
def test_auth_scope_for(service, key, expected, monkeypatch):
    monkeypatch.setenv("S3__SERVICES", COMPLETE_S3)
    monkeypatch.setenv("AUTH__USERS", json.dumps({"focal": {"u": "p"}}))
    monkeypatch.setenv(
        "RELAY__PROTECTED_PREFIXES",
        json.dumps({"focal": ["nukleus", "up-wf3-test/nukleus_monthly"]}),
    )

    cfg = Config()

    assert cfg.auth_scope_for(service, key) == expected


def test_a_sibling_path_is_only_protected_when_listed(monkeypatch):
    # Regression for the original rule set, which used str.startswith() and so made
    # the "nukleus" rule cover "nukleus-indices/..." as well. Listing the sibling
    # explicitly is what makes it protected.
    monkeypatch.setenv("S3__SERVICES", COMPLETE_S3)
    monkeypatch.setenv("AUTH__USERS", json.dumps({"focal": {"u": "p"}}))
    monkeypatch.setenv(
        "RELAY__PROTECTED_PREFIXES",
        json.dumps({"focal": ["nukleus", "up-wf3-test/nukleus_monthly"]}),
    )

    without = Config()

    monkeypatch.setenv(
        "RELAY__PROTECTED_PREFIXES",
        json.dumps({"focal": ["nukleus", "nukleus-indices"]}),
    )

    with_sibling = Config()

    key = "nukleus-indices/x.tif"

    assert without.auth_scope_for("focal", key) is None
    assert with_sibling.auth_scope_for("focal", key) == "focal"


@pytest.mark.parametrize(
    "entry",
    ["nukleus/*", "nukleus?", "nukleus-[abc]", "NUKLEUS/*"],
)
def test_a_wildcard_rule_refuses_to_start(entry, monkeypatch):
    # A glob would match nothing, i.e. the protected path would silently become
    # public. Rejecting it is the only safe direction.
    monkeypatch.setenv("S3__SERVICES", COMPLETE_S3)
    monkeypatch.setenv("AUTH__USERS", json.dumps({"focal": {"u": "p"}}))
    monkeypatch.setenv("RELAY__PROTECTED_PREFIXES", json.dumps({"focal": [entry]}))

    with pytest.raises(ConfigError, match="wildcard"):
        Config()


def test_a_rule_covered_by_another_is_reported(monkeypatch):
    # Not an error, but the operator should know which entry carries the rule before
    # deleting one and changing nothing.
    monkeypatch.setenv("S3__SERVICES", COMPLETE_S3)
    monkeypatch.setenv("AUTH__USERS", json.dumps({"focal": {"u": "p"}}))
    monkeypatch.setenv(
        "RELAY__PROTECTED_PREFIXES",
        json.dumps({"focal": ["nukleus", "nukleus/indices"]}),
    )

    cfg = Config()

    assert any(
        level == logging.WARNING and "already covered" in message
        for level, message in cfg.messages
    )


def test_range_size_cap_has_a_default(monkeypatch):
    from config import DEFAULT_MAX_RANGE_BYTES

    monkeypatch.setenv("S3__SERVICES", COMPLETE_S3)
    monkeypatch.delenv("RELAY__MAX_RANGE_BYTES", raising=False)

    assert Config().MAX_RANGE_BYTES == DEFAULT_MAX_RANGE_BYTES


def test_invalid_integer_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv("S3__SERVICES", COMPLETE_S3)
    monkeypatch.setenv("RELAY__MAX_RANGE_BYTES", "not-a-number")

    cfg = Config()

    assert cfg.MAX_RANGE_BYTES == 512 * 1024 * 1024
