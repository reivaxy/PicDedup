"""Filesystem operations independent of the GUI; no permanent-delete fallback."""

from __future__ import annotations

import hashlib
import os
import stat
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event

IMAGE_EXTENSIONS = frozenset(
    ".jpg .jpeg .jpe .png .gif .bmp .tif .tiff .webp .heic .heif .avif .ico".split()
)
VIDEO_EXTENSIONS = frozenset(
    ".mp4 .m4v .mov .avi .mkv .wmv .webm .mpg .mpeg .mpe .3gp .3g2 .mts .m2ts .ts .vob .ogv .flv".split()
)
MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS
CHUNK_SIZE = 1024 * 1024
Progress = Callable[[str, int, int], None]


class ScanCancelled(Exception):
    """The user cancelled the scan."""


@dataclass(frozen=True)
class MediaFile:
    path: Path
    size: int
    mtime_ns: int
    device: int
    inode: int

    @classmethod
    def read(cls, path: Path) -> MediaFile:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or path.is_symlink():
            raise OSError(f"Not a regular file: {path}")
        return cls(path, info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino)

    def unchanged(self) -> bool:
        try:
            return self == self.read(self.path)
        except OSError:
            return False


@dataclass(frozen=True)
class DuplicateGroup:
    digest: str
    files: tuple[MediaFile, ...]

    @property
    def size(self) -> int:
        return self.files[0].size


@dataclass
class ScanResult:
    groups: list[DuplicateGroup] = field(default_factory=list)
    media_count: int = 0
    errors: list[str] = field(default_factory=list)


@dataclass
class CleanupResult:
    removed: list[Path] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _check_cancel(cancel: Event) -> None:
    if cancel.is_set():
        raise ScanCancelled


def file_digest(media: MediaFile, cancel: Event | None = None) -> str:
    """Hash with pre/post snapshot checks to reject files modified during reading."""
    cancel = cancel if cancel is not None else Event()
    _check_cancel(cancel)
    if not media.unchanged():
        raise OSError(f"File changed since scanning: {media.path}")
    digest = hashlib.sha256()
    with media.path.open("rb") as stream:
        while True:
            _check_cancel(cancel)
            chunk = stream.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    if not media.unchanged():
        raise OSError(f"File changed while reading: {media.path}")
    return digest.hexdigest()


def scan_folder(root: Path, cancel: Event, progress: Progress) -> ScanResult:
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Please select a folder.")
    result = ScanResult()
    by_size: dict[int, list[MediaFile]] = defaultdict(list)
    identities: set[tuple[int, int]] = set()

    def walk_error(error: OSError) -> None:
        result.errors.append(str(error))

    for directory, folders, filenames in os.walk(root, followlinks=False, onerror=walk_error):
        _check_cancel(cancel)
        # Junctions, symlinks and cloud placeholders can lead outside the selected tree.
        safe_folders = []
        for folder in folders:
            try:
                info = (Path(directory) / folder).lstat()
                if not (getattr(info, "st_file_attributes", 0) & 0x400) and not stat.S_ISLNK(info.st_mode):
                    safe_folders.append(folder)
            except OSError as error:
                result.errors.append(str(error))
        folders[:] = safe_folders
        for filename in filenames:
            _check_cancel(cancel)
            path = Path(directory) / filename
            if path.suffix.lower() not in MEDIA_EXTENSIONS:
                continue
            try:
                info = path.lstat()
                if getattr(info, "st_file_attributes", 0) & 0x400 or path.is_symlink():
                    continue
                media = MediaFile.read(path)
                identity = (media.device, media.inode)
                # Hard links are one physical file, not redundant copies.
                if media.inode and identity in identities:
                    continue
                identities.add(identity)
                by_size[media.size].append(media)
                result.media_count += 1
                progress("Discovering media", result.media_count, 0)
            except OSError as error:
                result.errors.append(f"{path}: {error}")
    candidates = [media for files in by_size.values() if len(files) > 1 for media in files]
    by_digest: dict[tuple[int, str], list[MediaFile]] = defaultdict(list)
    for index, media in enumerate(candidates, 1):
        _check_cancel(cancel)
        progress(f"Hashing {media.path.name}", index - 1, len(candidates))
        try:
            by_digest[(media.size, file_digest(media, cancel))].append(media)
        except OSError as error:
            result.errors.append(str(error))
        progress("Checking exact duplicates", index, len(candidates))
    _check_cancel(cancel)
    result.groups = [
        DuplicateGroup(digest, tuple(sorted(files, key=lambda item: str(item.path).casefold())))
        for (_, digest), files in by_digest.items()
        if len(files) > 1
    ]
    result.groups.sort(key=lambda group: (-group.size, str(group.files[0].path).casefold()))
    return result


def recycle_group(
    group: DuplicateGroup,
    kept_paths: set[Path],
    trash: Callable[[str], None] | None = None,
    progress: Progress | None = None,
) -> CleanupResult:
    """Verify every copy before recycling; abort the entire group on preflight failure."""
    if not kept_paths or not kept_paths <= {media.path for media in group.files}:
        raise ValueError("Select at least one existing copy to keep.")
    if trash is None:
        from send2trash import send2trash

        trash = send2trash
    result = CleanupResult()
    kept = [media for media in group.files if media.path in kept_paths]
    unwanted = [media for media in group.files if media.path not in kept_paths]
    if not unwanted:
        return result
    try:
        for index, media in enumerate(group.files):
            if progress:
                progress("Rechecking media before cleanup", index, len(group.files))
            if file_digest(media) != group.digest:
                raise OSError(f"Contents changed since scanning: {media.path}")
    except OSError as error:
        result.errors.append(f"Nothing recycled: {error}")
        return result
    for index, media in enumerate(unwanted):
        if progress:
            progress("Moving unwanted copies to Recycle Bin", index, len(unwanted))
        try:
            # Revalidate a retained copy immediately before each destructive operation.
            if file_digest(kept[0]) != group.digest:
                raise OSError(f"Kept copy changed: {kept[0].path}")
            if file_digest(media) != group.digest:
                raise OSError(f"Unwanted copy changed: {media.path}")
            trash(str(media.path))
            result.removed.append(media.path)
        except Exception as error:
            result.errors.append(f"Stopped cleanup at {media.path}: {error}")
            break
    return result