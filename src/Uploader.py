"""Uploads collected diagnostic packages to a customer-owned Azure blob container.

Every `interval_sec` the batches directory is scanned for sealed packages
(`aod_*.tar.zst`). Each one without an `.uploaded` marker is uploaded to
`<prefix>/<hostname>/<package name>` with the VM's managed identity, and the
marker is written once the upload succeeds.

Package names carry a nanosecond timestamp, so blob names do not collide.
Uploading with overwrite=False makes a retry after a crash harmless: if the
blob already exists, an earlier attempt landed before its marker was written.
"""

import logging
import socket
from pathlib import Path

logger = logging.getLogger(__name__)

PACKAGE_GLOB = "aod_*.tar.zst"
UPLOADED_SUFFIX = ".uploaded"


def uploaded_marker(package: Path) -> Path:
    """Empty file beside a package, recording that it reached the container."""
    return package.with_name(package.name + UPLOADED_SUFFIX)


class Uploader:
    """Supervised by Controller, which only starts it when upload is enabled."""

    def __init__(self, controller):
        self.controller = controller
        self.config = controller.config.upload
        self.batches_dir = Path(controller.config.aod_output_dir) / "batches"
        self.blob_prefix = f"{self.config.prefix.strip('/')}/{socket.gethostname()}"
        self._container = None
        self._last_error = None

    def run(self) -> None:
        """Upload pending packages every interval until shutdown."""
        logger.info("Uploading packages to %s/%s/%s",
                    self.config.account_url.rstrip("/"), self.config.container, self.blob_prefix)
        while not self.controller.stop_event.is_set():
            try:
                self.upload_pending()
                if self._last_error is not None:
                    logger.info("Upload recovered")
                    self._last_error = None
            except Exception as e:
                # Log each distinct failure once, so a persistent problem such as
                # a missing role assignment does not flood the journal.
                error = (type(e).__name__, getattr(e, "error_code", None))
                if error != self._last_error:
                    detail = (str(e).splitlines() or [""])[0]
                    logger.error("Upload failed (%s), retrying every %ss: %s",
                                 error[1] or error[0], self.config.interval_sec, detail)
                    self._last_error = error
            self.controller.stop_event.wait(self.config.interval_sec)

    def upload_pending(self) -> int:
        """Upload every sealed package that has no marker. Returns how many were sent.

        An exception stops the pass: failures here (auth, network, throttling)
        affect every package alike, so the rest wait for the next interval.
        """
        from azure.core.exceptions import ResourceExistsError

        sent = 0
        for package in sorted(self.batches_dir.glob(PACKAGE_GLOB)):
            if self.controller.stop_event.is_set():
                break
            marker = uploaded_marker(package)
            if marker.exists():
                continue

            blob_name = f"{self.blob_prefix}/{package.name}"
            try:
                with open(package, "rb") as data:
                    self._container_client().upload_blob(blob_name, data, overwrite=False)
                sent += 1
                if __debug__:
                    logger.info("Uploaded %s", blob_name)
            except FileNotFoundError:
                continue  # SpaceWatcher removed it after the scan
            except ResourceExistsError:
                pass  # an earlier attempt landed before its marker was written

            if package.exists():
                marker.touch()
        return sent

    def _container_client(self):
        if self._container is None:
            # Imported here so the daemon runs without the SDK when upload is off.
            from azure.identity import ManagedIdentityCredential
            from azure.storage.blob import ContainerClient

            self._container = ContainerClient(
                self.config.account_url,
                self.config.container,
                credential=ManagedIdentityCredential(client_id=self.config.client_id),
            )
        return self._container
