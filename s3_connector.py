"""Thin wrapper around one boto3 S3 client, i.e. one bucket in the CESNET S3 service.

Only the read paths are used by the relay:

* :meth:`generate_presigned_url` - what a public ``GET`` answers with, so the bulk
  transfer goes straight between the client and the storage.
* :meth:`head_object` - to answer ``HEAD`` without a redirect.
* :meth:`fetch_range_from_tar` - Landsat members, which need a real byte range.

All three are synchronous and perform blocking I/O, so callers must run them in a
worker thread (``file_routes.run_blocking``), never directly on the event loop.

The remaining methods (upload/download/delete/list) are not used by this service; a
download relay has no business writing to the buckets it serves. They are kept for
use as a library elsewhere, and are marked as such below.
"""

import logging
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.response import StreamingBody

logger = logging.getLogger(__name__)


class S3Connector:
    """Read access to a single bucket.

    Instances are cached per service and per worker process by
    ``file_routes.create_s3_connector``; a boto3 client is safe to share between
    threads but not between processes.
    """

    def __init__(
            self,
            host_base: str,
            access_key: str,
            secret_key: str,
            host_bucket: str,
            logger_: logging.Logger | None = None,
            service_name: str = "s3",
    ):
        # Defaults to this module's logger so log lines are attributed to
        # `s3_connector` like everywhere else; the parameter exists for callers that
        # want to route the output elsewhere.
        self._logger = logger_ or logger
        self._bucket = host_bucket

        # Keep network timeouts bounded when the storage is unavailable: without
        # these, an unreachable endpoint holds a worker thread for the botocore
        # default (60 s) instead of answering 504.
        client_config = Config(
            connect_timeout=5,
            read_timeout=15,
            retries={
                "max_attempts": 2,
                "mode": "standard",
            },
        )

        self._s3_client = boto3.client(
            service_name=service_name,
            endpoint_url=host_base,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            config=client_config,
        )

        # Endpoint and bucket only: credentials must never reach a log line.
        self._logger.debug(
            "S3 client initialized for bucket=%s endpoint=%s",
            host_bucket,
            host_base,
        )

    @property
    def bucket(self) -> str:
        return self._bucket

    @property
    def client(self):
        """The underlying boto3 client, for anything this wrapper does not cover."""

        return self._s3_client

    # ------------------------------------------------------------------
    # Used by the relay
    # ------------------------------------------------------------------

    def fetch_range_from_tar(
            self,
            key: str,
            offset: int,
            size: int,
    ) -> StreamingBody:
        """Return a stream over ``size`` bytes starting at ``offset`` in the object.

        Landsat scenes are published as tar archives; the STAC catalogue stores each
        member's byte range so a single band can be fetched without downloading the
        archive.

        Raises:
            ClientError: including ``InvalidRange`` when the range is past the end of
                the object, which the relay answers as 416.
        """

        byte_range = f"bytes={offset}-{offset + size - 1}"

        response = self._s3_client.get_object(
            Bucket=self._bucket,
            Key=key,
            Range=byte_range,
        )

        if "ContentRange" not in response:
            # The caller advertises exactly `size` bytes. If the storage ignored the
            # Range header we would stream a full object under a wrong
            # Content-Length, so make that visible instead of silently corrupting it.
            self._logger.warning(
                "Storage did not report ContentRange for key=%s range=%s; "
                "the response may not be the requested slice",
                key,
                byte_range,
            )

        return response["Body"]

    def generate_presigned_url(
            self,
            key: str,
            expires_in: int = 3600,
    ) -> str:
        """Return a time-limited URL that downloads ``key`` directly from storage.

        Note:
            The result contains a valid signature, i.e. it *is* a credential for the
            object. Log the key, never this URL.
        """

        return self._s3_client.generate_presigned_url(
            ClientMethod="get_object",
            Params={
                "Bucket": self._bucket,
                "Key": key,
            },
            ExpiresIn=expires_in,
        )

    def head_object(self, key: str) -> dict:
        """Return the object metadata (``ContentLength``, ``ContentType``, ...).

        Raises:
            ClientError: with code ``404``/``NoSuchKey`` when the object does not
                exist, which the relay answers as 404.
        """

        return self._s3_client.head_object(
            Bucket=self._bucket,
            Key=key,
        )

    # ------------------------------------------------------------------
    # Not used by the relay - see the module docstring
    # ------------------------------------------------------------------

    def upload_file(
            self,
            local_file: str | Path,
            bucket_key: str,
    ) -> None:
        """Upload a local file. Not used by the relay."""

        local_file = Path(local_file)

        self._logger.info("Uploading file=%s to key=%s", local_file, bucket_key)

        try:
            self._s3_client.upload_file(
                str(local_file),
                self._bucket,
                bucket_key,
            )

        except ClientError:
            self._logger.exception("Upload failed for key=%s", bucket_key)
            raise

    def download_file(
            self,
            path: str | Path,
            bucket_key: str,
    ) -> None:
        """Download an object to a local file. Not used by the relay."""

        path = Path(path)

        self._logger.info("Downloading key=%s into file=%s", bucket_key, path)

        path.parent.mkdir(parents=True, exist_ok=True)

        try:
            self._s3_client.download_file(
                self._bucket,
                bucket_key,
                str(path),
            )

        except ClientError:
            self._logger.exception("Download failed for key=%s", bucket_key)
            raise

    def delete_key(self, bucket_key: str) -> None:
        """Delete an object. Not used by the relay."""

        try:
            self._s3_client.delete_object(
                Bucket=self._bucket,
                Key=bucket_key,
            )

        except ClientError:
            self._logger.exception("Delete failed for key=%s", bucket_key)
            raise

    def key_exists(
            self,
            bucket_key: str,
            expected_length: int | None = None,
    ) -> bool:
        """Check that an object exists, and optionally has an expected size.

        Not used by the relay; ``head_object`` covers what the relay needs and maps
        the errors to HTTP statuses instead of to a bool.
        """

        try:
            metadata = self._s3_client.head_object(
                Bucket=self._bucket,
                Key=bucket_key,
            )

        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code")

            if error_code in ("404", "NoSuchKey"):
                return False

            raise

        if expected_length is None:
            return True

        actual_length = metadata["ContentLength"]

        if actual_length != expected_length:
            self._logger.warning(
                "Key=%s size mismatch (actual: %s != expected: %s)",
                bucket_key,
                actual_length,
                expected_length,
            )
            return False

        return True

    def list_files(self, prefix: str) -> list[str]:
        """List keys under a prefix. Not used by the relay."""

        try:
            response = self._s3_client.list_objects_v2(
                Bucket=self._bucket,
                Prefix=prefix.rstrip("/") + "/",
            )

        except ClientError:
            self._logger.exception("List failed for prefix=%s", prefix)
            return []

        return [obj["Key"] for obj in response.get("Contents", [])]

    def get_file_object(self, key: str):
        """Return the raw ``get_object`` response. Not used by the relay."""

        return self._s3_client.get_object(
            Bucket=self._bucket,
            Key=key,
        )
