"""Upload a file to Azure Blob Storage with a managed identity, over plain HTTPS.

Standard library only, so the daemon ships as a DEB/RPM without the Azure SDK.
Two requests do all the work: a token from the machine's managed identity
endpoint, and one Put Blob per package.
"""

import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import formatdate

STORAGE_RESOURCE = "https://storage.azure.com/"
STORAGE_API_VERSION = "2023-11-03"
IMDS_TOKEN_URL = "http://169.254.169.254/metadata/identity/oauth2/token"
ARC_KEY_DIR = "/var/opt/azcmagent/tokens"
TOKEN_TIMEOUT_SEC = 10
UPLOAD_TIMEOUT_SEC = 60
REFRESH_MARGIN_SEC = 300

# The identity endpoint is local to the machine; an HTTP proxy cannot reach it.
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class AzureError(Exception):
    """A request to Azure failed. `status` is None when no response was received."""

    def __init__(self, message, status=None, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


class BlobExists(AzureError):
    """The blob already exists, so an earlier attempt succeeded."""


class ManagedIdentityToken:
    """Storage access token for this machine's managed identity, cached until near expiry.

    Azure VMs get it from IMDS. Azure Arc machines are detected the same way
    the Azure SDK does it, by the IDENTITY_ENDPOINT and IMDS_ENDPOINT variables.
    """

    def __init__(self, client_id=None):
        self.client_id = client_id
        self._token = None
        self._expires_at = 0.0

    def get(self) -> str:
        if self._token is None or time.time() >= self._expires_at - REFRESH_MARGIN_SEC:
            data = self._request()
            self._token = data["access_token"]
            expires_on = data.get("expires_on")
            self._expires_at = float(expires_on) if expires_on else time.time() + float(data.get("expires_in", 0))
        return self._token

    def invalidate(self) -> None:
        self._token = None

    def _request(self) -> dict:
        arc_endpoint = os.environ.get("IDENTITY_ENDPOINT")
        if arc_endpoint and os.environ.get("IMDS_ENDPOINT"):
            return self._request_arc(arc_endpoint)

        params = {"api-version": "2018-02-01", "resource": STORAGE_RESOURCE}
        if self.client_id:
            params["client_id"] = self.client_id
        url = f"{IMDS_TOKEN_URL}?{urllib.parse.urlencode(params)}"
        return _token_response(*_send(_get(url), TOKEN_TIMEOUT_SEC, _NO_PROXY), "managed identity endpoint")

    def _request_arc(self, endpoint: str) -> dict:
        params = {"api-version": "2020-06-01", "resource": STORAGE_RESOURCE}
        if self.client_id:
            params["client_id"] = self.client_id
        url = f"{endpoint}?{urllib.parse.urlencode(params)}"

        # Arc answers 401 naming a key file only root can read; sending its
        # contents back proves the caller is privileged on this machine.
        status, headers, body = _send(_get(url), TOKEN_TIMEOUT_SEC, _NO_PROXY)
        if status == 401:
            key = _read_arc_key(headers.get("WWW-Authenticate", ""))
            status, headers, body = _send(_get(url, f"Basic {key}"), TOKEN_TIMEOUT_SEC, _NO_PROXY)
        data = _token_response(status, headers, body, "Azure Arc identity endpoint")

        if self.client_id and str(data.get("client_id", "")).lower() != self.client_id.lower():
            raise AzureError("Azure Arc returned a token for a different identity; "
                             "this agent does not support the configured client_id")
        return data


def put_blob(account_url: str, container: str, blob_name: str, path, token: str) -> None:
    """Upload a file as a block blob in one request. Raises BlobExists if it is already there."""
    url = f"{account_url.rstrip('/')}/{container}/{urllib.parse.quote(blob_name)}"
    size = os.path.getsize(path)
    headers = {
        "Authorization": f"Bearer {token}",
        "x-ms-version": STORAGE_API_VERSION,
        "x-ms-date": formatdate(usegmt=True),
        "x-ms-blob-type": "BlockBlob",
        "Content-Type": "application/zstd",
        "Content-Length": str(size),
        # Fail with 409 rather than overwrite, which makes a retry after a crash safe.
        "If-None-Match": "*",
    }
    with open(path, "rb") as data:
        request = urllib.request.Request(url, data=data, headers=headers, method="PUT")
        status, response_headers, body = _send(request, UPLOAD_TIMEOUT_SEC)

    if status == 201:
        return
    code = response_headers.get("x-ms-error-code")
    if status == 409 and code == "BlobAlreadyExists":
        raise BlobExists(f"{blob_name} already exists", status, code)
    raise AzureError(f"upload returned HTTP {status} {code or ''}".rstrip(), status, code)


def _get(url: str, authorization: str | None = None) -> urllib.request.Request:
    headers = {"Metadata": "true"}
    if authorization:
        headers["Authorization"] = authorization
    return urllib.request.Request(url, headers=headers)


def _send(request, timeout, opener=None):
    """Return (status, headers, body). HTTP errors are returned, connection failures raised."""
    try:
        try:
            response = (opener or urllib.request.build_opener()).open(request, timeout=timeout)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.headers, e.read()
        with response:
            return response.status, response.headers, response.read()
    except (OSError, http.client.HTTPException) as e:  # URLError, timeouts, resets, truncated replies
        reason = getattr(e, "reason", None) or e
        raise AzureError(f"cannot reach {urllib.parse.urlsplit(request.full_url).netloc}: {reason}") from e


def _token_response(status, headers, body, source: str) -> dict:
    if status != 200:
        try:
            detail = json.loads(body).get("error_description") or body.decode()
        except (ValueError, AttributeError, UnicodeDecodeError):
            detail = repr(body[:200])
        raise AzureError(f"{source} returned HTTP {status}: {str(detail).strip()[:200]}", status)
    return json.loads(body)


def _read_arc_key(challenge: str) -> str:
    """Read the key file named by Arc's 'Basic realm=<path>' challenge, after checking the path."""
    path = challenge.partition("=")[2].strip()
    if (os.path.dirname(path) != ARC_KEY_DIR or not path.endswith(".key")
            or not os.path.isfile(path) or os.path.getsize(path) > 4096):
        raise AzureError(f"unexpected key file in Azure Arc challenge: {challenge!r}")
    with open(path, encoding="utf-8") as key_file:
        return key_file.read().strip()
