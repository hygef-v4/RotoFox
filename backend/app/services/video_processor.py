"""Video Processing Utilities.

Decodes a source video into a directory of JPEG frames for SAM 2, optionally
downsampling the frame rate to keep memory use bounded.

Extraction reports real progress through an optional callback. The frontend
previously animated a progress bar from random numbers because the backend
offered nothing to display; that guess was wildly wrong for both very short
and very long clips.
"""

from __future__ import annotations

import gc
import logging
import re
import subprocess
import sys
from collections.abc import Callable

import cv2
import numpy as np

from app.services.cache_manager import CacheManager
from app.services.exporters import find_ffmpeg

logger = logging.getLogger(__name__)

# 95 is visually lossless but ~35% larger and slower to write than 90. SAM 2
# rescales its input to 1024px anyway, so the extra fidelity is not used.
JPEG_QUALITY = 90

ProgressCallback = Callable[[int, int], None]


def _rgb_to_ycc(kr: float, kb: float) -> np.ndarray:
    """RGB to Y, Cb, Cr for the given luma weights."""
    luma = np.array([kr, 1 - kr - kb, kb])
    return np.array([
        luma,
        (np.array([0, 0, 1]) - luma) / (2 * (1 - kb)),
        (np.array([1, 0, 0]) - luma) / (2 * (1 - kr)),
    ])


# Undo a BT.601 decode, redo it as BT.709. Range scaling cancels out, so one 3x3
# matrix serves limited and full range. Reversed on both axes for BGR frames.
_BT601_AS_BT709 = (
    np.linalg.inv(_rgb_to_ycc(0.2126, 0.0722)) @ _rgb_to_ycc(0.299, 0.114)
)[::-1, ::-1]

# Measured: 4.10 to 5.0 decode every YUV source as BT.601; 5.1 follows the file's tag.
_OPENCV_FOLLOWS_TAG = tuple(int(part) for part in cv2.__version__.split(".")[:2]) >= (5, 1)

_OTHER_MATRICES = frozenset(
    {"smpte170m", "bt470bg", "fcc", "smpte240m", "bt2020nc", "bt2020c", "ycgco", "gbr", "ictcp"}
)


def _decodes_bt709_as_bt601(video_path: str, width: int, height: int) -> bool:
    """True when OpenCV's frames from this source need the BT.709 correction.

    A tagged matrix is obeyed. An untagged YUV source follows the usual player
    rule: BT.709 when HD (1280 wide or 720 on the short side), else BT.601.
    """
    ffmpeg = find_ffmpeg()
    if ffmpeg is None:
        logger.warning("No FFmpeg to read the colour matrix; keeping OpenCV's colours")
        return False
    try:
        # No ffprobe ships with the app; "-i" alone prints the stream and exits.
        probe = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", video_path],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not read the colour matrix: %s", exc)
        return False

    # e.g. "Video: h264 (High) (avc1 / 0x31637661), yuv420p(tv, bt709, progressive), ..."
    stream = re.search(
        r"Stream #.*?Video: [^,]+, (\w+)(?:\(([^)]*)\))?",
        probe.stderr.decode("utf-8", "replace"),
    )
    if not stream or not stream[1].startswith(("yuv", "uyvy", "nv", "p0", "p2", "p4")):
        return False

    for qualifier in (stream[2] or "").split(","):
        matrix = qualifier.strip().split("/")[0]  # "matrix/primaries/transfer" when they differ
        if matrix == "bt709":
            return not _OPENCV_FOLLOWS_TAG
        if matrix in _OTHER_MATRICES:
            return False
    return max(width, height) >= 1280 or min(width, height) >= 720


class VideoProcessor:
    """Raw video file operations and frame extraction."""

    @staticmethod
    def probe(video_path: str) -> dict:
        """Read basic metadata without decoding the whole file.

        Args:
            video_path: Path to the source video.

        Returns:
            Dict with ``fps``, ``frame_count``, ``width`` and ``height``.

        Raises:
            RuntimeError: If OpenCV cannot open the file.
        """
        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            raise RuntimeError(f"Failed to open video: {video_path}")
        try:
            fps = cap.get(cv2.CAP_PROP_FPS)
            return {
                "fps": fps if fps and fps > 0 else 25.0,
                "frame_count": int(cap.get(cv2.CAP_PROP_FRAME_COUNT)),
                "width": int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)),
                "height": int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)),
            }
        finally:
            cap.release()

    @staticmethod
    def extract_frames(
        video_path: str,
        video_id: str,
        fps_limit: int = 30,
        on_progress: ProgressCallback | None = None,
    ) -> tuple[int, float, int]:
        """Extract frames to the session cache as JPEGs.

        Args:
            video_path: Path to the source video file.
            video_id: Session identifier.
            fps_limit: Target maximum frame rate; higher-rate sources are
                decimated by an integer stride. Pass 0 to disable.
            on_progress: Optional ``(frames_written, frames_expected)`` callback,
                invoked roughly 100 times over the whole extraction. Called from
                this worker thread, so implementations must be thread-safe.

        Returns:
            ``(frame_count, effective_fps, frame_stride)``, where extracted
            frame ``i`` is source frame ``i * frame_stride``.

        Raises:
            RuntimeError: If OpenCV cannot open the video, it contains no
                decodable frames, or a frame cannot be saved.
        """
        video_dir = CacheManager.get_video_dir(video_id)

        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            raise RuntimeError(f"Failed to open video: {video_path}")

        try:
            source_fps = cap.get(cv2.CAP_PROP_FPS)
            if not source_fps or source_fps <= 0:
                source_fps = 25.0
                logger.warning("Video reports no FPS metadata; assuming 25.0")

            total_source_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))

            frame_interval = 1
            if fps_limit and source_fps > fps_limit:
                frame_interval = max(1, int(round(source_fps / fps_limit)))
            effective_fps = source_fps / frame_interval

            expected = (
                max(1, total_source_frames // frame_interval)
                if total_source_frames > 0
                else 0
            )

            logger.info(
                "Extracting frames from %s (source %.2f fps, %d frames, "
                "stride %d, effective %.2f fps)",
                video_path, source_fps, total_source_frames, frame_interval, effective_fps,
            )

            fix_colour = _decodes_bt709_as_bt601(
                video_path,
                int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)),
                int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)),
            )

            encode_params = [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY]
            frame_count = 0
            source_frame_idx = 0
            # Report at most ~100 times regardless of clip length.
            report_every = max(1, expected // 100) if expected else 30

            while True:
                ret, frame = cap.read()
                if not ret:
                    break

                if source_frame_idx % frame_interval == 0:
                    frame_path = video_dir / f"{frame_count:05d}.jpg"
                    if fix_colour:
                        frame = cv2.transform(frame, _BT601_AS_BT709)
                    # Not cv2.imwrite: on Windows it cannot open non-ASCII paths,
                    # and it reports every failure only by returning False.
                    ok, encoded = cv2.imencode(".jpg", frame, encode_params)
                    if not ok:
                        raise RuntimeError(f"Could not encode frame {frame_count} as JPEG.")
                    try:
                        frame_path.write_bytes(encoded)
                    except OSError as exc:
                        raise RuntimeError(
                            f"Could not write frame {frame_count} to {video_dir}: "
                            f"{exc.strerror or exc}. Check free disk space and folder permissions."
                        ) from exc
                    frame_count += 1

                    if on_progress and frame_count % report_every == 0:
                        on_progress(frame_count, expected or frame_count)

                source_frame_idx += 1

            if frame_count == 0:
                raise RuntimeError(
                    "No frames could be decoded from this video. The file may be "
                    "corrupt or use a codec OpenCV does not support."
                )

            if on_progress:
                on_progress(frame_count, frame_count)

            logger.info(
                "Extracted %d frames to %s (effective %.2f fps)",
                frame_count, video_dir, effective_fps,
            )
            return frame_count, effective_fps, frame_interval
        finally:
            cap.release()
            del cap
            gc.collect()
