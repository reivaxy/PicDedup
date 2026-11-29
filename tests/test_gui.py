"""Offscreen GUI/preview checks with generated media; no real files are recycled."""

import os
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import cv2
import numpy as np
from PIL import Image
from pillow_heif import register_heif_opener
from PySide6.QtCore import QEvent, QEventLoop, Qt, QTimer
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QHeaderView, QListWidget, QMessageBox

from picdedup.app import BulkCleanupThread, MainWindow, PreviewLabel, ScanThread, default_kept_paths
from picdedup.core import CleanupResult, DuplicateGroup, MediaFile, scan_folder
from picdedup.preview import image_thumbnail, video_thumbnail


class GuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        register_heif_opener()
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        image = Image.new("RGB", (400, 200), "#287ac4")
        image.save(self.root / "a.png")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "b.png").write_bytes((self.root / "a.png").read_bytes())
        self.window = MainWindow()
        self.window.show()
        self.app.processEvents()
        self.addCleanup(self.close_window)

    def close_window(self):
        self.window.preview_pool.waitForDone()
        self.window.close()
        self.window.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def populate(self):
        self.window.scan_completed(scan_folder(self.root, Event(), lambda *_: None))

    def test_copy_columns_default_to_thirty_fifty_twenty_and_remain_resizable(self):
        tree = self.window.copies
        widths = [tree.columnWidth(index) for index in range(3)]
        total = sum(widths)
        for width, proportion in zip(widths, (0.3, 0.5, 0.2)):
            self.assertAlmostEqual(width, total * proportion, delta=2)
        self.assertFalse(tree.header().stretchLastSection())
        for index in range(3):
            self.assertEqual(tree.header().sectionResizeMode(index), QHeaderView.ResizeMode.Interactive)
            tree.setColumnWidth(index, 150 + index * 30)
        self.window.hide()
        self.window.show()
        self.populate()
        self.assertEqual([tree.columnWidth(index) for index in range(3)], [150, 180, 210])

    def test_defaults_to_keep_all_and_prevents_unchecking_last(self):
        self.populate()
        tree = self.window.copies
        self.assertEqual(tree.topLevelItemCount(), 2)
        self.assertFalse(self.window.cleanup.isEnabled())
        tree.topLevelItem(0).setCheckState(0, Qt.CheckState.Unchecked)
        self.assertTrue(self.window.cleanup.isEnabled())
        tree.topLevelItem(1).setCheckState(0, Qt.CheckState.Unchecked)
        self.assertEqual(tree.topLevelItem(1).checkState(0), Qt.CheckState.Checked)
        self.assertEqual(len(self.window.choices[self.window.groups[0].digest]), 1)

    def test_file_columns_follow_window_and_splitter_resize(self):
        self.populate()
        tree = self.window.copies
        self.window.resize(1200, 800)
        self.app.processEvents()
        tree.setColumnWidth(0, 300)
        tree.setColumnWidth(1, 200)
        tree.setColumnWidth(2, 100)
        for width in (1500, 1000):
            self.window.resize(width, 800)
            self.app.processEvents()
            available = tree.viewport().width()
            self.assertAlmostEqual(sum(tree.columnWidth(i) for i in range(3)), available, delta=2)
            self.assertAlmostEqual(tree.columnWidth(0) / available, 0.5, delta=0.01)
            self.assertAlmostEqual(tree.columnWidth(1) / available, 1 / 3, delta=0.01)
        self.window.splitter.setSizes([400, 600])
        self.app.processEvents()
        available = tree.viewport().width()
        self.assertAlmostEqual(sum(tree.columnWidth(i) for i in range(3)), available, delta=2)
        self.assertAlmostEqual(tree.columnWidth(0) / available, 0.5, delta=0.01)

    def test_choices_survive_revisiting_group(self):
        self.populate()
        self.window.copies.topLevelItem(1).setCheckState(0, Qt.CheckState.Unchecked)
        self.window.show_group(0)
        self.assertEqual(self.window.copies.topLevelItem(1).checkState(0), Qt.CheckState.Unchecked)

    def test_picture_folder_defaults_match_exact_names_and_nested_folders(self):
        paths = [
            self.root / "Camera" / "a.png",
            self.root / "pIcTuReS" / "Vacation" / "b.png",
            self.root / "DCIM" / "100MEDIA" / "c.png",
            self.root / "Camera Roll" / "d.png",
            self.root / "Pictures Backup" / "e.png",
            self.root / "MyCamera" / "f.png",
        ]
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((self.root / "a.png").read_bytes())
        group = DuplicateGroup("test", tuple(MediaFile.read(path) for path in paths))
        self.assertEqual(default_kept_paths(group), set(paths[-2:]))

    def test_all_picture_folder_copies_retain_first_keeper(self):
        camera = self.root / "Camera"
        camera.mkdir()
        first = camera / "a.png"
        second = camera / "b.png"
        first.write_bytes((self.root / "a.png").read_bytes())
        second.write_bytes(first.read_bytes())
        group = DuplicateGroup("test", (MediaFile.read(first), MediaFile.read(second)))
        self.assertEqual(default_kept_paths(group), {first})

    def test_picture_folder_defaults_are_visible_and_manual_overrides_persist(self):
        camera = self.root / "Camera"
        camera.mkdir()
        unwanted = camera / "copy.png"
        unwanted.write_bytes((self.root / "a.png").read_bytes())
        self.populate()
        group = self.window.groups[0]
        self.assertNotIn(unwanted, self.window.choices[group.digest])
        self.assertIn("Ready to recycle: 1 unchecked", self.window.group_list.item(0).text())
        self.assertTrue(self.window.cleanup_all.isEnabled())
        for index in range(self.window.copies.topLevelItemCount()):
            item = self.window.copies.topLevelItem(index)
            if Path(item.data(0, Qt.ItemDataRole.UserRole)) == unwanted:
                self.assertEqual(item.checkState(0), Qt.CheckState.Unchecked)
                item.setCheckState(0, Qt.CheckState.Checked)
        self.window.show_group(0)
        self.assertIn(unwanted, self.window.choices[group.digest])
        self.assertFalse(self.window.cleanup_all.isEnabled())
        self.assertNotIn("Ready to recycle", self.window.group_list.item(0).text())

    def test_unopened_groups_keep_all_and_are_excluded_from_bulk_cleanup(self):
        self.populate_multiple_groups()
        # Add a picture-folder copy to each distinct group before a fresh scan.
        self.window.group_list.clear()
        camera = self.root / "Camera"
        camera.mkdir()
        for index, group in enumerate(self.window.groups):
            (camera / f"copy{index}.png").write_bytes(group.files[0].path.read_bytes())
        self.window.choices.clear()
        self.populate()
        first, second = self.window.groups
        self.assertIn(first.digest, self.window.opened_groups)
        self.assertNotIn(second.digest, self.window.opened_groups)
        self.assertEqual(len(self.window.choices[first.digest]), len(first.files) - 1)
        self.assertEqual(self.window.choices[second.digest], {media.path for media in second.files})
        self.assertNotIn("Ready to recycle", self.window.group_list.item(1).text())
        with patch.object(QMessageBox, "exec", return_value=QMessageBox.StandardButton.Yes), \
                patch.object(self.window, "start_worker") as start:
            self.window.start_bulk_cleanup()
        self.assertEqual([group.digest for group, _ in start.call_args.args[0].selections], [first.digest])
        self.window.group_list.setCurrentRow(1)
        self.assertIn(second.digest, self.window.opened_groups)
        self.assertEqual(len(self.window.choices[second.digest]), len(second.files) - 1)
        self.assertIn("Ready to recycle: 1 unchecked", self.window.group_list.item(1).text())

    def test_group_list_marks_unchecked_copies_until_rechecked(self):
        self.populate()
        item = self.window.group_list.item(0)
        self.assertNotIn("Ready to recycle", item.text())
        self.window.copies.topLevelItem(1).setCheckState(0, Qt.CheckState.Unchecked)
        self.assertTrue(item.text().startswith("● "))
        self.assertIn("Ready to recycle: 1 unchecked", item.text())
        self.window.show_group(0)
        self.assertIn("Ready to recycle: 1 unchecked", item.text())
        self.window.copies.topLevelItem(1).setCheckState(0, Qt.CheckState.Checked)
        self.assertNotIn("Ready to recycle", item.text())
        self.assertFalse(item.text().startswith("● "))

    def test_group_list_distinguishes_pending_recycling_from_reviewed(self):
        self.populate()
        self.window.mark_keep_all()
        item = self.window.group_list.item(0)
        self.assertTrue(item.text().startswith("✓ "))
        self.window.copies.topLevelItem(1).setCheckState(0, Qt.CheckState.Unchecked)
        self.assertTrue(item.text().startswith("● "))
        group = self.window.groups[0]
        self.window.cleanup_completed(CleanupResult(removed=[group.files[1].path]))
        self.assertTrue(item.text().startswith("✓ "))
        self.assertNotIn("Ready to recycle", item.text())

    def test_successful_cleanup_updates_remaining_copies(self):
        self.populate()
        group = self.window.groups[0]
        unwanted = group.files[1].path
        self.window.choices[group.digest] = {group.files[0].path}
        self.window.cleanup_completed(CleanupResult(removed=[unwanted]))
        self.assertEqual(len(self.window.groups[0].files), 1)
        self.assertFalse(self.window.cleanup.isEnabled())
        self.assertEqual(self.window.removed_count, 1)

    def test_partial_failure_keeps_failed_copy_visible(self):
        self.populate()
        group = self.window.groups[0]
        self.window.choices[group.digest] = {group.files[0].path}
        with patch.object(self.window, "show_details") as details:
            self.window.cleanup_completed(CleanupResult(errors=["Recycle failed"]))
        self.assertEqual(len(self.window.groups[0].files), 2)
        self.assertNotIn(group.digest, self.window.reviewed)
        details.assert_called_once()

    def test_stale_preview_is_ignored(self):
        self.window.preview_token = 20
        self.window.preview_ready(19, QImage(10, 10, QImage.Format.Format_RGB32), "")
        self.assertIsNone(self.window.preview.image)

    def populate_multiple_groups(self):
        Image.new("RGB", (80, 60), "red").save(self.root / "c.png")
        (self.root / "sub" / "d.png").write_bytes((self.root / "c.png").read_bytes())
        self.populate()
        self.assertEqual(len(self.window.groups), 2)

    def test_bulk_button_tracks_other_groups_and_busy_state(self):
        self.populate_multiple_groups()
        self.assertFalse(self.window.cleanup_all.isEnabled())
        self.window.copies.topLevelItem(1).setCheckState(0, Qt.CheckState.Unchecked)
        self.window.group_list.setCurrentRow(1)
        self.assertFalse(self.window.cleanup.isEnabled())
        self.assertTrue(self.window.cleanup_all.isEnabled())
        self.window.busy = True
        self.window.update_controls()
        self.assertFalse(self.window.cleanup_all.isEnabled())
        self.window.busy = False

    def test_bulk_confirmation_uses_saved_choices_across_groups(self):
        self.populate_multiple_groups()
        for index in range(2):
            self.window.group_list.setCurrentRow(index)
            self.window.copies.topLevelItem(1).setCheckState(0, Qt.CheckState.Unchecked)
        captured = []

        def confirm(message):
            captured.append((message.text(), message.detailedText(), message.defaultButton().text()))
            return QMessageBox.StandardButton.Yes

        with patch.object(QMessageBox, "exec", new=confirm), \
                patch.object(self.window, "start_worker") as start:
            self.window.cleanup_all.click()
        worker = start.call_args.args[0]
        self.assertIsInstance(worker, BulkCleanupThread)
        self.assertEqual(len(worker.selections), 2)
        self.assertIn("2 unchecked copies across 2 groups", captured[0][0])
        self.assertIn("Cancel", captured[0][2])
        for group, kept in worker.selections:
            self.assertEqual(kept, {group.files[0].path})
            for media in group.files:
                self.assertIn(str(media.path), captured[0][1])
        self.window.choices[self.window.groups[0].digest].clear()
        self.assertEqual(len(worker.selections[0][1]), 1)

    def test_confirmation_visibly_lists_only_recycle_targets(self):
        self.populate_multiple_groups()
        unwanted = []
        for index, group in enumerate(self.window.groups):
            self.window.group_list.setCurrentRow(index)
            self.window.copies.topLevelItem(1).setCheckState(0, Qt.CheckState.Unchecked)
            unwanted.append(str(group.files[1].path))
        visible_lists = []

        def cancel(message):
            files = message.findChild(QListWidget, "recycle_files")
            self.assertIsNotNone(files)
            self.assertFalse(files.isHidden())
            visible_lists.append([files.item(index).text() for index in range(files.count())])
            return QMessageBox.StandardButton.Cancel

        with patch.object(QMessageBox, "exec", new=cancel), \
                patch.object(self.window, "start_worker") as start:
            self.window.start_cleanup()
            self.window.start_bulk_cleanup()
        self.assertEqual(visible_lists, [[unwanted[1]], unwanted])
        start.assert_not_called()

    def test_bulk_cancel_and_empty_selection_do_not_start_worker(self):
        self.populate()
        with patch.object(QMessageBox, "exec", return_value=QMessageBox.StandardButton.Cancel) as confirm, \
                patch.object(self.window, "start_worker") as start:
            self.window.start_bulk_cleanup()
            confirm.assert_not_called()
            self.window.copies.topLevelItem(1).setCheckState(0, Qt.CheckState.Unchecked)
            self.window.start_bulk_cleanup()
            confirm.assert_called_once()
            start.assert_not_called()

    def test_bulk_results_update_all_groups_and_preserve_selection(self):
        self.populate_multiple_groups()
        results = []
        for group in self.window.groups:
            self.window.choices[group.digest] = {group.files[0].path}
            results.append((group.digest, CleanupResult(removed=[group.files[1].path])))
        self.window.group_list.setCurrentRow(1)
        self.window.bulk_cleanup_completed(results)
        self.assertEqual(self.window.group_list.currentRow(), 1)
        self.assertTrue(all(len(group.files) == 1 for group in self.window.groups))
        self.assertEqual(len(self.window.reviewed), 2)
        self.assertEqual(self.window.removed_count, 2)
        self.assertFalse(self.window.cleanup_all.isEnabled())

    def test_bulk_worker_stops_on_error_and_reports_partial_results(self):
        self.populate_multiple_groups()
        selections = [(group, {group.files[0].path}) for group in self.window.groups]
        worker = BulkCleanupThread(selections, self.window)
        results = []
        worker.completed.connect(results.append)
        partial = CleanupResult(removed=[selections[0][0].files[1].path], errors=["Recycle failed"])
        with patch("picdedup.app.recycle_group", return_value=partial) as recycle:
            worker.run()
        recycle.assert_called_once()
        with patch.object(self.window, "show_details") as details:
            self.window.bulk_cleanup_completed(results[0])
        self.assertEqual(len(self.window.groups[0].files), 1)
        self.assertEqual(len(self.window.groups[1].files), 2)
        self.assertEqual(self.window.removed_count, 1)
        self.assertNotIn(self.window.groups[0].digest, self.window.reviewed)
        details.assert_called_once()

    def test_bulk_worker_runs_each_selected_group_and_handles_exception(self):
        self.populate_multiple_groups()
        selections = [(group, {group.files[0].path}) for group in self.window.groups]
        worker = BulkCleanupThread(selections, self.window)
        results = []
        worker.completed.connect(results.append)
        first = CleanupResult(removed=[selections[0][0].files[1].path])
        with patch("picdedup.app.recycle_group", side_effect=[first, OSError("Unavailable")]) as recycle:
            worker.run()
        self.assertEqual(recycle.call_count, 2)
        self.assertEqual(len(results[0]), 2)
        self.assertEqual(results[0][0][1].removed, first.removed)
        self.assertIn("Unavailable", results[0][1][1].errors[0])

    def test_preview_resizes_preserving_aspect(self):
        label = PreviewLabel()
        label.show()
        label.resize(600, 400)
        label.show_image(image_thumbnail(self.root / "a.png"))
        self.app.processEvents()
        large = label.pixmap().size()
        label.resize(300, 200)
        self.app.processEvents()
        small = label.pixmap().size()
        self.assertLess(small.width(), large.width())
        self.assertAlmostEqual(small.width() / small.height(), 2.0, delta=0.02)
        label.close()

    def test_image_and_heic_previews(self):
        self.assertFalse(image_thumbnail(self.root / "a.png").isNull())
        heic = self.root / "test.heic"
        Image.new("RGB", (64, 48), "red").save(heic)
        self.assertFalse(image_thumbnail(heic).isNull())

    def test_video_still_preview(self):
        path = self.root / "video.avi"
        writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), 10, (64, 48))
        self.assertTrue(writer.isOpened())
        try:
            for _ in range(5):
                writer.write(np.full((48, 64, 3), 120, dtype=np.uint8))
        finally:
            writer.release()
        preview = video_thumbnail(path)
        self.assertFalse(preview.isNull())
        self.assertEqual((preview.width(), preview.height()), (64, 48))

    def test_background_scan_emits_results(self):
        worker = ScanThread(self.root, self.window)
        results = []
        worker.completed.connect(results.append)
        loop = QEventLoop()
        worker.finished.connect(loop.quit)
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        timer.start(10000)
        worker.start()
        loop.exec()
        worker.cancel.set()
        worker.wait()
        self.app.processEvents()
        self.assertEqual(len(results), 1)
        self.assertEqual(len(results[0].groups), 1)


if __name__ == "__main__":
    unittest.main()