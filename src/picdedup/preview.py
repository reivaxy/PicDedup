"""Generate bounded, static previews off the GUI thread."""

from pathlib import Path

from PIL import Image, ImageOps
from PySide6.QtCore import QObject, QRunnable, Qt, Signal
from PySide6.QtGui import QImage, QImageReader

from .core import VIDEO_EXTENSIONS


class PreviewSignals(QObject):
    ready = Signal(int, object, str)


class PreviewTask(QRunnable):
    def __init__(self, token: int, path: Path):
        super().__init__()
        self.token = token
        self.path = path
        self.signals = PreviewSignals()

    def run(self) -> None:
        try:
            image = video_thumbnail(self.path) if self.path.suffix.lower() in VIDEO_EXTENSIONS else image_thumbnail(self.path)
            self.signals.ready.emit(self.token, image, "")
        except Exception as error:
            self.signals.ready.emit(self.token, None, f"Preview unavailable\n{error}")


def image_thumbnail(path: Path) -> QImage:
    try:
        with Image.open(path) as source:
            source.thumbnail((2000, 2000))
            image = ImageOps.exif_transpose(source).convert("RGBA")
            raw = image.tobytes()
            return QImage(raw, image.width, image.height, image.width * 4, QImage.Format.Format_RGBA8888).copy()
    except Exception:
        reader = QImageReader(str(path))
        reader.setAutoTransform(True)
        size = reader.size()
        if size.isValid():
            size.scale(2000, 2000, Qt.AspectRatioMode.KeepAspectRatio)
            reader.setScaledSize(size)
        image = reader.read()
        if image.isNull():
            raise OSError(reader.errorString())
        return image


def video_thumbnail(path: Path) -> QImage:
    import cv2

    capture = cv2.VideoCapture(str(path))
    try:
        if not capture.isOpened():
            raise OSError("This video format or codec is not supported.")
        frames = capture.get(cv2.CAP_PROP_FRAME_COUNT)
        if frames > 1:
            capture.set(cv2.CAP_PROP_POS_FRAMES, min(int(frames * 0.1), 100))
        ok, frame = capture.read()
        if not ok:
            capture.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ok, frame = capture.read()
        if not ok:
            raise OSError("Could not decode a video frame.")
        height, width = frame.shape[:2]
        ratio = min(1, 2000 / max(height, width))
        if ratio < 1:
            frame = cv2.resize(frame, (max(1, int(width * ratio)), max(1, int(height * ratio))))
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        height, width = rgb.shape[:2]
        return QImage(rgb.data, width, height, rgb.strides[0], QImage.Format.Format_RGB888).copy()
    finally:
        capture.release()