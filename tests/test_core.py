import os
import tempfile
import unittest
from pathlib import Path
from threading import Event

from picdedup.core import (
    DuplicateGroup,
    MediaFile,
    ScanCancelled,
    file_digest,
    recycle_group,
    scan_folder,
)


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def write(self, name, data=b"same image content"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def scan(self):
        return scan_folder(self.root, Event(), lambda *_: None)

    def test_recursive_duplicates_different_names_and_extensions(self):
        self.write("photo.JPG")
        self.write("sub/renamed.png")
        self.write("another.jpg", b"other image bytes!")
        self.write("ignored.txt")
        result = self.scan()
        self.assertEqual(result.media_count, 3)
        self.assertEqual(len(result.groups), 1)
        self.assertEqual(len(result.groups[0].files), 2)

    def test_equal_size_different_contents_are_not_duplicates(self):
        self.write("a.mp4", b"aaaa")
        self.write("b.mp4", b"bbbb")
        self.assertEqual(self.scan().groups, [])

    def test_empty_media_files_grouped(self):
        self.write("a.jpg", b"")
        self.write("b.jpg", b"")
        self.assertEqual(len(self.scan().groups), 1)

    def test_hard_links_not_counted_as_copies(self):
        path = self.write("a.jpg")
        os.link(path, self.root / "b.jpg")
        self.assertEqual(self.scan().groups, [])

    def test_cancelled_scan(self):
        cancel = Event()
        cancel.set()
        with self.assertRaises(ScanCancelled):
            scan_folder(self.root, cancel, lambda *_: None)

    def duplicate_group(self):
        self.write("a.jpg")
        self.write("b.jpg")
        return self.scan().groups[0]

    def test_keep_at_least_one(self):
        group = self.duplicate_group()
        with self.assertRaises(ValueError):
            recycle_group(group, set(), lambda _: None)

    def test_invalid_keeper_rejected(self):
        group = self.duplicate_group()
        with self.assertRaises(ValueError):
            recycle_group(group, {self.root / "missing.jpg"}, lambda _: None)

    def test_recycles_only_unchecked(self):
        group = self.duplicate_group()
        kept = group.files[0].path
        calls = []
        result = recycle_group(group, {kept}, calls.append)
        self.assertEqual(calls, [str(group.files[1].path)])
        self.assertEqual(result.removed, [group.files[1].path])
        self.assertEqual(result.errors, [])
        self.assertTrue(kept.exists())

    def test_keep_all_does_nothing(self):
        group = self.duplicate_group()
        calls = []
        result = recycle_group(group, {item.path for item in group.files}, calls.append)
        self.assertEqual(calls, [])
        self.assertEqual(result.removed, [])

    def test_changed_kept_file_aborts_all_deletion(self):
        group = self.duplicate_group()
        kept = group.files[0].path
        kept.write_bytes(b"changed")
        calls = []
        result = recycle_group(group, {kept}, calls.append)
        self.assertEqual(calls, [])
        self.assertTrue(result.errors)

    def test_missing_copy_aborts_preflight(self):
        group = self.duplicate_group()
        group.files[1].path.unlink()
        calls = []
        result = recycle_group(group, {group.files[0].path}, calls.append)
        self.assertEqual(calls, [])
        self.assertTrue(result.errors)

    def test_rehash_detects_same_size_change_with_restored_mtime(self):
        group = self.duplicate_group()
        changed = group.files[1]
        changed.path.write_bytes(b"x" * changed.size)
        os.utime(changed.path, ns=(changed.mtime_ns, changed.mtime_ns))
        calls = []
        result = recycle_group(group, {group.files[0].path}, calls.append)
        self.assertEqual(calls, [])
        self.assertTrue(result.errors)

    def test_trash_failure_reported_no_fallback(self):
        group = self.duplicate_group()

        def fail(_):
            raise OSError("Recycle Bin unavailable")

        result = recycle_group(group, {group.files[0].path}, fail)
        self.assertEqual(result.removed, [])
        self.assertTrue(result.errors)
        self.assertTrue(all(item.path.exists() for item in group.files))

    def test_stop_after_partial_cleanup_failure(self):
        group = self.duplicate_group()
        third = self.write("c.jpg")
        fourth = self.write("d.jpg")
        group = DuplicateGroup(group.digest, group.files + (MediaFile.read(third), MediaFile.read(fourth)))
        calls = []

        def trash(path):
            calls.append(path)
            if len(calls) == 2:
                raise OSError("Denied")

        result = recycle_group(group, {group.files[0].path}, trash)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(result.removed), 1)
        self.assertTrue(result.errors)

    def test_changed_snapshot_rejected_by_hash(self):
        path = self.write("a.jpg")
        media = MediaFile.read(path)
        path.write_bytes(b"new")
        with self.assertRaises(OSError):
            file_digest(media)


if __name__ == "__main__":
    unittest.main()