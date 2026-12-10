"""Uploads collected diagnostic packages to a customer-owned Azure blob container.

Every `interval_sec` the batches directory is scanned for sealed packages
(`aod_quick_<anomaly>_<nanoseconds>.tar.zst`). Each one without an `.uploaded`
marker is uploaded with the machine's managed identity to

    <prefix>/v1/<hostname>/<YYYY-MM-DD>/<HHMMSS>Z-<anomaly>-<nanoseconds>.tar.zst

and the marker is written once the upload succeeds. The nanosecond timestamp
keeps names unique. Uploads never overwrite, so a retry after a crash is
harmless: if the blob already exists, an earlier attempt landed before its
marker was written.
"""

import logging
import re
import socket
from datetime import datetime, timezone
from pathlib import Path

from utils.azure_blob import AzureError, BlobExists, ManagedIdentityToken, put_blob

logger = logging.getLogger(__name__)

PACKAGE_GLOB = "aod_*.tar.zst"
UPLOADED_SUFFIX = ".uploaded"
BLOB_LAYOUT_VERSION = "v1"
# Packages from before the anomaly type was added to the name have no anomaly part.
_PACKAGE_NAME = re.compile(r"aod_quick_(?:(?P<anomaly>[a-z]+)_)?(?P<ns>\d+)\.tar\.zst")


def uploaded_marker(package: Path) -> Path:
    """Empty file beside a package, recording that it reached the container."""
    return package.with_name(package.name + UPLOADED_SUFFIX)


def blob_name(prefix: str, host: str, package_name: str) -> str | None:
    """Blob path for a package, or None if the name is not one LogCollector produces."""
    match = _PACKAGE_NAME.fullmatch(package_name)
    if match is None:
        return None
    ns = match["ns"]
    collected = datetime.fromtimestamp(int(ns) // 10**9, tz=timezone.utc)
    return (f"{prefix.strip('/')}/{BLOB_LAYOUT_VERSION}/{host}/{collected:%Y-%m-%d}/"
            f"{collected:%H%M%S}Z-{match['anomaly'] or 'unknown'}-{ns}.tar.zst")


class Uploader:
    """Supervised by Controller, which only starts it when upload is enabled."""

    def __init__(self, controller):
        self.controller = controller
        self.config = controller.config.upload
        self.batches_dir = Path(controller.config.aod_output_dir) / "batches"
        self.host = socket.gethostname()
        self.max_bytes = self.config.max_package_size_mb * 1024 * 1024
        self._token = ManagedIdentityToken(self.config.client_id)
        self._skipped = set()
        self._last_error = None

    def run(self) -> None:
        """Upload pending packages every interval until shutdown."""
        logger.info("Uploading packages to %s/%s", self.config.account_url.rstrip("/"), self.config.container)
        while not self.controller.stop_event.is_set():
            try:
                self.upload_pending()
                if self._last_error is not None:
                    logger.info("Upload recovered")
                    self._last_error = None
            except Exception as e:
                # Log each distinct failure once, so a persistent problem such as
                # a missing role assignment does not flood the journal.
                error = (type(e).__name__, getattr(e, "status", None), getattr(e, "code", None))
                if error != self._last_error:
                    logger.error("Upload failed, retrying every %ss: %s", self.config.interval_sec, e)
                    self._last_error = error
            self.controller.stop_event.wait(self.config.interval_sec)

    def upload_pending(self) -> int:
        """Upload every sealed package that has no marker. Returns how many were sent.

        A problem with one package (too big, unreadable) skips just that package.
        An error from Azure or the network stops the pass, since it affects every
        package alike; the rest wait for the next interval.
        """
        sent = 0
        for package in sorted(self.batches_dir.glob(PACKAGE_GLOB)):
            if self.controller.stop_event.is_set():
                break
            marker = uploaded_marker(package)
            if marker.exists() or package.name in self._skipped:
                continue

            name = blob_name(self.config.prefix, self.host, package.name)
            if name is None:
                self._skip(package, "not a package name AODv2 produces")
                continue
            try:
                if package.stat().st_size > self.max_bytes:
                    self._skip(package, f"larger than max_package_size_mb ({self.config.max_package_size_mb})")
                    continue
            except FileNotFoundError:
                continue  # SpaceWatcher removed it after the scan
            except OSError as e:
                self._skip(package, f"cannot read it: {e}")
                continue

            # Outside the per-package handling below: an identity endpoint
            # failure must stop the pass, not get the package skipped.
            token = self._token.get()
            try:
                put_blob(self.config.account_url, self.config.container, name, package, token)
                sent += 1
                if __debug__:
                    logger.info("Uploaded %s", name)
            except FileNotFoundError:
                continue
            except BlobExists:
                pass
            except AzureError as e:
                if e.status == 401:
                    self._token.invalidate()
                raise
            except OSError as e:
                # put_blob turns network failures into AzureError, so this is
                # the local file failing to open or read.
                self._skip(package, f"cannot read it: {e}")
                continue

            if package.exists():
                marker.touch()
        return sent

    def _skip(self, package: Path, reason: str) -> None:
        """Leave a package on local disk and stop retrying it until the daemon restarts."""
        self._skipped.add(package.name)
        logger.warning("Not uploading %s: %s. It stays on local disk.", package.name, reason)
