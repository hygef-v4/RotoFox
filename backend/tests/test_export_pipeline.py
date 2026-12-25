"""Regression tests for the export pipeline.

Every case here corresponds to a bug that shipped. None of them raised an
exception in production — they produced wrong output silently, which is exactly
the class of defect that needs a test rather than a code review.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import types
from pathlib import Path

import cv2
import numpy as np
import pytest
import torch

from app.services import ai_engine, cache_manager
from app.services.ai_engine import AIEngine
from app.services.cache_manager import CacheManager
from app.services.exporters import ExportWriterError, FFmpegWriter, PngSequenceWriter
from app.services.matting_engine import MattingEngine


@pytest.fixture
def matte() -> np.ndarray:
    """A 64x64 binary matte with a solid 32x32 subject in the top-left."""
    data = np.zeros((64, 64), dtype=np.uint8)
    data[:32, :32] = 255
    return data


@pytest.fixture
def frame() -> np.ndarray:
    """A 64x64 mid-grey BGR frame."""
    return np.full((64, 64, 3), 128, dtype=np.uint8)


class TestLumaMatte:
    """The exported luma matte must be fully opaque white, not a grey tint."""

    def test_foreground_is_pure_white(self, frame, matte):
        # The overlay written for the UI uses alpha 150 so the user can see the
        # video through it. Reusing that value for the export produced a matte at
        # 150/255, and a subject that composited at 59% opacity in an NLE.
        out_frame, out_alpha = AIEngine._composite(frame, matte, "alpha", np.array([0, 255, 0]))

        assert out_frame[10, 10].tolist() == [255, 255, 255], (
            "Luma matte foreground must be 255, not the overlay's display alpha"
        )
        assert out_alpha[10, 10] == 255

    def test_background_is_pure_black(self, frame, matte):
        out_frame, _ = AIEngine._composite(frame, matte, "alpha", np.array([0, 255, 0]))
        assert out_frame[50, 50].tolist() == [0, 0, 0]

    def test_matte_is_three_channel(self, frame, matte):
        out_frame, _ = AIEngine._composite(frame, matte, "alpha", np.array([0, 255, 0]))
        assert out_frame.shape == (64, 64, 3)


class TestSolidComposite:
    def test_background_replaced_with_key_colour(self, frame, matte):
        green = np.array([0, 255, 0], dtype=np.uint8)
        out_frame, _ = AIEngine._composite(frame, matte, "solid", green)
        assert out_frame[50, 50].tolist() == [0, 255, 0]

    def test_foreground_preserved(self, frame, matte):
        green = np.array([0, 255, 0], dtype=np.uint8)
        out_frame, _ = AIEngine._composite(frame, matte, "solid", green)
        assert out_frame[10, 10].tolist() == [128, 128, 128]


class TestTransparentComposite:
    def test_alpha_plane_is_the_matte(self, frame, matte):
        out_frame, out_alpha = AIEngine._composite(frame, matte, "transparent", np.array([0, 0, 0]))
        assert np.array_equal(out_alpha, matte)
        assert np.array_equal(out_frame, frame)


class TestReadMatte:
    """`_read_matte` must accept every layout the pipeline can produce."""

    def test_single_channel_png_does_not_raise(self, tmp_path: Path):
        # MatAnyone writes 1-channel PNGs. The old exporter fell through to
        # cv2.cvtColor(m, COLOR_BGR2GRAY), which rejects a 2-D array with
        # "Source image must have 3 or 4 channels" — killing every refined
        # export on its first frame.
        path = tmp_path / "00000.png"
        cv2.imwrite(str(path), np.full((32, 32), 200, np.uint8))

        result = AIEngine._read_matte(path, (32, 32))

        assert result is not None
        assert result.ndim == 2
        assert result[0, 0] == 200

    def test_rgba_png_uses_alpha_channel(self, tmp_path: Path):
        path = tmp_path / "00001.png"
        rgba = np.zeros((32, 32, 4), np.uint8)
        rgba[:, :, 3] = 255
        cv2.imwrite(str(path), rgba)

        result = AIEngine._read_matte(path, (32, 32))

        assert result is not None
        assert result[0, 0] == 255

    def test_bgr_png_converts_to_grayscale(self, tmp_path: Path):
        path = tmp_path / "00002.png"
        cv2.imwrite(str(path), np.full((32, 32, 3), 255, np.uint8))

        result = AIEngine._read_matte(path, (32, 32))

        assert result is not None
        assert result.ndim == 2

    def test_downscaled_matte_is_resized_to_the_frame(self, tmp_path: Path):
        # MatAnyone may run at a reduced resolution. The old exporter only
        # resized inside the "user changed the output resolution" branch, so an
        # export at original resolution mixed a small matte with a large frame.
        path = tmp_path / "00003.png"
        cv2.imwrite(str(path), np.full((32, 32), 255, np.uint8))

        result = AIEngine._read_matte(path, (128, 256))

        assert result.shape == (128, 256)

    def test_missing_file_returns_none(self, tmp_path: Path):
        assert AIEngine._read_matte(tmp_path / "nope.png", (16, 16)) is None


# ── End-to-end exports ────────────────────────────────────────────────────
#
# Real ffmpeg, tiny clips. Images go through Python file IO here because
# cv2.imread/imwrite cannot open non-ASCII paths on Windows.

SOURCE_BGR = (40, 40, 200)


def save_png(path: Path, image: np.ndarray, ext: str = ".png") -> None:
    path.write_bytes(cv2.imencode(ext, image)[1].tobytes())


def load_png(path: Path) -> np.ndarray:
    return cv2.imdecode(np.frombuffer(path.read_bytes(), np.uint8), cv2.IMREAD_UNCHANGED)


def left_half(width: int, height: int) -> np.ndarray:
    data = np.zeros((height, width), np.uint8)
    data[:, : width // 2] = 255
    return data


@pytest.fixture
def make_engine(monkeypatch):
    """Build an engine around a synthetic cached session, with no models."""
    monkeypatch.setattr(ai_engine.ModelManager, "is_downloaded", lambda _model_id: False)
    engines = []

    def build(width=64, height=64, frames=4, fps=30.0, video_id="clip", mattes=True):
        video_dir = CacheManager.get_video_dir(video_id)
        alpha_dir = CacheManager.get_alpha_dir(video_id)
        frame = np.empty((height, width, 3), np.uint8)
        frame[:] = SOURCE_BGR
        for index in range(frames):
            save_png(video_dir / f"{index:05d}.jpg", frame, ".jpg")
            if mattes:
                save_png(alpha_dir / f"{index:05d}.png", left_half(width, height))
        engine = AIEngine(auto_init=False)
        engine.state.reset()
        engine.video_id = video_id
        engine.video_width, engine.video_height, engine.video_fps = width, height, fps
        engines.append(engine)
        return engine

    yield build
    for engine in engines:
        engine.state.reset()


def export(engine: AIEngine, out: Path, **settings) -> list[dict]:
    messages: list[dict] = []

    async def send(payload):
        messages.append(payload)

    engine.state.start_export()
    asyncio.run(engine.run_export(send, {"export_path": str(out), **settings}))
    return messages


def terminal(messages: list[dict]) -> dict:
    done = ("export_completed", "export_cancelled", "export_error")
    found = [m for m in messages if m["status"] in done]
    assert len(found) == 1, messages
    return found[0]


def exported(engine: AIEngine, out: Path, **settings) -> Path:
    result = terminal(export(engine, out, **settings))
    assert result["status"] == "export_completed", result
    return Path(result["file_path"])


def probe(path: Path) -> dict:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
         "-show_entries",
         "stream=width,height,pix_fmt,nb_read_frames,color_space,color_primaries,"
         "color_transfer,color_range:format=duration",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    )
    data = json.loads(result.stdout)
    return {**data["streams"][0], **data["format"]}


def decode_bt709(path: Path, width: int, height: int) -> np.ndarray:
    """First frame as RGB, decoded the way a BT.709 player would."""
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-frames:v", "1",
         "-vf", "scale=in_color_matrix=bt709:in_range=tv,format=rgb24",
         "-f", "rawvideo", "pipe:1"],
        capture_output=True, check=True,
    )
    return np.frombuffer(result.stdout, np.uint8).reshape(height, width, 3)


class TestPngSequenceAlpha:
    @pytest.mark.parametrize("export_type", ["solid", "overlay"])
    def test_chosen_background_is_not_transparent(self, make_engine, tmp_path, export_type):
        out = exported(make_engine(), tmp_path / "out", format="png", type=export_type,
                       bg_color="green")

        image = load_png(out / "00000.png")

        assert image.shape == (64, 64, 3), "only a transparent export carries alpha"
        if export_type == "solid":
            assert image[10, 50].tolist() == [0, 255, 0]

    def test_transparent_carries_the_matte_as_alpha(self, make_engine, tmp_path):
        out = exported(make_engine(), tmp_path / "out", format="png", type="transparent")

        image = load_png(out / "00000.png")

        assert image.shape == (64, 64, 4)
        assert image[10, 10, 3] == 255 and image[10, 50, 3] == 0

    def test_luma_matte_is_single_channel(self, make_engine, tmp_path):
        out = exported(make_engine(), tmp_path / "out", format="png", type="alpha")

        image = load_png(out / "00000.png")

        assert image.shape == (64, 64)
        assert image[10, 10] == 255 and image[10, 50] == 0


class TestResolution:
    @pytest.mark.parametrize(
        ("source", "resolution", "expected"),
        [
            ((64, 36), "720p", (1280, 720)),
            ((36, 64), "720p", (720, 1280)),
            ((64, 48), "720p", (960, 720)),
            ((48, 64), "1080p", (1080, 1440)),
            ((200, 64), "720p", (1280, 410)),
        ],
    )
    def test_fits_the_box_without_stretching(self, make_engine, tmp_path, source, resolution, expected):
        engine = make_engine(*source, frames=1)

        out = exported(engine, tmp_path / "out", format="png", type="solid", resolution=resolution)

        height, width = load_png(out / "00000.png").shape[:2]
        assert (width, height) == expected


class TestFrameRate:
    @pytest.mark.parametrize(("fps", "frames"), [("60", 60), ("24", 24), ("original", 30)])
    def test_duration_is_kept(self, make_engine, tmp_path, fps, frames):
        engine = make_engine(frames=30, fps=30.0)

        info = probe(exported(engine, tmp_path / "out", format="mp4", type="solid", fps=fps))

        assert int(info["nb_read_frames"]) == frames
        assert float(info["duration"]) == pytest.approx(1.0, abs=0.01)

    def test_frames_are_picked_by_time(self, make_engine, tmp_path):
        engine = make_engine(frames=4, fps=30.0)
        alpha_dir = CacheManager.get_alpha_dir(engine.video_id)
        for index in range(4):
            save_png(alpha_dir / f"{index:05d}.png", np.full((64, 64), index * 50, np.uint8))

        out = exported(engine, tmp_path / "out", format="png", type="alpha", fps="60")

        values = [int(load_png(p)[0, 0]) for p in sorted(out.glob("*.png"))]
        assert values == [0, 0, 50, 50, 100, 100, 150, 150]


class TestOddDimensions:
    def test_h264_output_is_made_even(self, make_engine, tmp_path):
        engine = make_engine(101, 75)

        info = probe(exported(engine, tmp_path / "out", format="mp4", type="solid"))

        assert (info["width"], info["height"], info["pix_fmt"]) == (100, 74, "yuv420p")

    def test_prores_and_png_keep_the_source_size(self, make_engine, tmp_path):
        engine = make_engine(101, 75)

        mov = probe(exported(engine, tmp_path / "out", format="mov", type="solid"))
        png = exported(engine, tmp_path / "out", format="png", type="solid")

        assert (mov["width"], mov["height"]) == (101, 75)
        assert load_png(png / "00000.png").shape[:2] == (75, 101)


class TestColour:
    @pytest.mark.parametrize(
        ("export_format", "export_type"),
        [("mp4", "solid"), ("mov", "solid"), ("webm", "solid"), ("mov", "transparent"),
         ("webm", "transparent")],
    )
    def test_converted_and_tagged_as_bt709(self, make_engine, tmp_path, export_format, export_type):
        engine = make_engine()

        out = exported(engine, tmp_path / "out", format=export_format, type=export_type,
                       bg_color="green")

        info = probe(out)
        assert info.get("color_space") == "bt709"
        assert info.get("color_primaries") == "bt709"
        assert info.get("color_transfer") == "bt709"
        # ProRes stores no range (it is always limited); older ffprobe reports none.
        assert info.get("color_range") in (("tv", None) if export_format == "mov" else ("tv",))
        rgb = decode_bt709(out, 64, 64).astype(int)
        assert np.abs(rgb[10, 10] - SOURCE_BGR[::-1]).max() <= 4, rgb[10, 10]
        if export_type == "solid":
            assert np.abs(rgb[10, 50] - (0, 255, 0)).max() <= 4, rgb[10, 50]
        else:
            # The colour conversion must leave the alpha plane alone. FFmpeg's
            # native VP9 decoder drops it, so ask for libvpx.
            decoder = ["-c:v", "libvpx-vp9"] if export_format == "webm" else []
            alpha = subprocess.run(
                ["ffmpeg", "-v", "error", *decoder, "-i", str(out), "-frames:v", "1",
                 "-vf", "alphaextract,format=gray", "-f", "rawvideo", "pipe:1"],
                capture_output=True, check=True,
            ).stdout
            alpha = np.frombuffer(alpha, np.uint8).reshape(64, 64)
            assert alpha[10, 10] >= 250 and alpha[10, 50] <= 5


def cancel_after_first_frame(engine, monkeypatch):
    original = engine._composite

    def composite(*args):
        engine.state.request_cancel()
        return original(*args)

    monkeypatch.setattr(engine, "_composite", composite)


def fail_on_second_frame(engine, monkeypatch):
    original = engine._composite
    calls = []

    def composite(*args):
        calls.append(1)
        if len(calls) > 1:
            raise OSError("disk full")
        return original(*args)

    monkeypatch.setattr(engine, "_composite", composite)


class TestPartialOutput:
    @pytest.mark.parametrize("export_format", ["mp4", "mov", "webm", "png"])
    @pytest.mark.parametrize(
        ("interrupt", "status"),
        [(cancel_after_first_frame, "export_cancelled"), (fail_on_second_frame, "export_error")],
    )
    def test_nothing_is_left_behind(
        self, make_engine, monkeypatch, tmp_path, export_format, interrupt, status
    ):
        engine = make_engine()
        out = tmp_path / "out"
        out.mkdir()
        (out / "mine.txt").write_text("keep")
        interrupt(engine, monkeypatch)

        result = terminal(export(engine, out, format=export_format, type="solid"))

        assert result["status"] == status
        assert [p.name for p in out.iterdir()] == ["mine.txt"]

    @pytest.mark.parametrize("fails", [False, True])
    def test_existing_output_with_the_same_name_is_untouched(
        self, make_engine, monkeypatch, tmp_path, fails
    ):
        engine = make_engine()
        out = tmp_path / "out"
        (out / "rotofox_export_1000").mkdir(parents=True)
        (out / "rotofox_export_1000" / "00009.png").write_bytes(b"old")
        (out / "rotofox_export_1000.mp4").write_bytes(b"old")
        monkeypatch.setattr(ai_engine.time, "time", lambda: 1000.0)
        if fails:
            fail_on_second_frame(engine, monkeypatch)

        export(engine, out, format="mp4", type="solid")
        export(engine, out, format="png", type="solid")

        assert (out / "rotofox_export_1000.mp4").read_bytes() == b"old"
        assert [p.name for p in (out / "rotofox_export_1000").iterdir()] == ["00009.png"]
        assert (out / "rotofox_export_1000" / "00009.png").read_bytes() == b"old"

    def test_unreadable_source_frame_fails_instead_of_exporting_black(self, make_engine, tmp_path):
        engine = make_engine()
        (CacheManager.get_video_dir(engine.video_id) / "00002.jpg").write_bytes(b"not a jpeg")

        result = terminal(export(engine, tmp_path / "out", format="mp4", type="solid"))

        assert result["status"] == "export_error"
        assert list((tmp_path / "out").iterdir()) == []


class _StuckProcess:
    """Stands in for an ffmpeg that is still encoding when wait() times out."""

    stdin = stderr = None

    def __init__(self, path: Path, growing_waits: int, finishes: bool):
        self.path, self.growing_waits, self.finishes = path, growing_waits, finishes
        self.killed = False

    def wait(self, timeout=None):
        if self.killed:
            return 1
        if self.growing_waits:
            self.growing_waits -= 1
            with self.path.open("ab") as handle:
                handle.write(b"x")
        elif self.finishes:
            return 0
        raise subprocess.TimeoutExpired("ffmpeg", timeout)

    def kill(self):
        self.killed = True


class TestFFmpegClose:
    def _writer(self, tmp_path, **process) -> FFmpegWriter:
        writer = FFmpegWriter.__new__(FFmpegWriter)
        writer._path = tmp_path / "out.webm"
        writer._process = _StuckProcess(writer._path, **process)
        return writer

    def test_slow_encode_that_keeps_writing_is_waited_for(self, tmp_path):
        writer = self._writer(tmp_path, growing_waits=3, finishes=True)

        writer.close()

        assert not writer._process.killed

    def test_hung_encoder_is_killed_and_reported(self, tmp_path):
        writer = self._writer(tmp_path, growing_waits=1, finishes=False)

        with pytest.raises(ExportWriterError):
            writer.close()

        assert writer._process.killed


class TestWriteFailures:
    def test_png_write_failure_is_reported(self, tmp_path, frame):
        (tmp_path / "seq" / "00000.png").mkdir(parents=True)
        writer = PngSequenceWriter(tmp_path / "seq", matte_only=False)

        with pytest.raises(ExportWriterError):
            writer.write(frame, None)


class TestNonAsciiFolders:
    def test_matting_reads_and_writes_under_a_vietnamese_path(self, monkeypatch, tmp_path):
        class Processor:
            def __init__(self, *_args, **_kwargs):
                pass

            def step(self, *_args, **_kwargs):
                return None

            def output_prob_to_mask(self, _prob):
                return torch.ones(16, 16)

        core = types.SimpleNamespace(InferenceCore=Processor)
        utils = types.SimpleNamespace(gen_dilate=None, gen_erosion=None)
        monkeypatch.setitem(sys.modules, "matanyone2", types.ModuleType("matanyone2"))
        monkeypatch.setitem(sys.modules, "matanyone2.inference", types.ModuleType("inference"))
        monkeypatch.setitem(sys.modules, "matanyone2.inference.inference_core", core)
        monkeypatch.setitem(sys.modules, "matanyone2.utils", types.ModuleType("utils"))
        monkeypatch.setitem(sys.modules, "matanyone2.utils.inference_utils", utils)

        base = tmp_path / "Hưng ảnh"
        base.mkdir()
        save_png(base / "00000.jpg", np.zeros((16, 16, 3), np.uint8), ".jpg")
        matting = MattingEngine(torch.device("cpu"))
        matting._model = object()

        matting.refine_sequence(
            [base / "00000.jpg"], np.full((16, 16), 255, np.uint8), base / "out", 0,
            n_warmup=0, erode=0, dilate=0,
        )

        assert load_png(base / "out" / "00000.png")[0, 0] == 255


    def test_reads_and_writes_under_a_vietnamese_path(self, make_engine, monkeypatch, tmp_path):
        base = tmp_path / "Hưng ảnh"
        monkeypatch.setattr(cache_manager, "cache_dir", lambda: base / "cache")
        engine = make_engine()

        out = exported(engine, base / "xuất", format="png", type="solid", bg_color="blue")
        video = exported(engine, base / "xuất", format="mp4", type="solid")

        image = load_png(out / "00000.png")
        assert np.abs(image[10, 10].astype(int) - SOURCE_BGR).max() <= 3, "source frame was not read"
        assert image[10, 50].tolist() == [255, 0, 0]
        assert int(probe(video)["nb_read_frames"]) == 4


class TestExportDoesNotBlockTheEventLoop:
    def test_cancel_is_handled_while_a_frame_is_being_written(self, make_engine, monkeypatch, tmp_path):
        engine = make_engine(16, 16, frames=200)
        writes: list[bool] = []

        async def scenario():
            loop = asyncio.get_running_loop()

            class SlowWriter:
                output_path = str(tmp_path / "unused")

                def write(self, _frame, _alpha):
                    handled = threading.Event()
                    loop.call_soon_threadsafe(
                        lambda: (engine.state.request_cancel(), handled.set())
                    )
                    writes.append(handled.wait(1.0))

                def close(self):
                    pass

                def abort(self):
                    pass

            monkeypatch.setattr(engine, "_build_writer", lambda *_args: (SlowWriter(), False))
            messages = []

            async def send(payload):
                messages.append(payload)

            engine.state.start_export()
            await engine.run_export(send, {"export_path": str(tmp_path / "out")})
            return messages

        messages = asyncio.run(scenario())

        assert writes == [True], "the loop must stay free and cancel must stop the next frame"
        assert terminal(messages)["status"] == "export_cancelled"


class _FakeMatting:
    """Copies the seed mask to every frame, like a matting model that never moves."""

    def __init__(self, silent: tuple[str, ...] = ()):
        self.seeds: dict[str, int] = {}
        self.silent = silent

    def load(self, _checkpoint):
        pass

    def unload(self):
        pass

    def refine_sequence(self, frame_paths, seed_mask, output_dir, start_index, **_kwargs):
        self.seeds[output_dir.name] = start_index
        output_dir.mkdir(parents=True, exist_ok=True)
        if output_dir.name not in self.silent:
            for offset in range(len(frame_paths)):
                save_png(output_dir / f"{start_index + offset:05d}.png", seed_mask)
        return len(frame_paths)


class TestRefinement:
    @pytest.fixture
    def engine(self, make_engine, monkeypatch, tmp_path):
        engine = make_engine(mattes=False)
        monkeypatch.setattr(ai_engine.ModelManager, "is_downloaded", lambda _model_id: True)
        monkeypatch.setattr(ai_engine.ModelManager, "checkpoint_path", lambda _model_id: tmp_path)
        monkeypatch.setattr(ai_engine.MattingEngine, "is_available", staticmethod(lambda: True))
        engine.matting = _FakeMatting()
        return engine

    @staticmethod
    def _object(engine, obj_id: int, per_frame: list[np.ndarray]) -> None:
        obj_dir = CacheManager.get_alpha_dir(engine.video_id) / f"obj{obj_id}"
        obj_dir.mkdir(parents=True, exist_ok=True)
        for index, matte in enumerate(per_frame):
            save_png(obj_dir / f"{index:05d}.png", matte)

    @staticmethod
    def _mattes(engine, tmp_path) -> list[np.ndarray]:
        out = exported(engine, tmp_path / "out", format="png", type="alpha")
        return [load_png(p) for p in sorted(out.glob("*.png"))]

    def test_seeds_from_the_first_non_empty_matte(self, engine, tmp_path):
        empty, subject = np.zeros((64, 64), np.uint8), left_half(64, 64)
        self._object(engine, 1, [empty, empty, subject, subject])

        mattes = self._mattes(engine, tmp_path)

        assert engine.matting.seeds == {"obj1": 2}
        assert [int(m[10, 10]) for m in mattes] == [0, 0, 255, 255]

    def test_object_without_a_refined_matte_keeps_its_sam_matte(self, engine, tmp_path):
        left = left_half(64, 64)
        self._object(engine, 1, [left] * 4)
        self._object(engine, 2, [255 - left] * 4)
        engine.matting = _FakeMatting(silent=("obj2",))

        mattes = self._mattes(engine, tmp_path)

        assert all(m[10, 10] == 255 and m[10, 50] == 255 for m in mattes)

    def test_earlier_refinement_is_not_mixed_in(self, engine, tmp_path):
        left = left_half(64, 64)
        self._object(engine, 1, [left] * 4)
        refined = CacheManager.get_video_dir(engine.video_id) / "refined"
        for sub in ("merged", "obj1"):
            (refined / sub).mkdir(parents=True)
            save_png(refined / sub / "00002.png", np.full((64, 64), 255, np.uint8))
        engine.matting = _FakeMatting(silent=("obj1",))

        mattes = self._mattes(engine, tmp_path)

        assert all(m[10, 50] == 0 for m in mattes)

    @staticmethod
    def _tracked(engine, objects: dict[int, list[np.ndarray]]) -> None:
        """Save per-object and combined mattes, as tracking leaves them."""
        for obj_id, per_frame in objects.items():
            TestRefinement._object(engine, obj_id, per_frame)
        alpha_dir = CacheManager.get_alpha_dir(engine.video_id)
        for index, layers in enumerate(zip(*objects.values(), strict=True)):
            save_png(alpha_dir / f"{index:05d}.png", np.maximum.reduce(layers))

    @staticmethod
    def _undo(engine, frame_idx: int, obj_id: int) -> None:
        """The editor's undo of the only click an object has on a frame."""
        engine.prompts[(frame_idx, obj_id)] = {}
        engine.clear_frame_prompts(frame_idx, obj_id)

    def test_an_undone_matte_is_not_restored_by_refinement(self, engine, tmp_path):
        self._tracked(engine, {1: [left_half(64, 64)] * 4})
        self._undo(engine, 2, 1)

        mattes = self._mattes(engine, tmp_path)

        assert [int(m.max()) for m in mattes] == [255, 255, 0, 255]

    def test_undoing_one_object_leaves_the_other_on_that_frame(self, engine, tmp_path):
        left = left_half(64, 64)
        self._tracked(engine, {1: [left] * 4, 2: [255 - left] * 4})
        self._undo(engine, 2, 1)

        mattes = self._mattes(engine, tmp_path)

        assert [int(m[10, 10]) for m in mattes] == [255, 255, 0, 255]
        assert [int(m[10, 50]) for m in mattes] == [255] * 4

    def test_a_tracked_but_hidden_object_may_use_the_refined_matte(self, engine, tmp_path):
        subject, empty = left_half(64, 64), np.zeros((64, 64), np.uint8)
        self._tracked(engine, {1: [subject, empty, subject, empty]})

        mattes = self._mattes(engine, tmp_path)

        assert [int(m[10, 10]) for m in mattes] == [255] * 4


class TestExportEnding:
    """The terminal message may only go out once the engine accepts new work."""

    def test_reload_then_release_then_terminal_then_ready(self, make_engine, monkeypatch, tmp_path):
        engine = make_engine()
        events: list[tuple] = []
        monkeypatch.setattr(
            engine, "reload_after_export",
            lambda: events.append(("reload", engine.state.is_busy)),
        )

        async def send(payload):
            if payload["status"] != "export_progress":
                events.append((payload["status"], engine.state.is_busy))

        engine.state.start_export()
        asyncio.run(engine.run_export(send, {"export_path": str(tmp_path / "out")}))

        assert events == [("reload", True), ("export_completed", False), ("engine_ready", False)]

    @pytest.mark.parametrize("broken", ["no_video", "no_frames", "bad_folder"])
    def test_rejected_export_releases_the_engine(self, make_engine, tmp_path, broken):
        engine = make_engine(frames=0 if broken == "no_frames" else 1)
        out = tmp_path / "out"
        if broken == "no_video":
            engine.video_id = None
        if broken == "bad_folder":
            out.write_text("a file, not a folder")

        messages = export(engine, out)

        assert [m["status"] for m in messages] == ["export_error", "engine_ready"]
        assert not engine.state.is_busy

    def test_engine_is_released_when_the_client_is_gone(self, make_engine, tmp_path):
        engine = make_engine()

        async def send(_payload):
            raise RuntimeError("socket closed")

        engine.state.start_export()
        with pytest.raises(RuntimeError):
            asyncio.run(engine.run_export(send, {"export_path": str(tmp_path / "out")}))

        assert not engine.state.is_busy

    def test_engine_is_released_when_the_reload_raises(self, make_engine, monkeypatch, tmp_path):
        engine = make_engine()

        def boom():
            raise MemoryError

        monkeypatch.setattr(engine, "reload_after_export", boom)

        with pytest.raises(MemoryError):
            export(engine, tmp_path / "out")

        assert not engine.state.is_busy
