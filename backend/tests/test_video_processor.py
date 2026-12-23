"""Tests for frame extraction and FPS decimation."""

from __future__ import annotations

import asyncio
import io
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

import cv2
import numpy as np
import pytest

from app.core import security
from app.services import cache_manager
from app.services.cache_manager import CacheManager
from app.services.exporters import find_ffmpeg
from app.services.video_processor import VideoProcessor


def make_video(path: Path, frames: int, fps: float, size=(64, 48)) -> Path:
    """Write a short synthetic clip for the extractor to consume."""
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, size)
    if not writer.isOpened():
        pytest.skip("This OpenCV build cannot write MP4 files")
    for index in range(frames):
        frame = np.full((size[1], size[0], 3), index % 256, dtype=np.uint8)
        writer.write(frame)
    writer.release()
    return path


class TestExtractFrames:
    def test_extracts_every_frame_below_the_fps_limit(self, tmp_path):
        source = make_video(tmp_path / "clip.mp4", frames=20, fps=24)

        count, effective_fps, stride = VideoProcessor.extract_frames(str(source), "video_1", fps_limit=30)

        assert (count, stride) == (20, 1)
        assert effective_fps == pytest.approx(24, abs=0.5)

    def test_decimates_above_the_fps_limit(self, tmp_path):
        source = make_video(tmp_path / "fast.mp4", frames=60, fps=60)

        count, effective_fps, stride = VideoProcessor.extract_frames(str(source), "video_2", fps_limit=30)

        assert (count, stride) == (30, 2)
        assert effective_fps == pytest.approx(30, abs=0.5)

    def test_writes_zero_padded_sequential_filenames(self, tmp_path):
        source = make_video(tmp_path / "names.mp4", frames=12, fps=24)
        VideoProcessor.extract_frames(str(source), "video_3", fps_limit=30)

        files = sorted(p.name for p in CacheManager.get_video_dir("video_3").glob("*.jpg"))
        assert files[0] == "00000.jpg"
        assert files[-1] == "00011.jpg"

    def test_reports_real_progress(self, tmp_path):
        # The UI previously animated its progress bar from Math.random() because
        # the backend published nothing at all.
        source = make_video(tmp_path / "progress.mp4", frames=40, fps=24)
        seen = []

        VideoProcessor.extract_frames(
            str(source), "video_4", fps_limit=30, on_progress=lambda d, t: seen.append((d, t)),
        )

        assert seen, "extract_frames must report progress"
        assert seen[-1][0] == 40
        assert all(done <= total for done, total in seen)

    def test_rejects_an_unopenable_file(self, tmp_path):
        broken = tmp_path / "broken.mp4"
        broken.write_bytes(b"not a video")

        with pytest.raises(RuntimeError):
            VideoProcessor.extract_frames(str(broken), "video_5")


class TestProbe:
    def test_reports_metadata(self, tmp_path):
        source = make_video(tmp_path / "probe.mp4", frames=15, fps=25, size=(80, 60))

        info = VideoProcessor.probe(str(source))

        assert info["width"] == 80
        assert info["height"] == 60
        assert info["fps"] == pytest.approx(25, abs=0.5)


class TestFrameWrites:
    def test_extracts_into_a_non_ascii_data_folder(self, tmp_path, monkeypatch):
        # cv2.imwrite returns False for such paths on Windows without raising.
        data = tmp_path / "H\u01b0ng \u1ea3nh"
        data.mkdir()
        monkeypatch.setattr(cache_manager, "cache_dir", lambda: data)
        source = make_video(tmp_path / "clip.mp4", frames=6, fps=24)

        count, *_ = VideoProcessor.extract_frames(str(source), "video_6", fps_limit=30)

        assert count == 6
        assert len(list((data / "video_6").glob("*.jpg"))) == 6

    def test_a_frame_that_cannot_be_written_is_an_error(self, tmp_path):
        source = make_video(tmp_path / "clip.mp4", frames=6, fps=24)
        # A directory where the frame should go stands in for a full disk.
        (CacheManager.get_video_dir("video_7") / "00000.jpg").mkdir()

        with pytest.raises(RuntimeError, match="disk space"):
            VideoProcessor.extract_frames(str(source), "video_7", fps_limit=30)


class FakeEngine:
    """Stands in for the AI engine while the previous video is still loaded."""

    def __init__(self):
        self.state = SimpleNamespace(is_busy=False)
        self.video_width, self.video_height = 1920, 1080
        self.loaded = []

    def load_video(self, video_id, fps):
        self.loaded.append(video_id)
        raise RuntimeError("No SAM 2 model is active.")


class FakeUpload:
    def __init__(self, path: Path):
        self.filename = path.name
        self._data = io.BytesIO(path.read_bytes())

    async def read(self, size):
        return self._data.read(size)

    async def close(self):
        pass


class TestUpload:
    @pytest.fixture
    def engine(self, monkeypatch):
        fake = FakeEngine()
        module = ModuleType("app.api.websockets")
        module.ai_engine = fake
        monkeypatch.setitem(sys.modules, "app.api.websockets", module)
        # Other tests leave a session token set, and these requests carry none.
        monkeypatch.setattr(security, "_session_token", None)
        return fake

    @pytest.fixture
    def upload(self, tmp_path, engine):
        from app.api.routes import upload_video

        source = make_video(tmp_path / "clip.mp4", frames=4, fps=24)
        request = SimpleNamespace(headers={}, query_params={})
        return lambda: asyncio.run(upload_video(request, FakeUpload(source)))

    def test_reports_how_extracted_frames_map_to_source_frames(self, tmp_path, engine):
        from app.api.routes import upload_video

        source = make_video(tmp_path / "fast.mp4", frames=60, fps=60)
        request = SimpleNamespace(headers={}, query_params={})

        result = asyncio.run(upload_video(request, FakeUpload(source)))

        assert result["source_fps"] == pytest.approx(60, abs=0.5)
        assert result["frame_stride"] == 2
        assert result["fps"] == pytest.approx(30, abs=0.5)
        assert result["frames_count"] == 30

    def test_returns_the_new_videos_size_without_a_model(self, upload):
        result = upload()

        assert (result["width"], result["height"]) == (64, 48)
        assert result["warning"]

    @pytest.mark.parametrize("error", [cv2.error("boom"), OSError("boom")])
    def test_a_failed_extraction_says_so_and_leaves_no_session(self, upload, monkeypatch, error):
        def fail(*_args):
            raise error

        monkeypatch.setattr(VideoProcessor, "extract_frames", fail)

        result = upload()

        assert result["status"] == "error"
        assert "boom" in result["message"]
        assert CacheManager.list_sessions() == []

    def test_uploads_within_one_second_get_distinct_sessions(self, upload, monkeypatch):
        monkeypatch.setattr(time, "time", lambda: 1000.0)

        assert upload()["video_id"] != upload()["video_id"]

    def test_is_refused_if_a_job_started_during_the_import(self, upload, engine, monkeypatch):
        from fastapi import HTTPException

        extract = VideoProcessor.extract_frames

        def extract_while_tracking_starts(*args):
            engine.state.is_busy = True
            return extract(*args)

        monkeypatch.setattr(VideoProcessor, "extract_frames", extract_while_tracking_starts)

        with pytest.raises(HTTPException) as refused:
            upload()

        assert refused.value.status_code == 409
        assert engine.loaded == []
        assert CacheManager.list_sessions() == []


class TestColourMatrix:
    """Most OpenCV builds decode every YUV source with BT.601, shifting BT.709 colours."""

    RED = (200, 40, 40)  # RGB

    @pytest.mark.parametrize(("encoded_with", "tag", "size"), [
        pytest.param("bt709", "bt709", "640x360", id="tagged-709"),
        pytest.param("bt601", "smpte170m", "1280x720", id="tagged-601"),
        pytest.param("bt709", "unknown", "1280x720", id="untagged-hd-is-709"),
        pytest.param("bt601", "unknown", "640x360", id="untagged-sd-is-601"),
    ])
    def test_extracted_colours_match_the_source(self, tmp_path, encoded_with, tag, size):
        ffmpeg = find_ffmpeg()
        if ffmpeg is None:
            pytest.skip("No FFmpeg to build the clip with")
        source = tmp_path / "colour.mp4"
        subprocess.run([
            ffmpeg, "-v", "error", "-f", "lavfi",
            "-i", f"color=c=0x{bytes(self.RED).hex()}:s={size}:r=24,format=rgb24", "-frames:v", "2",
            "-vf", f"scale=out_color_matrix={encoded_with}:out_range=tv,format=yuv420p,setparams=colorspace={tag}",
            "-c:v", "libx264", "-qp", "0", str(source),
        ], check=True)

        VideoProcessor.extract_frames(str(source), "video_8")

        frame = cv2.imread(str(CacheManager.get_frame_path("video_8", 0)))
        assert frame[10, 10][::-1].tolist() == pytest.approx(self.RED, abs=4)

    def test_an_rgb_source_is_left_alone(self, tmp_path):
        ffmpeg = find_ffmpeg()
        if ffmpeg is None:
            pytest.skip("No FFmpeg to build the clip with")
        source = tmp_path / "screen.mkv"
        subprocess.run([
            ffmpeg, "-v", "error", "-f", "lavfi",
            "-i", f"color=c=0x{bytes(self.RED).hex()}:s=1280x720:r=24,format=rgb24", "-frames:v", "2",
            "-c:v", "ffv1", "-pix_fmt", "bgr0", str(source),
        ], check=True)

        VideoProcessor.extract_frames(str(source), "video_9")

        frame = cv2.imread(str(CacheManager.get_frame_path("video_9", 0)))
        assert frame[10, 10][::-1].tolist() == pytest.approx(self.RED, abs=4)
