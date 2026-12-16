"""Application configuration, read from environment variables (or a local ``.env``).

Naming convention
-----------------

Every setting is named ``SECTION__NAME``: the section groups related settings, the
two underscores separate it from the key (the same nested-key convention that
pydantic-settings and Sanic's own configuration loader use). The sections in use:

===========================  ======================================================
Section                      Owns
===========================  ======================================================
``BASE__``                   Application identity
``SANIC__``                  Server binding (read by Sanic itself)
``LOGGER__``                 Logging
``S3__``                     Storage endpoints and credentials
``AUTH__``                   Basic auth credentials
``RELAY__``                  Relay behaviour (protection rules, size limits)
===========================  ======================================================

Note that ``SANIC__*`` is genuinely Sanic's own namespace: it also configures the
server, which is why ``SANIC__SERVER_HOST`` is *not* prefixed with our own section.

Secrets are only ever read from the environment; see ``.dockerignore``, which keeps
the local ``.env`` out of the image.

Failure policy
--------------

Configuration problems are handled deliberately, and the split is by blast radius:

* A broken/empty ``S3__SERVICES`` raises :class:`ConfigError` at start-up. Without
  storage credentials nothing can be served, so the process must exit loudly rather
  than start and answer every request with a 500.
* A broken ``RELAY__PROTECTED_PREFIXES`` also raises, because falling back to an
  empty rule set would silently expose the paths that were meant to be protected.
* Credentials in ``AUTH__USERS`` while nothing is protected raises: that combination
  is a half-finished migration whose silent outcome would be serving protected data
  to everyone.
* A broken ``AUTH__USERS`` on its own only logs an error. The protected paths then
  have no users and answer 401 (fail closed, see :mod:`auth`), while the public
  datasets keep serving.

Problems found while loading are not logged immediately, because logging is not
configured yet at import time. They are collected in :attr:`Config.messages` and
emitted by the application once logging is up, see :meth:`Config.log_startup_messages`.
"""

import json
import logging
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

# Reads .env into the environment without overriding variables that are already
# set, so the real deployment environment always wins over a stale file.
load_dotenv()

_TEMP_LOGGER = logging.getLogger("config_init")

#: Default ceiling for a single ``size`` byte range on the tar-member endpoints.
DEFAULT_MAX_RANGE_BYTES = 512 * 1024 * 1024  # 512 MiB

#: Required fields of one entry in ``S3__SERVICES``.
REQUIRED_S3_FIELDS = ("host_base", "host_bucket", "access_key", "secret_key")


class ConfigError(RuntimeError):
    """Raised for configuration problems the application cannot run without."""

    pass


def _flag(name: str, default: bool) -> bool:
    """Read a boolean setting; unset or empty means ``default``."""

    raw = os.getenv(name)

    if raw is None or not raw.strip():
        return default

    return raw.strip().lower() in ("1", "true", "yes", "on")


def _integer(name: str, default: int, minimum: int) -> int:
    """Read an integer setting, falling back to ``default`` when unusable.

    A bad value here is recoverable - the setting still has a sane default - so it
    is reported as a warning rather than a fatal error.
    """

    raw = os.getenv(name)

    if raw is None or not raw.strip():
        return default

    try:
        value = int(raw)
    except ValueError:
        _TEMP_LOGGER.warning(
            "%s=%r is not an integer, using the default %s", name, raw, default
        )
        return default

    if value < minimum:
        _TEMP_LOGGER.warning(
            "%s must be at least %s, using the default %s", name, minimum, default
        )
        return default

    return value


def _json_object(name: str) -> dict[str, Any]:
    """Parse an environment variable expected to hold a JSON object.

    Raises :class:`ConfigError` rather than returning ``{}``: for every setting read
    through here, "empty" is a meaningful value that must not be reached by accident.
    """

    raw = os.getenv(name, "{}")

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{name} is not valid JSON: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ConfigError(f"{name} must be a JSON object")

    return parsed


class Config:
    """All runtime settings, loaded once at import time.

    Import the module-level :data:`config` singleton rather than constructing this
    class; tests construct their own instances against a patched environment.
    """

    def __init__(self):
        # Collected first: the loaders below report into it.
        self.messages: list[tuple[int, str]] = []

        # ----------
        # BASE__
        # ----------
        self.APP_NAME = os.getenv("BASE__APP_NAME", "dhr-download-stac-relay")

        # ----------
        # LOGGER__
        # ----------
        self.LOG_LEVEL = _integer("LOGGER__LOG_LEVEL", 20, minimum=0)

        # In containers/k8s stdout is collected and rotated by the platform, so a
        # log file is opt-in. TimedRotatingFileHandler is also unsafe to share
        # between Sanic worker processes.
        self.LOG_TO_FILE = _flag("LOGGER__LOG_TO_FILE", default=False)

        log_dir_raw = os.getenv("LOGGER__LOG_DIRECTORY", "./log")
        if os.path.isabs(log_dir_raw):
            self.LOG_DIR = Path(log_dir_raw)
        else:
            self.LOG_DIR = Path.cwd() / log_dir_raw

        self.LOG_FILE = os.getenv("LOGGER__LOG_FILENAME") or f"{self.APP_NAME}.log"

        # ----------
        # SANIC__
        # ----------
        # Only used by `python main.py`; the production CMD passes --host/--port.
        self.SANIC_HOST = os.getenv("SANIC__SERVER_HOST", "0.0.0.0")
        self.SANIC_PORT = _integer("SANIC__SERVER_PORT", 8080, minimum=1)

        # ----------
        # RELAY__
        # ----------
        self.MAX_RANGE_BYTES = _integer(
            "RELAY__MAX_RANGE_BYTES",
            DEFAULT_MAX_RANGE_BYTES,
            minimum=1,
        )

        self._AUTH_CONFIGS = self._load_auth_configs()
        self._S3_CONFIGS = self._load_s3_services()
        self._PROTECTED_PREFIXES = self._load_protected_prefixes()

        self._check_consistency()

    # ------------------------------------------------------------------
    # Loading
    # ------------------------------------------------------------------

    def _problem(self, level: int, message: str) -> None:
        """Queue a problem to be logged once logging is configured."""

        self.messages.append((level, message))

    def _error(self, message: str) -> None:
        self._problem(logging.ERROR, message)

    def _warn(self, message: str) -> None:
        self._problem(logging.WARNING, message)

    def _load_auth_configs(self) -> dict[str, dict[str, str]]:
        """Load ``AUTH__USERS``: scope name -> {username: password}.

        Scope names are normalised to lower case because route and service lookups
        are case-insensitive. Unlike the storage and protection rules, an
        unparseable value here only produces an error message: the protected paths
        then have no users and answer 401, while public datasets keep serving.
        """

        configs: dict[str, dict[str, str]] = {}

        try:
            parsed = _json_object("AUTH__USERS")
        except ConfigError as exc:
            self._error(f"{exc}; protected paths will answer 401 until this is fixed")
            return configs

        for scope_name, users in parsed.items():
            if not isinstance(users, dict):
                self._error(
                    f"AUTH__USERS['{scope_name}'] must map usernames to "
                    f"passwords; the scope is ignored"
                )
                continue

            clean: dict[str, str] = {}

            for username, password in users.items():
                if not isinstance(username, str) or not isinstance(password, str):
                    self._error(
                        f"AUTH__USERS['{scope_name}'] entry {username!r} is not "
                        f"a username/password string pair; the entry is ignored"
                    )
                    continue

                clean[username] = password

            configs[str(scope_name).lower()] = clean

        if not configs:
            self._warn(
                "no Basic auth credentials configured (AUTH__USERS); "
                "protected paths will answer 401"
            )

        return configs

    def _load_s3_services(self) -> dict[str, dict[str, str]]:
        """Load ``S3__SERVICES``: service name -> endpoint, bucket and credentials.

        A service missing any required field is dropped (requests for it answer 503)
        instead of taking the other services down with it.
        """

        services: dict[str, dict[str, str]] = {}

        for service_name, cfg in _json_object("S3__SERVICES").items():
            key = str(service_name).lower()

            if not isinstance(cfg, dict):
                self._error(
                    f"S3__SERVICES['{key}'] must be an object; the service is ignored"
                )
                continue

            missing = [field for field in REQUIRED_S3_FIELDS if not cfg.get(field)]

            if missing:
                self._error(
                    f"S3__SERVICES['{key}'] is missing fields {missing}; "
                    f"the service is unavailable"
                )
                continue

            services[key] = {field: str(cfg[field]) for field in REQUIRED_S3_FIELDS}

        if not services:
            raise ConfigError(
                "S3__SERVICES did not provide any usable service; refusing to start"
            )

        return services

    def _load_protected_prefixes(self) -> dict[str, list[str]]:
        """Load ``RELAY__PROTECTED_PREFIXES``: service name -> protected key paths.

        Each entry names a path: the path itself and everything below it are
        protected, and nothing else is. See :meth:`auth_scope_for` for the exact
        rule; the point here is that entries are *paths*, not text prefixes, so
        ``nukleus`` does not cover ``nukleus-indices``.

        A bare string is accepted as a one-element list, which is the common case.
        """

        rules: dict[str, list[str]] = {}

        for service_name, prefixes in _json_object("RELAY__PROTECTED_PREFIXES").items():
            key = str(service_name).lower()

            if isinstance(prefixes, str):
                prefixes = [prefixes]

            if not isinstance(prefixes, list):
                raise ConfigError(
                    f"RELAY__PROTECTED_PREFIXES['{key}'] must be a list of "
                    f"protected S3 key paths"
                )

            normalised: list[str] = []

            for prefix in prefixes:
                if not isinstance(prefix, str) or not prefix.strip().strip("/"):
                    raise ConfigError(
                        f"RELAY__PROTECTED_PREFIXES['{key}'] must contain only "
                        f"non-empty S3 key paths"
                    )

                clean = prefix.strip().strip("/")

                # Wildcards are rejected rather than ignored: a rule written as
                # "nukleus/*" would then match nothing, i.e. the protected path
                # would silently become public. Failing loudly is the safe direction.
                if any(char in clean for char in "*?["):
                    raise ConfigError(
                        f"RELAY__PROTECTED_PREFIXES['{key}'] entry {prefix!r} contains "
                        f"a wildcard; globbing is not supported - list each path, "
                        f"which already covers everything below it"
                    )

                if ".." in clean.split("/"):
                    raise ConfigError(
                        f"RELAY__PROTECTED_PREFIXES['{key}'] entry {prefix!r} must not "
                        f"contain '..'"
                    )

                normalised.append(clean)

            rules[key] = normalised

        return rules

    def _check_consistency(self) -> None:
        """Cross-check the loaded sections against each other.

        Each rule here covers the case where individually valid settings combine into
        an unintended outcome - which no single loader can detect.
        """

        if self._AUTH_CONFIGS and not self._PROTECTED_PREFIXES:
            # Half-migrated configuration: credentials exist, so somebody expects
            # paths to be restricted, but nothing is restricted. Starting here would
            # quietly serve protected data to the whole internet.
            raise ConfigError(
                "AUTH__USERS declares credentials but RELAY__PROTECTED_PREFIXES "
                "protects no paths; either list the protected S3 key paths or "
                "remove the unused credentials"
            )

        for service_name, prefixes in self._PROTECTED_PREFIXES.items():
            if not self._AUTH_CONFIGS.get(service_name):
                self._error(
                    f"paths {prefixes} of service '{service_name}' are protected but "
                    f"AUTH__USERS has no users for scope '{service_name}'; "
                    f"they will answer 401"
                )

            # Redundant entries are worth naming: if "nukleus" and "nukleus/indices"
            # are both listed, deleting one later will not change anything, and the
            # operator should know which one carries the rule.
            for entry in prefixes:
                for other in prefixes:
                    if entry != other and entry.startswith(f"{other}/"):
                        self._warn(
                            f"RELAY__PROTECTED_PREFIXES['{service_name}']: '{entry}' is "
                            f"already covered by '{other}'"
                        )

    # ------------------------------------------------------------------
    # Access
    # ------------------------------------------------------------------

    def get_auth_users(self, scope_name: str) -> dict[str, str]:
        """Usernames and passwords for an auth scope; empty when none are configured."""

        return self._AUTH_CONFIGS.get(scope_name.lower(), {})

    def get_s3_config(self, service_name: str) -> dict[str, str] | None:
        """Credentials for one storage service, or None when it is not configured.

        Returns None (not ``{}``) so that callers have to handle the case; the older
        ``if cfg is None`` guard against a ``{}`` return is what turned a mistyped
        service name into a ``KeyError: 'host_base'`` at request time.
        """

        return self._S3_CONFIGS.get(service_name.lower())

    def auth_scope_for(self, service_name: str, key: str) -> str | None:
        """Return the auth scope guarding ``key``, or None when the key is public.

        An entry protects the path it names **and everything below it**, and the
        comparison stops at a path boundary. So with the entry ``nukleus``:

        ==========================  =========
        Key                         Protected
        ==========================  =========
        ``nukleus``                 yes (the path itself)
        ``nukleus/x.tif``           yes
        ``nukleus/a/b/c.tif``       yes
        ``nukleus-indices/x.tif``   **no** - a different path
        ``nukleus_extra/x.tif``     **no**
        ``public/nukleus/x.tif``    no (not anchored at the key root)
        ==========================  =========

        ``nukleus-indices`` therefore needs its own entry. That is deliberate: two
        sibling directories are separate decisions, and one string prefix must not
        quietly cover a directory somebody else named.

        Callers must pass the *resolved* key (see ``file_routes.resolve_key``);
        deciding on a raw URL path is what allowed ``//`` segments to skip
        authorisation before.
        """

        prefixes = self._PROTECTED_PREFIXES.get(service_name.lower())

        if not prefixes:
            return None

        normalised = key.lstrip("/")

        for prefix in prefixes:
            if normalised == prefix or normalised.startswith(f"{prefix}/"):
                return service_name.lower()

        return None

    def summary(self) -> str:
        """One-line description of the effective configuration for the start-up log.

        Deliberately excludes every credential: this string ends up in the log, which
        has a much wider readership than the deployment Secret.
        """

        protected = ", ".join(
            f"{service}: [{', '.join(prefixes)}]"
            for service, prefixes in sorted(self._PROTECTED_PREFIXES.items())
        )

        return (
            f"app={self.APP_NAME} "
            f"s3_services=[{', '.join(sorted(self._S3_CONFIGS))}] "
            f"auth_scopes=[{', '.join(sorted(self._AUTH_CONFIGS))}] "
            f"protected={{{protected}}} "
            f"max_range_bytes={self.MAX_RANGE_BYTES} "
            f"log_level={self.LOG_LEVEL} log_to_file={self.LOG_TO_FILE}"
        )

    def log_startup_messages(self, logger: logging.Logger) -> None:
        """Emit the problems collected during loading, now that logging exists."""

        for level, message in self.messages:
            logger.log(level, message)


# Singleton instance: the whole application shares one loaded configuration.
try:
    config = Config()
except ConfigError as exc:  # pragma: no cover - exercised through Config() in tests
    # The message only, not the traceback: the raise below prints that already, and
    # printing it twice makes the actual mistake harder to find in the output.
    _TEMP_LOGGER.error("Invalid configuration: %s", exc)
    raise
