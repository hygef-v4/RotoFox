"""Session behaviour: masks and prompts survive edits, and jobs never wedge the engine.

SAM 2 is replaced by a fake with the same call signatures and the same awkward
corners as the real predictor. No weights, no GPU.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import gc
import io
import json
import threading
import weakref
from pathlib import Path

import anyio
import cv2
import numpy as np
import pytest
import torch
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.api import websockets
from app.api.connection import ConnectionManager
from app.core import security
from app.core.engine_state import EngineState
from app.services import ai_engine as ai_engine_module
from app.services import cache_manager, model_manager
from app.services.ai_engine import AIEngine
from app.services.cache_manager import CacheManager
from app.services.model_manager import ModelManager

SIZE = 16
VIDEO = "video_1"


class FakePredictor:
    """Object ``k`` always predicts its own 4-pixel wide column, from its first prompt frame on."""

    def init_state(self, video_path):
        frames = len(list(Path(video_path).glob("*.jpg")))
        return {"owner": self, "num_frames": frames, "obj_ids": [], "prompts": set()}

    def reset_state(self, state):
        state["obj_ids"].clear()
        state["prompts"].clear()

    @staticmethod
    def _logits(obj_ids, visible):
        logits = torch.full((len(obj_ids), 1, SIZE, SIZE), -10.0)
        for index, obj_id in enumerate(obj_ids):
            if obj_id in visible:
                logits[index, 0, :, (obj_id - 1) * 4 : obj_id * 4] = 10.0
        return logits

    def _frame_output(self, state, frame_idx):
        visible = {o for f, o in state["prompts"] if f == frame_idx}
        return frame_idx, state["obj_ids"], self._logits(state["obj_ids"], visible)

    def add_new_points_or_box(self, inference_state, frame_idx, obj_id, points=None,
                              labels=None, clear_old_points=True, box=None):
        if obj_id not in inference_state["obj_ids"]:
            inference_state["obj_ids"].append(obj_id)
        inference_state["prompts"].add((frame_idx, obj_id))
        return self._frame_output(inference_state, frame_idx)

    def clear_all_prompts_in_frame(self, inference_state, frame_idx, obj_id, need_output=True):
        assert obj_id in inference_state["obj_ids"], "real SAM 2 would allocate a phantom object"
        inference_state["prompts"].discard((frame_idx, obj_id))
        return self._frame_output(inference_state, frame_idx) if need_output else None

    def remove_object(self, inference_state, obj_id, strict=False, need_output=True):
        if obj_id not in inference_state["obj_ids"]:
            return inference_state["obj_ids"], []
        if len(inference_state["obj_ids"]) == 1:
            self.reset_state(inference_state)
            return inference_state["obj_ids"], []
        touched = sorted({f for f, o in inference_state["prompts"] if o == obj_id})
        inference_state["prompts"] = {p for p in inference_state["prompts"] if p[1] != obj_id}
        inference_state["obj_ids"] = [o for o in inference_state["obj_ids"] if o != obj_id]
        updated = [(f, self._frame_output(inference_state, f)[2]) for f in touched] if need_output else []
        return inference_state["obj_ids"], updated

    def propagate_in_video(self, inference_state, start_frame_idx=None, reverse=False):
        obj_ids = inference_state["obj_ids"]
        first = {o: min((f for f, p in inference_state["prompts"] if p == o), default=None) for o in obj_ids}
        if not obj_ids or None in first.values():
            raise RuntimeError("No input points or masks are provided; please add inputs first.")
        for frame_idx in range(inference_state["num_frames"]):
            visible = {o for o in obj_ids if frame_idx >= first[o]}
            yield frame_idx, obj_ids, self._logits(obj_ids, visible)


def write_frames(video_id=VIDEO, count=6):
    video_dir = CacheManager.get_video_dir(video_id)
    for index in range(count):
        Image.new("RGB", (SIZE, SIZE)).save(video_dir / f"{index:05d}.jpg")


def new_engine(monkeypatch) -> AIEngine:
    engine = AIEngine(auto_init=False)
    engine.device = torch.device("cpu")
    engine._initialized = True

    def build(model_id):
        engine.predictor = FakePredictor()
        engine.active_model_id = model_id

    monkeypatch.setattr(engine, "_build_predictor", build)
    build("tiny")
    return engine


@pytest.fixture(autouse=True)
def fake_runtime(isolated_app_data, monkeypatch):
    """Keep SAM 2, the GPU and the developer's real checkpoint config out of every test."""
    monkeypatch.setattr(ai_engine_module, "SAM2_AVAILABLE", True)
    monkeypatch.setattr(ai_engine_module.MemoryManager, "cleanup", staticmethod(lambda: None))
    monkeypatch.setattr(model_manager, "config_file", lambda: isolated_app_data / "rotofox_config.json")
    monkeypatch.setattr(model_manager, "default_checkpoints_dir", lambda: isolated_app_data / "checkpoints")
    monkeypatch.setattr(ModelManager, "_custom_checkpoints_dir", None)
    monkeypatch.setattr(ModelManager, "_config_loaded", True)
    EngineState().reset()
    yield
    EngineState().reset()


@pytest.fixture
def engine(monkeypatch) -> AIEngine:
    write_frames()
    engine = new_engine(monkeypatch)
    engine.load_video(VIDEO)
    return engine


@pytest.fixture
def client(engine, monkeypatch) -> TestClient:
    monkeypatch.setattr(websockets, "ai_engine", engine)
    monkeypatch.setattr(websockets, "manager", ConnectionManager())
    monkeypatch.setattr(security, "_session_token", None)
    app = FastAPI()
    app.include_router(websockets.router)
    return TestClient(app)


def click(engine, frame_idx, obj_id):
    return engine.add_point_or_box(frame_idx, obj_id, [[0.5, 0.5]], [1], None)


def unload_and_restore(engine):
    """What a MatAnyone export does to the tracking model."""
    engine.predictor = None
    engine.inference_state = None
    engine.reload_after_export()


def track(engine):
    sent = []

    async def send(payload):
        sent.append(payload)

    engine.state.start_tracking(engine.video_id, engine.frame_count)
    asyncio.run(asyncio.wait_for(engine.run_propagation(send), 20))
    return sent


def objects_in(matte) -> set[int]:
    return {k for k in range(1, 5) if matte[:, (k - 1) * 4 : k * 4].any()}


def overlay_objects(overlay_b64) -> set[int]:
    rgba = np.array(Image.open(io.BytesIO(base64.b64decode(overlay_b64))))
    return objects_in(rgba[:, :, 3])


def saved_objects(frame_idx) -> tuple[set[int] | None, set[int] | None]:
    """Objects visible in the saved (matte, overlay) of a frame; None when the file is absent."""
    matte_path = CacheManager.get_alpha_dir(VIDEO) / f"{frame_idx:05d}.png"
    mask_path = CacheManager.get_mask_dir(VIDEO) / f"{frame_idx:05d}.png"
    matte = objects_in(cv2.imread(str(matte_path), cv2.IMREAD_GRAYSCALE)) if matte_path.exists() else None
    overlay = (
        overlay_objects(base64.b64encode(mask_path.read_bytes())) if mask_path.exists() else None
    )
    return matte, overlay


# ── Clicks are saved ──────────────────────────────────────────────────────


class TestClickPersistence:
    def test_a_click_is_saved_without_tracking(self, engine):
        click(engine, 0, 1)
        preview = click(engine, 0, 2)

        assert overlay_objects(preview) == {1, 2}
        assert saved_objects(0) == ({1, 2}, {1, 2})
        for obj_id in (1, 2):
            path = CacheManager.get_alpha_dir(VIDEO) / f"obj{obj_id}" / "00000.png"
            assert objects_in(cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)) == {obj_id}
        assert saved_objects(1) == (None, None)

    def test_a_click_merges_with_objects_already_on_disk(self, engine, monkeypatch):
        click(engine, 0, 1)
        track(engine)
        restarted = new_engine(monkeypatch)
        restarted.load_video(VIDEO)

        click(restarted, 5, 2)

        assert saved_objects(5) == ({1, 2}, {1, 2})


# ── Object removal ────────────────────────────────────────────────────────


class TestRemoveObject:
    def test_rebuilds_the_combined_mattes_of_every_frame(self, engine):
        click(engine, 0, 2)
        click(engine, 3, 1)
        track(engine)
        refined = CacheManager.get_video_dir(VIDEO) / "refined" / "merged"
        refined.mkdir(parents=True)

        overlay, remaining = engine.remove_object(2, 4)

        assert remaining == [1]
        assert overlay_objects(overlay) == {1}
        for frame_idx in (3, 4, 5):
            assert saved_objects(frame_idx) == ({1}, {1})
        for frame_idx in (0, 1, 2):
            assert saved_objects(frame_idx) == (None, None), "nothing is left on this frame"
        assert not refined.exists(), "a stale refined matte would put the object back in an export"

    def test_works_when_sam2_no_longer_knows_the_object(self, engine, monkeypatch):
        click(engine, 0, 1)
        click(engine, 0, 2)
        track(engine)
        restarted = new_engine(monkeypatch)
        restarted.load_video(VIDEO)

        overlay, remaining = restarted.remove_object(2, 4)

        assert remaining == [1]
        assert overlay_objects(overlay) == {1}
        assert saved_objects(4) == ({1}, {1})

    def test_keeps_other_clicks_on_a_frame_sam2_does_not_report(self, engine):
        click(engine, 0, 1)
        click(engine, 3, 2)

        overlay, _ = engine.remove_object(2, 0)

        assert overlay is not None
        assert overlay_objects(overlay) == {1}
        assert saved_objects(0) == ({1}, {1})
        assert saved_objects(3) == (None, None)


# ── Prompts and mattes across model rebuilds ──────────────────────────────


class TestRebuild:
    def test_prompts_are_replayed_after_an_export(self, engine):
        click(engine, 0, 1)
        unload_and_restore(engine)
        click(engine, 0, 2)

        track(engine)

        assert saved_objects(5) == ({1, 2}, {1, 2})

    def test_tracking_keeps_mattes_of_objects_sam2_does_not_know(self, engine, monkeypatch):
        click(engine, 0, 1)
        track(engine)
        restarted = new_engine(monkeypatch)
        restarted.load_video(VIDEO)
        preview = click(restarted, 5, 2)
        assert overlay_objects(preview) == {1, 2}

        sent = track(restarted)

        assert saved_objects(5) == ({1, 2}, {1, 2})
        assert overlay_objects(sent[5]["mask_base64"]) == {1, 2}

    def test_clear_removal_and_a_new_video_drop_prompts(self, engine):
        click(engine, 0, 1)
        click(engine, 0, 2)
        engine.remove_object(2, 0)
        unload_and_restore(engine)
        assert engine.inference_state["obj_ids"] == [1]

        engine.clear_all_prompts()
        unload_and_restore(engine)
        assert engine.inference_state["obj_ids"] == []

        click(engine, 0, 1)
        write_frames("video_2")
        engine.load_video("video_2")
        unload_and_restore(engine)
        assert engine.inference_state["obj_ids"] == []


# ── Propagation job lifecycle ─────────────────────────────────────────────


class TestPropagationLifecycle:
    def test_a_client_that_stops_receiving_does_not_wedge_the_engine(self, engine):
        write_frames(count=40)  # more than the 32 results the queue holds
        engine.load_video(VIDEO)
        click(engine, 0, 1)
        loop = asyncio.new_event_loop()

        async def send(payload):
            raise RuntimeError("socket closed")

        def run():
            engine.state.start_tracking(VIDEO, 40)
            # Unwedging a failed run cancels pieces of it, which raises; the assert reports that.
            with contextlib.suppress(BaseException):
                loop.run_until_complete(engine.run_propagation(send))

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(10)
        stuck = thread.is_alive()
        # Unwedge the worker on failure, otherwise pytest cannot exit.
        while thread.is_alive():
            loop.call_soon_threadsafe(lambda: [
                t.cancel() for t in asyncio.all_tasks(loop)
                if t.get_coro().__qualname__ == "Queue.put"
            ])
            thread.join(0.05)

        assert not stuck, "run_propagation never finished"
        assert not engine.state.is_busy

    @pytest.mark.parametrize("outcome", ["completed", "cancelled", "tracking_error"])
    def test_terminal_messages_are_sent_once_the_engine_is_idle(self, engine, outcome):
        if outcome != "tracking_error":
            click(engine, 0, 1)
        seen = []

        async def send(payload):
            seen.append((payload["status"], engine.state.is_busy))

        engine.state.start_tracking(VIDEO, engine.frame_count)
        if outcome == "cancelled":
            engine.state.request_cancel()
        asyncio.run(asyncio.wait_for(engine.run_propagation(send), 20))

        assert seen[-1] == (outcome, False)


# ── WebSocket handler ─────────────────────────────────────────────────────


def receive(ws) -> dict:
    """``receive_json`` with a deadline, so a dead handler fails the test instead of hanging it."""

    async def next_message():
        with anyio.fail_after(5):
            return await ws._send_rx.receive()

    message = ws.portal.call(next_message)
    ws._raise_on_close(message)
    return json.loads(message["text"])


def ask(ws, action, **fields) -> dict:
    ws.send_json({"action": action, **fields})
    return receive(ws)


def ws_click(ws, frame_idx, obj_id, points=((0.5, 0.5),)) -> dict:
    return ask(ws, "click", frame_idx=frame_idx, obj_id=obj_id,
               points=list(points), labels=[1] * len(points), box=None)


def open_session(ws, video_id=VIDEO) -> dict:
    return ask(ws, "set_video_id", video_id=video_id)


class TestHandler:
    def test_a_click_without_points_clears_that_objects_prompts(self, client):
        with client.websocket_connect("/ws/editor") as ws:
            open_session(ws)
            ws_click(ws, 0, 1)
            ws_click(ws, 0, 2)

            reply = ws_click(ws, 0, 2, points=())

            assert reply["status"] == "received", reply
            assert reply["prompts_cleared"] is True
            assert overlay_objects(reply["mask_base64"]) == {1}
            assert saved_objects(0) == ({1}, {1})
            assert not (CacheManager.get_alpha_dir(VIDEO) / "obj2" / "00000.png").exists()
            # An object left without prompts must not make tracking fail.
            message = ask(ws, "track_forward", start_frame=0)
            while message["status"] == "tracking":
                assert message["obj_ids"] == [1]
                message = receive(ws)
            assert message == {"status": "completed"}

    def test_clearing_the_only_prompt_returns_no_overlay(self, client):
        with client.websocket_connect("/ws/editor") as ws:
            open_session(ws)
            ws_click(ws, 0, 1)

            reply = ws_click(ws, 0, 1, points=())

            assert reply["mask_base64"] is None
            assert reply["prompts_cleared"] is True
            assert saved_objects(0) == (None, None)

    def test_an_empty_click_without_a_prompt_keeps_the_tracked_matte(self, client, engine):
        with client.websocket_connect("/ws/editor") as ws:
            open_session(ws)
            ws_click(ws, 0, 1)
            message = ask(ws, "track_forward", start_frame=0)
            while message["status"] == "tracking":
                message = receive(ws)

            reply = ws_click(ws, 4, 1, points=())

            assert reply["prompts_cleared"] is True
            assert overlay_objects(reply["mask_base64"]) == {1}
            assert saved_objects(4) == ({1}, {1})

    def test_remove_object_reply_follows_the_contract(self, client):
        with client.websocket_connect("/ws/editor") as ws:
            open_session(ws)
            ws_click(ws, 0, 1)
            ws_click(ws, 0, 2)

            reply = ask(ws, "remove_object", obj_id=2, frame_idx=0)

            assert reply["status"] == "mask_update"
            assert reply["remaining_objects"] == [1]
            assert reply["removed_object"] == 2
            assert overlay_objects(reply["mask_base64"]) == {1}

    @pytest.mark.parametrize("action, fields, status", [
        ("click", {"frame_idx": 0, "points": [[0.5, 0.5]], "labels": [1]}, "error"),
        ("clear_clicks", {"frame_idx": 0}, "error"),
        ("remove_object", {"frame_idx": 0, "obj_id": 1}, "error"),
        ("load_model", {"model_id": "tiny"}, "error"),
        ("set_checkpoints_dir", {"checkpoints_dir": ""}, "error"),
        ("set_video_id", {"video_id": "video_2"}, "error"),
        ("track_forward", {}, "tracking_error"),
        ("export", {}, "export_error"),
    ])
    def test_nothing_mutates_the_engine_while_a_job_runs(self, client, engine, action, fields, status):
        write_frames("video_2")
        with client.websocket_connect("/ws/editor") as ws:
            open_session(ws)
            ws_click(ws, 0, 1)
            before = (engine.predictor, engine.inference_state, engine.video_id, set(engine.tracked_objects))
            engine.state.start_export()

            reply = ask(ws, action, **fields)

            assert reply["status"] == status, reply
            if status == "error":
                assert reply["code"] == "busy"
            assert before == (engine.predictor, engine.inference_state, engine.video_id,
                              engine.tracked_objects)

    def test_reconnecting_to_the_loaded_video_during_a_job_still_links_it(self, client, engine):
        engine.state.start_export()
        with client.websocket_connect("/ws/editor") as ws:
            assert open_session(ws)["status"] == "video_loaded"
            engine.state.finish_export()
            assert ws_click(ws, 0, 1)["status"] == "received"

    @pytest.mark.parametrize("clicked_then_undone", [False, True])
    def test_tracking_without_a_prompt_asks_for_a_click(self, client, engine, monkeypatch,
                                                        clicked_then_undone):
        jobs = []

        async def record_job(*args):
            jobs.append(args)

        monkeypatch.setattr(engine, "run_propagation", record_job)
        with client.websocket_connect("/ws/editor") as ws:
            open_session(ws)
            if clicked_then_undone:
                ws_click(ws, 0, 1)
                ws_click(ws, 0, 1, points=())
            ws.send_json({"action": "track_forward", "start_frame": 0})
            ws.send_json({"action": "get_mask", "frame_idx": 0})

            reply = receive(ws)

            assert reply == {
                "status": "tracking_error",
                "message": "Click your subject first, then start tracking.",
            }
            assert receive(ws)["status"] == "mask_update"
            assert not jobs
            assert not engine.state.is_busy

    def test_a_refused_tracking_request_is_a_tracking_error(self, client, engine):
        engine.inference_state = None
        with client.websocket_connect("/ws/editor") as ws:
            assert ask(ws, "track_forward")["status"] == "tracking_error"

    @pytest.mark.parametrize("action, fields, status", [
        ("click", {"frame_idx": "abc", "points": [[0.5, 0.5]], "labels": [1]}, "error"),
        ("click", {"frame_idx": 6, "points": [[0.5, 0.5]], "labels": [1]}, "error"),
        ("click", {"frame_idx": -1, "points": [[0.5, 0.5]], "labels": [1]}, "error"),
        ("click", {"frame_idx": 0, "points": [[0.5]], "labels": [1]}, "error"),
        ("remove_object", {"frame_idx": None, "obj_id": 1}, "error"),
        ("get_mask", {"frame_idx": [1]}, "error"),
        ("track_forward", {"start_frame": "abc"}, "tracking_error"),
        ("track_forward", {"start_frame": 6}, "tracking_error"),
    ])
    def test_one_bad_action_gets_an_error_and_the_session_survives(self, client, engine,
                                                                   action, fields, status):
        with client.websocket_connect("/ws/editor") as ws:
            open_session(ws)

            assert ask(ws, action, **fields)["status"] == status

            assert not engine.state.is_busy
            assert ws_click(ws, 0, 1)["status"] == "received"

    def test_a_click_with_no_predictor_does_not_disconnect(self, client, engine):
        with client.websocket_connect("/ws/editor") as ws:
            open_session(ws)
            engine.predictor = None

            assert ws_click(ws, 0, 1)["status"] == "error"

            assert ask(ws, "get_mask", frame_idx=0)["status"] == "mask_update"

    @pytest.mark.parametrize("action, done", [
        ("download_model", "download_completed"),
        ("load_model", "model_loaded"),
    ])
    def test_the_imported_video_is_loaded_once_the_first_model_is_up(self, client, engine, monkeypatch,
                                                                     action, done):
        write_frames("video_2")
        engine.predictor = engine.inference_state = engine.video_id = engine.active_model_id = None
        with pytest.raises(RuntimeError):
            engine.load_video("video_2", 30.0)  # what /upload does before any model exists

        async def download(model_id, on_progress):
            return None

        monkeypatch.setattr(ModelManager, "download_model_async", download)
        monkeypatch.setattr(ModelManager, "is_downloaded", classmethod(lambda cls, model_id: True))
        with client.websocket_connect("/ws/editor") as ws:
            assert open_session(ws, "video_2")["status"] == "error"
            assert receive(ws)["status"] == "video_loaded"

            assert ask(ws, action, model_id="tiny")["status"] == done

            assert ws_click(ws, 0, 1)["status"] == "received"
            assert engine.video_id == "video_2"
            assert engine.video_fps == 30.0

    @pytest.mark.parametrize("present, expected", [
        ({"large", "tiny"}, "tiny"),  # the active model stays, although a larger one is there
        ({"small"}, "small"),
    ])
    def test_changing_the_checkpoints_folder(self, client, engine, monkeypatch, tmp_path,
                                             present, expected):
        monkeypatch.setattr(ModelManager, "is_downloaded",
                            classmethod(lambda cls, model_id: model_id in present))
        on_loop = []
        build = engine._build_predictor

        def recording_build(model_id):
            on_loop.append(asyncio._get_running_loop() is not None)
            build(model_id)

        monkeypatch.setattr(engine, "_build_predictor", recording_build)
        with client.websocket_connect("/ws/editor") as ws:
            open_session(ws)
            ws_click(ws, 0, 1)

            reply = ask(ws, "set_checkpoints_dir", checkpoints_dir=str(tmp_path / "weights"))

        assert reply["status"] == "system_info", reply
        assert reply["system_info"]["active_model"] == expected
        assert on_loop == [False], "weights must load off the event loop"
        assert engine.inference_state["owner"] is engine.predictor
        assert engine.inference_state["obj_ids"] == [1]

    def test_a_running_job_survives_garbage_collection(self, client, engine, monkeypatch):
        started = threading.Event()
        job = []

        async def fake_export(send, settings):
            job.append(weakref.ref(asyncio.current_task()))
            started.set()
            await asyncio.get_running_loop().create_future()  # only the task refers to this

        monkeypatch.setattr(engine, "run_export", fake_export)
        with client.websocket_connect("/ws/editor") as ws:
            ws.send_json({"action": "export"})
            assert started.wait(5)
            ask(ws, "get_mask", frame_idx=0)

            gc.collect()

            assert job[0]() is not None, "the event loop only holds a weak reference to tasks"


class TestNonAsciiDataFolder:
    def test_masks_survive_a_vietnamese_profile_name(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cache_manager, "cache_dir", lambda: tmp_path / "Hưng ảnh")
        write_frames()
        engine = new_engine(monkeypatch)
        engine.load_video(VIDEO)

        click(engine, 0, 1)
        click(engine, 0, 2)
        engine.remove_object(1, 0)

        assert overlay_objects(engine._saved_overlay(0)) == {2}
        assert set(engine._read_object_mattes(0)) == {2}
        assert (CacheManager.get_alpha_dir(VIDEO) / "00000.png").exists()


class TestSessionVideoNotLoaded:
    """A clip imported while no model is active leaves the engine on the previous one."""

    @pytest.mark.parametrize(("action", "status"), [
        ("clear_clicks", "error"),
        ("remove_object", "error"),
        ("click", "error"),
        ("track_forward", "tracking_error"),
        ("export", "export_error"),
    ])
    def test_the_previous_video_is_left_alone(self, client, engine, action, status):
        click(engine, 0, 1)
        engine.predictor = None
        write_frames("video_2")
        with client.websocket_connect("/ws/editor") as ws:
            assert open_session(ws, "video_2")["status"] == "error"  # no active model
            assert receive(ws)["status"] == "video_loaded"

            reply = ask(ws, action, frame_idx=0, obj_id=1, points=[[0.5, 0.5]], labels=[1])

            assert reply["status"] == status, reply
            assert saved_objects(0) == ({1}, {1})
            assert not engine.state.is_busy
            assert ask(ws, "get_mask", frame_idx=0)["mask_base64"] is None


class TestStartupRace:
    def test_an_import_during_warm_up_waits_for_the_model(self, monkeypatch):
        engine = new_engine(monkeypatch)
        engine.predictor = None
        engine._initialized = False
        monkeypatch.setattr(ModelManager, "is_downloaded", lambda model_id: model_id == "tiny")
        building, release = threading.Event(), threading.Event()

        def slow_build(model_id):
            building.set()
            assert release.wait(10)
            engine.predictor = FakePredictor()
            engine.active_model_id = model_id

        monkeypatch.setattr(engine, "_build_predictor", slow_build)
        write_frames()
        warm_up = threading.Thread(target=engine.ensure_initialized)
        warm_up.start()
        assert building.wait(10)
        threading.Timer(0.2, release.set).start()

        engine.load_video(VIDEO)

        warm_up.join(10)
        assert engine.video_id == VIDEO
