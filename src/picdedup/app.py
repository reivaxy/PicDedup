"""Resizable Qt desktop interface for duplicate review."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from threading import Event

from pillow_heif import register_heif_opener
from PySide6.QtCore import QSettings, Qt, QThread, QThreadPool, QUrl, Signal
from PySide6.QtGui import QCloseEvent, QDesktopServices, QImage, QPixmap, QResizeEvent, QShowEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialogButtonBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .core import (
    CleanupResult,
    DuplicateGroup,
    ScanCancelled,
    ScanResult,
    recycle_group,
    scan_folder,
)
from .preview import PreviewTask


DEFAULT_PICTURE_FOLDERS = frozenset({"camera", "dcim", "pictures", "camera roll"})


def default_kept_paths(group: DuplicateGroup) -> set[Path]:
    """Prefer copies outside common picture folders, but always retain a keeper."""
    kept = {
        media.path for media in group.files
        if not any(parent.name.casefold() in DEFAULT_PICTURE_FOLDERS for parent in media.path.parents)
    }
    return kept or {group.files[0].path}


def add_recycle_file_list(message: QMessageBox, paths: list[Path]) -> None:
    """Show every recycle target directly above the confirmation buttons."""
    files = QListWidget(message)
    files.setObjectName("recycle_files")
    files.setAccessibleName("Files to move to the Recycle Bin")
    for path in paths:
        files.addItem(str(path))
        files.item(files.count() - 1).setToolTip(str(path))
    files.setMinimumWidth(560)
    files.setFixedHeight(min(260, max(100, 26 * len(paths) + 12)))
    layout = message.layout()
    assert isinstance(layout, QGridLayout)
    buttons = message.findChild(QDialogButtonBox)
    assert buttons is not None
    row, column, row_span, column_span = layout.getItemPosition(layout.indexOf(buttons))
    layout.removeWidget(buttons)
    layout.addWidget(QLabel("Files to move to the Recycle Bin:", message), row, 0, 1, layout.columnCount())
    layout.addWidget(files, row + 1, 0, 1, layout.columnCount())
    layout.addWidget(buttons, row + 2, column, row_span, column_span)


def format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{size} B"
        value /= 1024
    return str(size)


class ScanThread(QThread):
    progress = Signal(str, int, int)
    completed = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, root: Path, parent: QWidget):
        super().__init__(parent)
        self.root = root
        self.cancel = Event()
        self.last_update = 0.0

    def report(self, message: str, done: int, total: int) -> None:
        now = time.monotonic()
        if now - self.last_update >= 0.1 or (total and done == total):
            self.last_update = now
            self.progress.emit(message, done, total)

    def run(self) -> None:
        try:
            self.completed.emit(scan_folder(self.root, self.cancel, self.report))
        except ScanCancelled:
            self.cancelled.emit()
        except Exception as error:
            self.failed.emit(str(error))


class CleanupThread(QThread):
    progress = Signal(str, int, int)
    completed = Signal(object)
    failed = Signal(str)

    def __init__(self, group: DuplicateGroup, kept: set[Path], parent: QWidget):
        super().__init__(parent)
        self.group = group
        self.kept = kept

    def run(self) -> None:
        try:
            self.completed.emit(recycle_group(self.group, self.kept, progress=self.progress.emit))
        except Exception as error:
            self.failed.emit(str(error))


class BulkCleanupThread(QThread):
    progress = Signal(str, int, int)
    completed = Signal(object)
    failed = Signal(str)

    def __init__(self, selections: list[tuple[DuplicateGroup, set[Path]]], parent: QWidget):
        super().__init__(parent)
        self.selections = [(group, kept.copy()) for group, kept in selections]

    def run(self) -> None:
        results: list[tuple[str, CleanupResult]] = []
        for index, (group, kept) in enumerate(self.selections):
            self.progress.emit("Recycling unchecked copies across groups", index, len(self.selections))
            try:
                result = recycle_group(group, kept)
            except Exception as error:
                result = CleanupResult(errors=[f"Cleanup stopped for {group.files[0].path}: {error}"])
            results.append((group.digest, result))
            if result.errors:
                break
        self.progress.emit("Cleanup finished", len(results), len(self.selections))
        self.completed.emit(results)


class PreviewLabel(QLabel):
    def __init__(self):
        super().__init__("Select a folder, then scan to find duplicate media.")
        self.image: QImage | None = None
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumSize(240, 180)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.setWordWrap(True)
        self.setStyleSheet("background: #101722; border-radius: 12px; color: #a7b6cc; padding: 12px;")

    def show_image(self, image: QImage | None, message: str = "") -> None:
        self.image = image
        self.clear()
        if image is None:
            self.setText(message)
        else:
            self.rescale()

    def rescale(self) -> None:
        if self.image is not None:
            area = self.contentsRect().size()
            self.setPixmap(QPixmap.fromImage(self.image).scaled(
                max(1, area.width() - 24), max(1, area.height() - 24),
                Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation,
            ))

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self.rescale()


class ResizableFileTree(QTreeWidget):
    """Scale manually adjustable column proportions when the table width changes."""

    def __init__(self):
        super().__init__()
        self.columns_initialized = False

    def resizeEvent(self, event: QResizeEvent) -> None:
        widths = [self.columnWidth(index) for index in range(self.columnCount())]
        super().resizeEvent(event)
        if (not self.columns_initialized or event.size().width() == event.oldSize().width()
                or not widths or not sum(widths)):
            return
        available = self.viewport().width()
        total = sum(widths)
        scaled = [round(available * width / total) for width in widths[:-1]]
        scaled.append(available - sum(scaled))
        for index, width in enumerate(scaled):
            self.setColumnWidth(index, width)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("PicDedup — duplicate media review")
        self.resize(1200, 800)
        self.setMinimumSize(800, 560)
        self.settings = QSettings("PicDedup", "PicDedup")
        self.groups: list[DuplicateGroup] = []
        self.choices: dict[str, set[Path]] = {}
        self.reviewed: set[str] = set()
        self.opened_groups: set[str] = set()
        self.worker: ScanThread | CleanupThread | BulkCleanupThread | None = None
        self.busy = False
        self.close_after_scan = False
        self.preview_token = 0
        self.preview_pool = QThreadPool(self)
        self.preview_pool.setMaxThreadCount(2)
        self.removed_count = 0
        self.build_ui()
        geometry = self.settings.value("geometry")
        if geometry is not None:
            self.restoreGeometry(geometry)
        self.update_controls()

    def build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)
        title = QLabel("PicDedup")
        title.setStyleSheet("font-size: 28px; font-weight: 700; color: #e9f1ff;")
        layout.addWidget(title)
        layout.addWidget(QLabel("Find identical photos & videos. Review every copy. Keep what matters."))
        folder_row = QHBoxLayout()
        self.folder = QLineEdit(str(self.settings.value("folder", "")))
        self.folder.setPlaceholderText("Choose a folder — subfolders are included")
        self.browse = QPushButton("Choose folder…")
        self.browse.clicked.connect(self.choose_folder)
        self.scan = QPushButton("Scan media")
        self.scan.setObjectName("primary")
        self.scan.clicked.connect(self.start_scan)
        self.cancel = QPushButton("Cancel")
        self.cancel.clicked.connect(self.cancel_scan)
        folder_row.addWidget(self.folder, 1)
        for button in (self.browse, self.scan, self.cancel):
            folder_row.addWidget(button)
        layout.addLayout(folder_row)
        self.summary = QLabel("Exact contents only • No visually-similar matching • Nothing is deleted automatically")
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(QLabel("DUPLICATE GROUPS"))
        self.group_list = QListWidget()
        self.group_list.currentRowChanged.connect(self.show_group)
        left_layout.addWidget(self.group_list)
        self.splitter.addWidget(left)
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(8, 0, 0, 0)
        self.group_title = QLabel("No group selected")
        self.group_title.setWordWrap(True)
        self.group_title.setStyleSheet("font-size: 17px; font-weight: 600;")
        right_layout.addWidget(self.group_title)
        self.detail_splitter = QSplitter(Qt.Orientation.Vertical)
        preview_container = QWidget()
        preview_layout = QVBoxLayout(preview_container)
        preview_layout.setContentsMargins(0, 0, 0, 0)
        self.preview = PreviewLabel()
        preview_layout.addWidget(self.preview, 1)
        self.preview_path = QLabel("Image preview / static video thumbnail")
        self.preview_path.setWordWrap(True)
        self.preview_path.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        preview_layout.addWidget(self.preview_path)
        self.detail_splitter.addWidget(preview_container)
        copies_container = QWidget()
        copies_layout = QVBoxLayout(copies_container)
        copies_layout.setContentsMargins(0, 8, 0, 0)
        copies_layout.addWidget(QLabel("Checked = KEEP • Unchecked = move to Recycle Bin after confirmation"))
        self.copies = ResizableFileTree()
        self.copies.setHeaderLabels(["Keep / filename", "Folder", "Size"])
        self.copies.setRootIsDecorated(False)
        self.copies.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.copies.header().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.copies.header().setStretchLastSection(False)
        self.copy_columns_initialized = False
        self.copies.itemChanged.connect(self.choice_changed)
        self.copies.currentItemChanged.connect(self.copy_selected)
        copies_layout.addWidget(self.copies)
        self.open_folder = QPushButton("Open selected folder")
        self.open_folder.clicked.connect(self.open_selected_folder)
        copies_layout.addWidget(self.open_folder, alignment=Qt.AlignmentFlag.AlignLeft)
        self.detail_splitter.addWidget(copies_container)
        self.detail_splitter.setSizes([400, 230])
        right_layout.addWidget(self.detail_splitter, 1)
        self.splitter.addWidget(right)
        self.splitter.setSizes([290, 870])
        self.splitter.setChildrenCollapsible(False)
        self.detail_splitter.setChildrenCollapsible(False)
        layout.addWidget(self.splitter, 1)

        self.selection_info = QLabel("Copies in common picture folders are unchecked by default.")
        self.selection_info.setWordWrap(True)
        selection_row = QHBoxLayout()
        selection_row.addWidget(self.selection_info, 1)
        self.cleanup_all = QPushButton("Recycle all unchecked copies…")
        self.cleanup_all.setObjectName("danger")
        self.cleanup_all.setToolTip("Recycle unchecked copies in every group in the list.")
        self.cleanup_all.clicked.connect(self.start_bulk_cleanup)
        selection_row.addWidget(self.cleanup_all)
        layout.addLayout(selection_row)
        actions = QHBoxLayout()
        self.previous = QPushButton("← Previous")
        self.previous.clicked.connect(lambda: self.navigate(-1))
        self.next = QPushButton("Next →")
        self.next.clicked.connect(lambda: self.navigate(1))
        self.keep_all = QPushButton("Keep all / mark reviewed")
        self.keep_all.clicked.connect(self.mark_keep_all)
        self.cleanup = QPushButton("Recycle unchecked copies…")
        self.cleanup.setObjectName("danger")
        self.cleanup.clicked.connect(self.start_cleanup)
        actions.addWidget(self.previous)
        actions.addWidget(self.next)
        actions.addStretch()
        actions.addWidget(self.keep_all)
        actions.addWidget(self.cleanup)
        layout.addLayout(actions)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        layout.addWidget(self.progress)
        self.status = QLabel("Ready. Select a folder to begin.")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self.copy_columns_initialized:
            width = self.copies.viewport().width()
            filename_width = round(width * 0.3)
            folder_width = round(width * 0.5)
            self.copies.setColumnWidth(0, filename_width)
            self.copies.setColumnWidth(1, folder_width)
            self.copies.setColumnWidth(2, width - filename_width - folder_width)
            self.copy_columns_initialized = True
            self.copies.columns_initialized = True

    def current_group(self) -> DuplicateGroup | None:
        index = self.group_list.currentRow()
        return self.groups[index] if 0 <= index < len(self.groups) else None

    def choose_folder(self) -> None:
        selected = QFileDialog.getExistingDirectory(self, "Select media folder", self.folder.text())
        if selected:
            self.folder.setText(selected)
            self.settings.setValue("folder", selected)

    def start_scan(self) -> None:
        root = Path(self.folder.text().strip())
        if not self.folder.text().strip() or not root.is_dir():
            QMessageBox.warning(self, "Select a folder", "Choose an existing folder first.")
            return
        if self.groups and QMessageBox.question(
            self, "Start a new scan?", "This replaces the current results and unconfirmed choices. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        self.groups.clear()
        self.choices.clear()
        self.reviewed.clear()
        self.opened_groups.clear()
        self.removed_count = 0
        self.group_list.clear()
        self.show_group(-1)
        self.summary.setText("Scanning media in the selected folder and its subfolders…")
        self.settings.setValue("folder", str(root))
        worker = ScanThread(root, self)
        worker.completed.connect(self.scan_completed)
        worker.cancelled.connect(lambda: self.status.setText("Scan cancelled. No files were changed."))
        self.start_worker(worker)

    def start_worker(self, worker: ScanThread | CleanupThread | BulkCleanupThread) -> None:
        self.worker = worker
        self.busy = True
        worker.progress.connect(self.report_progress)
        worker.failed.connect(self.operation_failed)
        worker.finished.connect(self.worker_finished)
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)
        self.update_controls()
        worker.start()

    def worker_finished(self) -> None:
        worker = self.worker
        self.worker = None
        self.busy = False
        if worker is not None:
            worker.deleteLater()
        self.progress.setVisible(False)
        self.update_controls()
        if not self.groups:
            self.summary.setText("No duplicate groups to review.")
        if self.close_after_scan:
            self.close()

    def cancel_scan(self) -> None:
        if isinstance(self.worker, ScanThread):
            self.worker.cancel.set()
            self.cancel.setEnabled(False)
            self.status.setText("Cancelling scan…")

    def report_progress(self, message: str, done: int, total: int) -> None:
        self.status.setText(f"{message} · {done:,}" + (f" / {total:,}" if total else " files found"))
        self.progress.setRange(0, total if total else 0)
        if total:
            self.progress.setValue(done)

    def operation_failed(self, message: str) -> None:
        self.status.setText("Operation failed. See error details.")
        QMessageBox.critical(self, "Operation failed", message)

    def scan_completed(self, result: ScanResult) -> None:
        self.groups = result.groups
        self.opened_groups.clear()
        for group in self.groups:
            self.choices[group.digest] = {media.path for media in group.files}
            self.group_list.addItem(self.group_text(group))
        extra_bytes = sum(group.size * (len(group.files) - 1) for group in self.groups)
        self.summary.setText(
            f"{result.media_count:,} media files • {len(self.groups):,} duplicate groups • "
            f"Up to {format_size(extra_bytes)} in redundant copies"
        )
        self.status.setText(
            "Scan complete. Picture-folder defaults apply only when you open a group. "
            "Unopened groups keep all copies; nothing is recycled without confirmation."
        )
        if self.groups:
            self.group_list.setCurrentRow(0)
        else:
            self.preview.show_image(None, "No exact duplicates found.")
        if result.errors:
            self.show_details("Some files could not be scanned", result.errors)

    def group_text(self, group: DuplicateGroup) -> str:
        unchecked = sum(
            media.path not in self.choices.get(group.digest, set()) for media in group.files
        )
        marker = "● " if unchecked else "✓ " if group.digest in self.reviewed else ""
        text = f"{marker}{group.files[0].path.name}\n{len(group.files)} copies · {format_size(group.size)} each"
        if unchecked:
            text += f"\nReady to recycle: {unchecked} unchecked"
        return text

    def show_group(self, index: int) -> None:
        self.preview_token += 1
        self.preview_pool.clear()
        self.copies.blockSignals(True)
        self.copies.clear()
        group = self.current_group()
        if group is None:
            self.group_title.setText("No group selected")
            self.preview.show_image(None, "Select a folder, then scan to find duplicate media.")
            self.preview_path.setText("Image preview / static video thumbnail")
        else:
            self.group_title.setText(f"Group {index + 1} of {len(self.groups)} · {len(group.files)} identical copies")
            if group.digest not in self.opened_groups:
                self.choices[group.digest] = default_kept_paths(group)
                self.opened_groups.add(group.digest)
                self.group_list.item(index).setText(self.group_text(group))
            kept = self.choices[group.digest]
            for media in group.files:
                item = QTreeWidgetItem([media.path.name, str(media.path.parent), format_size(media.size)])
                item.setData(0, Qt.ItemDataRole.UserRole, str(media.path))
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(0, Qt.CheckState.Checked if media.path in kept else Qt.CheckState.Unchecked)
                item.setToolTip(0, str(media.path))
                item.setToolTip(1, str(media.path.parent))
                self.copies.addTopLevelItem(item)
        self.copies.blockSignals(False)
        if group is not None:
            self.copies.setCurrentItem(self.copies.topLevelItem(0))
        self.update_controls()

    def choice_changed(self, item: QTreeWidgetItem, column: int) -> None:
        if column != 0:
            return
        group = self.current_group()
        if group is None:
            return
        kept = {
            Path(self.copies.topLevelItem(i).data(0, Qt.ItemDataRole.UserRole))
            for i in range(self.copies.topLevelItemCount())
            if self.copies.topLevelItem(i).checkState(0) == Qt.CheckState.Checked
        }
        if not kept:
            self.copies.blockSignals(True)
            item.setCheckState(0, Qt.CheckState.Checked)
            self.copies.blockSignals(False)
            self.status.setText("At least one copy must be kept. The last copy cannot be unchecked.")
            return
        self.choices[group.digest] = kept
        self.reviewed.discard(group.digest)
        self.group_list.currentItem().setText(self.group_text(group))
        self.update_controls()

    def copy_selected(self, current: QTreeWidgetItem | None, _previous: QTreeWidgetItem | None) -> None:
        if current is None:
            return
        path = Path(current.data(0, Qt.ItemDataRole.UserRole))
        self.preview_token += 1
        self.preview_pool.clear()
        self.preview.show_image(None, "Loading preview…")
        self.preview_path.setText(str(path))
        task = PreviewTask(self.preview_token, path)
        task.signals.ready.connect(self.preview_ready)
        self.preview_pool.start(task)
        self.update_controls()

    def preview_ready(self, token: int, image: QImage | None, message: str) -> None:
        if token == self.preview_token:
            self.preview.show_image(image, message)

    def navigate(self, offset: int) -> None:
        row = self.group_list.currentRow() + offset
        if 0 <= row < len(self.groups):
            self.group_list.setCurrentRow(row)

    def mark_keep_all(self) -> None:
        group = self.current_group()
        if group is None:
            return
        self.choices[group.digest] = {media.path for media in group.files}
        self.reviewed.add(group.digest)
        self.group_list.currentItem().setText(self.group_text(group))
        self.show_group(self.group_list.currentRow())
        self.status.setText("Group reviewed: all copies kept.")
        self.navigate(1)

    def start_cleanup(self) -> None:
        group = self.current_group()
        if group is None:
            return
        kept = self.choices[group.digest].copy()
        unwanted = [media.path for media in group.files if media.path not in kept]
        if not unwanted:
            return
        message = QMessageBox(self)
        message.setWindowTitle("Confirm Recycle Bin cleanup")
        message.setIcon(QMessageBox.Icon.Warning)
        message.setText(f"Move {len(unwanted)} unchecked copies to the Recycle Bin?")
        message.setInformativeText(
            f"{len(kept)} checked copies will be kept.\n"
            f"Redundant copies: {format_size(group.size * len(unwanted))}.\n"
            "All files will be checked again before cleanup. No permanent deletion is used."
        )
        message.setDetailedText("KEEP:\n" + "\n".join(str(path) for path in sorted(kept)) +
                                "\n\nRECYCLE:\n" + "\n".join(str(path) for path in unwanted))
        message.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        message.setDefaultButton(QMessageBox.StandardButton.Cancel)
        add_recycle_file_list(message, unwanted)
        if message.exec() != QMessageBox.StandardButton.Yes:
            return
        worker = CleanupThread(group, kept, self)
        worker.completed.connect(self.cleanup_completed)
        self.start_worker(worker)

    def start_bulk_cleanup(self) -> None:
        if self.busy:
            return
        selections = [
            (group, self.choices[group.digest].copy())
            for group in self.groups
            if any(media.path not in self.choices[group.digest] for media in group.files)
        ]
        if not selections:
            return
        unwanted = [
            media for group, kept in selections for media in group.files if media.path not in kept
        ]
        kept_paths = sorted(path for group in self.groups for path in self.choices[group.digest])
        message = QMessageBox(self)
        message.setWindowTitle("Confirm cleanup across all groups")
        message.setIcon(QMessageBox.Icon.Warning)
        message.setText(
            f"Move {len(unwanted)} unchecked copies across {len(selections)} groups to the Recycle Bin?"
        )
        message.setInformativeText(
            f"All {len(kept_paths)} checked copies in the list will be kept.\n"
            f"Redundant copies: {format_size(sum(media.size for media in unwanted))}.\n"
            "Each group will be checked again before cleanup. Cleanup stops on the first error. "
            "No permanent deletion is used."
        )
        message.setDetailedText("KEEP:\n" + "\n".join(str(path) for path in kept_paths) +
                                "\n\nRECYCLE:\n" + "\n".join(str(media.path) for media in unwanted))
        message.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        message.setDefaultButton(QMessageBox.StandardButton.Cancel)
        add_recycle_file_list(message, [media.path for media in unwanted])
        if message.exec() != QMessageBox.StandardButton.Yes:
            return
        worker = BulkCleanupThread(selections, self)
        worker.completed.connect(self.bulk_cleanup_completed)
        self.start_worker(worker)

    def bulk_cleanup_completed(self, results: list[tuple[str, CleanupResult]]) -> None:
        by_digest = dict(results)
        errors: list[str] = []
        removed = 0
        for index, group in enumerate(self.groups):
            result = by_digest.get(group.digest)
            if result is None:
                continue
            remaining = tuple(media for media in group.files if media.path not in result.removed)
            updated = DuplicateGroup(group.digest, remaining)
            self.groups[index] = updated
            self.choices[group.digest] &= {media.path for media in remaining}
            if result.errors:
                self.reviewed.discard(group.digest)
            else:
                self.reviewed.add(group.digest)
            self.group_list.item(index).setText(self.group_text(updated))
            removed += len(result.removed)
            errors.extend(result.errors)
        self.removed_count += removed
        self.show_group(self.group_list.currentRow())
        self.status.setText(f"{removed} copies moved to Recycle Bin across {len(results)} groups.")
        self.summary.setText(f"{len(self.groups)} groups • {len(self.reviewed)} reviewed • {self.removed_count} copies recycled")
        if errors:
            self.show_details("Cleanup stopped safely", errors)

    def cleanup_completed(self, result: CleanupResult) -> None:
        group = self.current_group()
        if group is None:
            return
        index = self.group_list.currentRow()
        remaining = tuple(media for media in group.files if media.path not in result.removed)
        self.removed_count += len(result.removed)
        updated = DuplicateGroup(group.digest, remaining)
        self.groups[index] = updated
        self.choices[group.digest] &= {media.path for media in remaining}
        if not result.errors:
            self.reviewed.add(group.digest)
        self.group_list.currentItem().setText(self.group_text(updated))
        self.show_group(index)
        self.status.setText(f"{len(result.removed)} copies moved to Recycle Bin. {len(remaining)} copies remain.")
        self.summary.setText(f"{len(self.groups)} groups • {len(self.reviewed)} reviewed • {self.removed_count} copies recycled")
        if result.errors:
            self.show_details("Cleanup stopped safely", result.errors)
        else:
            self.navigate(1)

    def show_details(self, title: str, errors: list[str]) -> None:
        message = QMessageBox(self)
        message.setWindowTitle(title)
        message.setIcon(QMessageBox.Icon.Warning)
        message.setText(f"{len(errors)} issue(s). Open details for the affected paths.")
        message.setDetailedText("\n".join(errors))
        message.exec()

    def open_selected_folder(self) -> None:
        item = self.copies.currentItem()
        if item is not None:
            path = Path(item.data(0, Qt.ItemDataRole.UserRole))
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent))):
                QMessageBox.warning(self, "Could not open folder", str(path.parent))

    def update_controls(self) -> None:
        group = self.current_group()
        enabled = not self.busy
        for widget in (self.folder, self.browse, self.scan, self.group_list, self.copies):
            widget.setEnabled(enabled)
        self.cancel.setVisible(self.busy and isinstance(self.worker, ScanThread))
        self.cancel.setEnabled(self.busy and isinstance(self.worker, ScanThread) and not self.worker.cancel.is_set())
        self.previous.setEnabled(enabled and self.group_list.currentRow() > 0)
        self.next.setEnabled(enabled and 0 <= self.group_list.currentRow() < len(self.groups) - 1)
        self.keep_all.setEnabled(enabled and group is not None)
        self.open_folder.setEnabled(enabled and self.copies.currentItem() is not None)
        count = len(self.choices.get(group.digest, set())) if group else 0
        unwanted = len(group.files) - count if group else 0
        self.cleanup.setEnabled(enabled and count > 0 and unwanted > 0)
        total_unwanted = sum(
            media.path not in self.choices.get(item.digest, set())
            for item in self.groups for media in item.files
        )
        self.cleanup_all.setEnabled(enabled and total_unwanted > 0)
        self.selection_info.setText(
            f"This group: keep {count} • Recycle {unwanted} ({format_size(group.size * unwanted)})"
            f" · Whole list: {total_unwanted} unchecked copies"
            if group else "Common picture-folder copies are unchecked by default. At least one copy must remain."
        )

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.busy:
            if isinstance(self.worker, ScanThread):
                self.close_after_scan = True
                self.cancel_scan()
            else:
                QMessageBox.information(self, "Cleanup in progress", "Wait for the Recycle Bin operation to finish before closing.")
            event.ignore()
            return
        self.settings.setValue("geometry", self.saveGeometry())
        self.preview_token += 1
        self.preview_pool.clear()
        event.accept()


STYLE = """
QWidget { background: #182231; color: #d7e2f2; font-family: 'Segoe UI'; font-size: 13px; }
QLineEdit, QListWidget, QTreeWidget { background: #111a27; border: 1px solid #35465c; border-radius: 7px; padding: 7px; }
QPushButton { background: #293b52; border: 1px solid #405873; border-radius: 7px; padding: 9px 14px; }
QPushButton:hover { background: #354d69; }
QPushButton:disabled { color: #69798b; background: #202d3d; border-color: #2b3b4f; }
QPushButton#primary { background: #2769c7; border-color: #468cec; color: white; }
QPushButton#danger { background: #8c3540; border-color: #b34d5b; color: white; }
QPushButton#danger:disabled { background: #332c36; color: #7e737f; border-color: #51404b; }
QListWidget::item { padding: 10px; border-bottom: 1px solid #25364a; }
QListWidget::item:selected, QTreeWidget::item:selected { background: #284b77; }
QTreeWidget::item { padding: 6px; }
QHeaderView::section { background: #26374d; padding: 8px; border: none; }
QSplitter::handle { background: #35465c; }
QProgressBar { border: 1px solid #35465c; border-radius: 5px; text-align: center; }
QProgressBar::chunk { background: #468cec; }
QToolTip { background: #26374d; color: white; border: 1px solid #468cec; }
"""


def main() -> None:
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("PicDedup.Desktop.1")
    register_heif_opener()
    app = QApplication(sys.argv)
    app.setApplicationName("PicDedup")
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())