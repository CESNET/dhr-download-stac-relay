"""Relay endpoints: turn a public asset URL into access to the CESNET S3 storage.

Two behaviours are deliberately centralised here:

* **Authorisation** is decided from the resolved S3 key (``config.auth_scope_for``),
  not from which route matched. Deciding on the route proved unsafe: before this
  change ``GET /focal//nukleus/x.tif`` matched the public ``/focal/<path>`` route,
  Sanic collapsed the empty segment, and the relay handed out a presigned URL for
  the protected ``nukleus/x.tif`` object.
* **Error mapping**: an upstream/storage problem must not surface as a bare 500, and
  a missing object is a 404, not a crash. See :func:`_s3_failure`.

Request ids are not included in the messages below - ``logging_config`` puts the
current one on every line.
"""

import asyncio
import logging
import mimetypes
import posixpath
import re
from functools import cache

from botocore.exceptions import BotoCoreError, ClientError
from sanic import Blueprint
from sanic.request import Request
from sanic.response import HTTPResponse, ResponseStream, redirect, text

from auth import authenticate
from config import config
from s3_connector import S3Connector

logger = logging.getLogger(__name__)

bp = Blueprint("file_routes", url_prefix="")

#: Bytes read per blocking call. The S3 body is read in a worker thread, so small
#: chunks turn a 1 GiB download into tens of thousands of event-loop hand-offs.
STREAM_CHUNK_SIZE = 262_144

#: Characters that must never reach a Content-Disposition quoted-string.
_FILENAME_UNSAFE = re.compile(r'[\\/\r\n"]+')

#: S3 error codes meaning "this object does not exist".
NOT_FOUND_CODES = ("404", "NoSuchKey", "NoSuchVersion")


async def run_blocking(func, *args, **kwargs):
    """Run synchronous I/O outside the Sanic event loop."""

    return await asyncio.to_thread(func, *args, **kwargs)


@cache
def create_s3_connector(service_name: str) -> S3Connector:
    """Reuse an S3 client for each service within a worker process.

    boto3 clients support concurrent use across threads. Do not share clients across
    processes, which is why the cache is per worker rather than shared.

    Raises:
        LookupError: the service has no usable configuration. Answered as 503.
    """

    cfg = config.get_s3_config(service_name)

    if not cfg:
        raise LookupError(f"S3 configuration not found for service '{service_name}'")

    return S3Connector(
        host_base=cfg["host_base"],
        access_key=cfg["access_key"],
        secret_key=cfg["secret_key"],
        host_bucket=cfg["host_bucket"],
    )


def resolve_key(path: str) -> str | None:
    """Normalise a URL path into an S3 key, or None when it escapes the bucket.

    ``posixpath.normpath`` resolves ``.`` and ``..`` segments, which is what a client
    means by them, instead of rejecting every key that merely contains two dots -
    ``a..b.nc`` is a legal file name that the previous ``".." in path`` check refused.
    """

    if not path:
        return None

    key = posixpath.normpath(path).lstrip("/")

    if not key or key in (".", "..") or key.startswith("../"):
        return None

    return key


def _content_disposition(filename: str) -> str:
    """Build a ``Content-Disposition`` header that cannot be broken out of.

    The member name comes from an unauthenticated query parameter; a name containing
    a quote used to close the quoted string and append arbitrary text to the header.
    """

    safe = _FILENAME_UNSAFE.sub("_", filename).strip() or "download"

    return f'attachment; filename="{safe}"'


def _s3_failure(exc: ClientError) -> tuple[int, str]:
    """Map an S3 ``ClientError`` onto an HTTP status.

    Anything other than a missing object is a problem with our own storage access,
    so it is reported as a bad gateway rather than blamed on the client.
    """

    code = str(exc.response.get("Error", {}).get("Code", ""))

    if code in NOT_FOUND_CODES:
        return 404, "Not Found"

    if code == "InvalidRange":
        return 416, "Requested range is not satisfiable"

    return 502, "Upstream storage error"


async def serve_tar_member(
    request: Request,
    s3_connector: S3Connector,
    key: str,
) -> HTTPResponse | ResponseStream | None:
    """Serve one member of a tar archive by byte range, or None if not requested.

    ``tarMemberFile``, ``offset`` and ``size`` are precalculated and published in the
    STAC catalogue. The values are only forwarded to S3, but they still have to be
    validated: the endpoint is unauthenticated and ``size`` was previously used
    verbatim as the advertised ``Content-Length``, so a single request could ask the
    pod to proxy an arbitrarily large range.

    Returning None means "not a tar member request"; the caller serves the whole
    object instead. That keeps requests without ``tarMemberFile`` behaving exactly as
    they always have, which matters because the catalogue links both forms.
    """

    member = request.args.get("tarMemberFile")

    if member is None:
        return None

    offset_raw = request.args.get("offset")
    size_raw = request.args.get("size")

    if offset_raw is None or size_raw is None:
        return text("tarMemberFile requires both 'offset' and 'size'", status=400)

    try:
        offset = int(offset_raw)
        size = int(size_raw)

    except ValueError:
        return text("'offset' and 'size' must be integers", status=400)

    if offset < 0 or size < 1:
        return text("'offset' must be >= 0 and 'size' must be > 0", status=400)

    if size > config.MAX_RANGE_BYTES:
        return text(f"'size' must not exceed {config.MAX_RANGE_BYTES} bytes", status=400)

    # The last segment is the name the client should save; a path in the parameter is
    # informational only and must not become part of the response header.
    filename = posixpath.basename(member) or "download"
    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"

    headers = {
        "Content-Type": content_type,
        "Content-Disposition": _content_disposition(filename),
        "Content-Length": str(size),
        "Accept-Ranges": "bytes",
    }

    if request.method == "HEAD":
        # Advertise the member without paying for the range fetch.
        return HTTPResponse(status=200, headers=headers)

    logger.info(
        "Streaming tar member key=%s member=%s offset=%s size=%s",
        key,
        filename,
        offset,
        size,
    )

    # fetch_range_from_tar is synchronous, so run it in a worker thread.
    s3_stream = await run_blocking(s3_connector.fetch_range_from_tar, key, offset, size)

    async def streaming_function(response):
        try:
            while True:
                # StreamingBody.read() performs blocking I/O.
                chunk = await run_blocking(s3_stream.read, STREAM_CHUNK_SIZE)

                if not chunk:
                    break

                await response.write(chunk)

        except Exception:
            # The 200 was already sent, so the client sees a truncated body: this is
            # the only record that the truncation happened and why.
            logger.exception(
                "Aborted tar member stream key=%s member=%s",
                key,
                filename,
            )
            raise

        finally:
            # Closing the stream may also perform blocking cleanup.
            await run_blocking(s3_stream.close)

    return ResponseStream(streaming_function, headers=headers)


async def relay_request(request: Request, path: str, service_name: str) -> HTTPResponse:
    """Handle one asset request for one storage service.

    Order matters and is the security-relevant part of the application:

    1. resolve the URL path into a storage key, rejecting anything that escapes the
       bucket root;
    2. ask the *key* whether it is protected, and authenticate if so;
    3. only then talk to storage.

    Raises nothing: every failure is mapped to an HTTP status here, because an
    exception escaping into the global handler means a 500 with no explanation for
    either the operator or the client.
    """

    key = resolve_key(path)

    if key is None:
        return text("Invalid path", status=400)

    scope_name = config.auth_scope_for(service_name, key)

    if scope_name is not None:
        # authenticate() logs the reason (no users, malformed header, bad password);
        # logging the denial again here would report one event as two warnings.
        denied = authenticate(request, scope_name)

        if denied is not None:
            return denied

    try:
        s3_connector = create_s3_connector(service_name)

        if service_name == "landsat":
            response = await serve_tar_member(request, s3_connector, key)

            if response is not None:
                return response

        if request.method == "HEAD":
            # S3 metadata lookup must not block the event loop.
            metadata = await run_blocking(s3_connector.head_object, key)

            return HTTPResponse(
                status=200,
                headers={
                    "Content-Length": str(metadata["ContentLength"]),
                    "Content-Type": metadata.get(
                        "ContentType",
                        "application/octet-stream",
                    ),
                },
            )

        # Generating a presigned URL does not require contacting S3. The URL embeds a
        # valid signature, so it is treated as a secret and never logged: only the
        # key is recorded.
        presigned_url = s3_connector.generate_presigned_url(key)

        logger.info("Redirecting to storage key=%s", key)

        return redirect(presigned_url)

    except LookupError:
        logger.error("No usable S3 configuration for service '%s'", service_name)
        return text("Service unavailable", status=503)

    except ClientError as exc:
        status, message = _s3_failure(exc)

        # Asking for a missing object is ordinary client behaviour (and what path
        # scanners do), so it must not crowd the error log out.
        log = logger.info if status == 404 else logger.error
        log("Storage refused key=%s: %s", key, exc)

        return text(message, status=status)

    except BotoCoreError as exc:
        # Timeouts and connection failures: storage is not answering.
        logger.error("Storage unreachable for key=%s: %s", key, exc)
        return text("Upstream storage timeout", status=504)

    except Exception:
        logger.exception("Error processing request key=%s", key)
        return text("Internal Server Error", status=500)


# ---------------------------------------------------------------------
# ROUTES
# ---------------------------------------------------------------------
#
# Every dataset has exactly one public route, and the route only says which storage
# service to use. Access to parts of a bucket is restricted by
# RELAY__PROTECTED_PREFIXES (see .env_example), never by adding a route: route-based
# protection is what allowed the "//" bypass described in the module docstring.
#
# GET  -> 302 to a presigned URL, the client downloads from storage directly.
# HEAD -> answered locally from object metadata, no redirect for the client to follow.


@bp.route("/era5/<path:path>", methods=["GET", "HEAD"])
async def era5_handler(request, path):
    """Public ERA5 reanalysis data."""

    return await relay_request(request, path, "era5")


@bp.route("/e-obs/<path:path>", methods=["GET", "HEAD"])
async def eobs_handler(request, path):
    """Public E-OBS observational gridded dataset."""

    return await relay_request(request, path, "eobs")


@bp.route("/landsat/<path:path>", methods=["GET", "HEAD"])
async def landsat_handler(request, path):
    """Public Landsat scenes; also serves single tar members by byte range."""

    return await relay_request(request, path, "landsat")


@bp.route("/focal/<path:path>", methods=["GET", "HEAD"])
async def focal_handler(request, path):
    """Focal data: mostly public, with prefixes restricted by configuration."""

    return await relay_request(request, path, "focal")
