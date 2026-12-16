"""HTTP Basic authentication for protected storage key prefixes.

Authorisation is not applied per route: :func:`authenticate` is called by the single
request handler in :mod:`file_routes`, right before the S3 key is resolved for real.
That way no route-matching quirk (extra slashes, ordering, a route added in the
future) can put public handling in front of a protected key.

The credential source is ``AUTH__USERS`` - a map of scope name to username/password,
see ``config.py``. The scope name is the storage service name.
"""

import base64
import binascii
import logging
import secrets

from sanic.request import Request
from sanic.response import HTTPResponse, text

from config import config

logger = logging.getLogger(__name__)


def _unauthorized(scope_name: str) -> HTTPResponse:
    """401 plus the header that makes browsers and curl prompt for credentials."""

    return text(
        "Unauthorized",
        status=401,
        headers={"WWW-Authenticate": f'Basic realm="{scope_name}"'},
    )


def authenticate(request: Request, scope_name: str) -> HTTPResponse | None:
    """Return None when the request may proceed, otherwise the response to return.

    Fails closed: a scope without configured users denies everything rather than
    accidentally opening the paths it was supposed to guard. Every rejection is
    logged with its reason, because "the partner says it does not work" is otherwise
    impossible to distinguish from a wrong password, an unknown user or a scope that
    was never configured.

    Note:
        Passwords are compared with :func:`secrets.compare_digest`. A plain ``==``
        returns as soon as a character differs, which leaks the length of the correct
        prefix to an attacker able to time many attempts.
    """

    users = config.get_auth_users(scope_name)

    if not users:
        logger.error(
            "Auth scope '%s' has no configured users; denying access",
            scope_name,
        )
        return _unauthorized(scope_name)

    auth_header = request.headers.get("Authorization")

    if not auth_header or not auth_header.startswith("Basic "):
        logger.warning("No Basic credentials offered for scope '%s'", scope_name)
        return _unauthorized(scope_name)

    try:
        decoded = base64.b64decode(auth_header[6:], validate=True).decode("utf-8")
        username, password = decoded.split(":", 1)

    except (binascii.Error, UnicodeDecodeError, ValueError):
        logger.warning("Malformed Authorization header for scope '%s'", scope_name)
        return _unauthorized(scope_name)

    # Lookup by username, then a constant-time comparison against that user's
    # password: unknown users are not compared at all, which is fine because the
    # response and its timing are identical either way.
    expected = users.get(username)

    if expected is None or not secrets.compare_digest(expected, password):
        logger.warning(
            "Invalid credentials for scope '%s' from user %r",
            scope_name,
            username,
        )
        return _unauthorized(scope_name)

    request.ctx.user = username
    logger.debug("Authenticated user %r for scope '%s'", username, scope_name)

    return None
