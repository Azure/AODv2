"""Keeps the AODv2 diagnostics container under its size budget.

Azure Blob has no container size limit, and lifecycle rules can only delete by
age, so this runs on a timer. It measures what the packages (`*.tar.zst`) use,
counting old versions because they are billed too. Once that passes the
high-water mark, it deletes the oldest packages, with all their versions, until
usage is under the low-water mark.

Packages younger than `min_age_hours` are never deleted, so the evidence of an
ongoing incident is kept even if that leaves the container over budget. Each
run writes its result to `sweeper-status.json` in the container.

A container can hold millions of packages, so the listing is streamed: the
first pass keeps only the bytes uploaded per minute, which is enough to work
out how far back to delete, and a second pass deletes.
"""

import json
import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

PACKAGE_SUFFIX = ".tar.zst"
STATUS_BLOB = "sweeper-status.json"


@dataclass
class Package:
    name: str
    created: datetime
    size: int = 0  # all versions together
    version_ids: list = field(default_factory=list)
    has_current: bool = False


def iter_packages(container):
    """Yield each package with its versions combined.

    The listing is in name order with a blob's versions together, so only one
    package is held at a time.
    """
    package = None
    for blob in container.list_blobs(include=["versions"]):
        if not blob.name.endswith(PACKAGE_SUFFIX):
            continue
        if package is None or blob.name != package.name:
            if package is not None:
                yield package
            package = Package(blob.name, blob.creation_time)
        package.created = min(package.created, blob.creation_time)
        package.size += blob.size or 0
        if blob.version_id:
            package.version_ids.append(blob.version_id)
        # Without versioning there is no version ID and every blob is current.
        if blob.is_current_version or not blob.version_id:
            package.has_current = True
    if package is not None:
        yield package


def _minute(when: datetime) -> int:
    return int(when.timestamp()) // 60


def plan_deletion(bytes_per_minute: Counter, used, target, protect_before: datetime):
    """How far back to delete.

    Returns (delete_before_minute, partial_minute): every package from a minute
    before the first is deleted, and packages in the partial minute oldest first
    until usage reaches the target. Either may be None.
    """
    remaining = used
    delete_before = None
    for minute in sorted(bytes_per_minute):
        if remaining <= target:
            break
        minute_end = datetime.fromtimestamp((minute + 1) * 60, tz=timezone.utc)
        if minute_end <= protect_before and remaining - bytes_per_minute[minute] > target:
            remaining -= bytes_per_minute[minute]
            delete_before = minute + 1
            continue
        # Only part of this minute is needed, or part of it is protected.
        return delete_before, minute
    return delete_before, None


def delete_package(container, package: Package) -> None:
    """Delete a package and every version of it.

    With versioning on, deleting the blob only turns the current version into a
    previous one, which is still stored and billed, so each version is deleted too.
    """
    deletions = ([None] if package.has_current else []) + package.version_ids
    for version_id in deletions:
        try:
            container.delete_blob(package.name, version_id=version_id)
        except Exception as e:
            if getattr(e, "status_code", None) != 404:
                raise
            # Already gone, e.g. removed by the lifecycle rule.


def sweep(container, quota_bytes, high_water=0.9, low_water=0.7, min_age_hours=24, now=None) -> dict:
    now = now or datetime.now(timezone.utc)
    status = {"swept_at": now.isoformat(), "quota_bytes": quota_bytes, "min_age_hours": min_age_hours}
    try:
        status.update(_sweep(container, quota_bytes, high_water, low_water, min_age_hours, now))
    except Exception as e:
        # Without this the status would silently keep the last good run's numbers.
        status["error"] = f"{type(e).__name__}: {e}"[:500]
        _write_status(container, status)
        raise
    _write_status(container, status)
    return status


def _sweep(container, quota_bytes, high_water, low_water, min_age_hours, now) -> dict:
    used = count = 0
    bytes_per_minute = Counter()
    for package in iter_packages(container):
        used += package.size
        count += 1
        bytes_per_minute[_minute(package.created)] += package.size

    deleted = freed = 0
    if used > quota_bytes * high_water:
        target = quota_bytes * low_water
        protect_before = now - timedelta(hours=min_age_hours)
        delete_before, partial_minute = plan_deletion(bytes_per_minute, used, target, protect_before)

        partial = []
        for package in iter_packages(container):
            minute = _minute(package.created)
            if delete_before is not None and minute < delete_before:
                if _delete(container, package):
                    deleted += 1
                    freed += package.size
            elif minute == partial_minute and package.created <= protect_before:
                partial.append(package)
        for package in sorted(partial, key=lambda p: p.created):
            if used - freed <= target:
                break
            if _delete(container, package):
                deleted += 1
                freed += package.size

    remaining = used - freed
    result = {
        "used_bytes": used,
        "remaining_bytes": remaining,
        "packages": count,
        "deleted_packages": deleted,
        "freed_bytes": freed,
        "over_budget": remaining > quota_bytes,
    }
    if deleted:
        logger.warning("Deleted %d oldest package(s), freeing %d bytes", deleted, freed)
    if result["over_budget"]:
        logger.warning("Container is over its budget (%d of %d bytes): the rest is newer than %s hours "
                       "or could not be deleted", remaining, quota_bytes, min_age_hours)
    logger.info("Sweep result: %s", json.dumps(result))
    return result


def _delete(container, package: Package) -> bool:
    try:
        delete_package(container, package)
        return True
    except Exception as e:
        logger.warning("Could not delete %s: %s", package.name, e)
        return False


def _write_status(container, status: dict) -> None:
    try:
        container.upload_blob(STATUS_BLOB, json.dumps(status, indent=2).encode(), overwrite=True)
    except Exception as e:
        logger.warning("Could not write %s: %s", STATUS_BLOB, e)
