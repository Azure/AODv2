import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "infra", "sweeper"))
import sweeper  # noqa: E402

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


class NotFound(Exception):
    status_code = 404


class FakeVersionedContainer:
    """Blob container with versioning on: deleting a blob keeps its versions."""

    def __init__(self):
        self.versions = {}  # name -> list of [version_id, size, created, is_current]
        self.uploads = {}
        self.deletes = []
        self.fail = None

    def add(self, name, size, hours_old, versions=1, seconds_old=0):
        created = NOW - timedelta(hours=hours_old, seconds=seconds_old)
        self.versions[name] = [[f"{name}#{i}", size, created, i == versions - 1] for i in range(versions)]

    def list_blobs(self, include=None):
        assert include == ["versions"]
        if self.fail:
            raise self.fail
        snapshot = [(name, [list(v) for v in versions]) for name, versions in sorted(self.versions.items())]
        for name, versions in snapshot:
            for version_id, size, created, current in versions:
                yield SimpleNamespace(name=name, size=size, creation_time=created,
                                      version_id=version_id, is_current_version=current)

    def delete_blob(self, name, version_id=None):
        self.deletes.append((name, version_id))
        versions = self.versions.get(name, [])
        if version_id is None:
            current = [v for v in versions if v[3]]
            if not current:
                raise NotFound()
            current[0][3] = False
        else:
            if not any(v[0] == version_id for v in versions):
                raise NotFound()
            self.versions[name] = [v for v in versions if v[0] != version_id]
            if not self.versions[name]:
                del self.versions[name]

    def upload_blob(self, name, data, overwrite):
        self.uploads[name] = data


class SweeperTest(unittest.TestCase):
    def setUp(self):
        self.container = FakeVersionedContainer()

    def sweep(self, quota_bytes, min_age_hours=24):
        return sweeper.sweep(self.container, quota_bytes, min_age_hours=min_age_hours, now=NOW)

    def test_nothing_is_deleted_under_the_high_water_mark(self):
        self.container.add("aodv2/v1/h/a.tar.zst", 90, hours_old=100)

        status = self.sweep(quota_bytes=100)

        self.assertEqual(self.container.deletes, [])
        self.assertFalse(status["over_budget"])
        self.assertIn(sweeper.STATUS_BLOB, self.container.uploads)

    def test_deletes_oldest_packages_and_all_their_versions_down_to_low_water(self):
        self.container.add("aodv2/v1/h/oldest.tar.zst", 30, hours_old=300, versions=2)
        self.container.add("aodv2/v1/h/older.tar.zst", 30, hours_old=200)
        self.container.add("aodv2/v1/h/old.tar.zst", 30, hours_old=100)
        self.container.add("aodv2/v1/h/new.tar.zst", 30, hours_old=50)
        self.container.add("notes.txt", 10_000, hours_old=999)

        status = self.sweep(quota_bytes=160)  # 150 used (oldest has 2 versions): over 144, drain to 112

        self.assertEqual(sorted(self.container.versions),
                         ["aodv2/v1/h/new.tar.zst", "aodv2/v1/h/old.tar.zst", "aodv2/v1/h/older.tar.zst",
                          "notes.txt"])
        self.assertEqual(self.container.deletes, [("aodv2/v1/h/oldest.tar.zst", None),
                                                  ("aodv2/v1/h/oldest.tar.zst", "aodv2/v1/h/oldest.tar.zst#0"),
                                                  ("aodv2/v1/h/oldest.tar.zst", "aodv2/v1/h/oldest.tar.zst#1")])
        self.assertEqual((status["used_bytes"], status["remaining_bytes"]), (150, 90))
        self.assertEqual(status["deleted_packages"], 1)

    def test_recent_packages_are_kept_even_over_budget(self):
        self.container.add("aodv2/v1/h/old.tar.zst", 50, hours_old=48)
        self.container.add("aodv2/v1/h/recent.tar.zst", 200, hours_old=2)

        status = self.sweep(quota_bytes=100)

        self.assertEqual(list(self.container.versions), ["aodv2/v1/h/recent.tar.zst"])
        self.assertTrue(status["over_budget"])
        self.assertEqual(status["remaining_bytes"], 200)

    def test_within_one_minute_only_the_oldest_needed_are_deleted(self):
        for i in range(5):
            self.container.add(f"aodv2/v1/h/p{i}.tar.zst", 10, hours_old=100, seconds_old=50 - i)

        status = self.sweep(quota_bytes=50)  # 50 used: over 45, drain to 35

        self.assertEqual(sorted(self.container.versions), ["aodv2/v1/h/p2.tar.zst", "aodv2/v1/h/p3.tar.zst",
                                                           "aodv2/v1/h/p4.tar.zst"])
        self.assertEqual(status["remaining_bytes"], 30)

    def test_protection_applies_within_a_minute(self):
        now = NOW + timedelta(seconds=30)  # protection starts at 12:00:30, 24 h earlier
        self.container.add("aodv2/v1/h/older.tar.zst", 100, hours_old=24, seconds_old=-10)  # 12:00:10
        self.container.add("aodv2/v1/h/newer.tar.zst", 100, hours_old=24, seconds_old=-50)  # 12:00:50

        status = sweeper.sweep(self.container, quota_bytes=100, min_age_hours=24, now=now)

        self.assertEqual(list(self.container.versions), ["aodv2/v1/h/newer.tar.zst"])
        self.assertFalse(status["over_budget"])

    def test_a_failed_run_records_its_error(self):
        self.container.fail = RuntimeError("listing failed")

        with self.assertRaises(RuntimeError):
            self.sweep(quota_bytes=100)
        self.assertIn(b"listing failed", self.container.uploads[sweeper.STATUS_BLOB])


if __name__ == "__main__":
    unittest.main()
