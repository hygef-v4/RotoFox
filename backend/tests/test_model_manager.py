"""Tests for model downloads and checkpoint discovery."""

from __future__ import annotations

import asyncio
import io
import urllib.request

import pytest

from app.services import model_manager
from app.services.model_manager import MODELS, DownloadCancelled, ModelManager
from scripts import setup_models

NAME = MODELS["tiny"]["checkpoint"]


@pytest.fixture(autouse=True)
def isolated_models(tmp_path, monkeypatch):
    """model_manager imports these names, so conftest's patches do not reach them."""
    data = tmp_path / "data"
    (data / "checkpoints").mkdir(parents=True)
    monkeypatch.setattr(model_manager, "config_file", lambda: data / "rotofox_config.json")
    monkeypatch.setattr(model_manager, "default_checkpoints_dir", lambda: data / "checkpoints")
    monkeypatch.setattr(ModelManager, "_custom_checkpoints_dir", None)
    monkeypatch.setattr(ModelManager, "_config_loaded", False)
    monkeypatch.setattr(ModelManager, "_active_download", None, raising=False)
    monkeypatch.delenv("ROTOFOX_APP_DIR", raising=False)
    for model_id in ("tiny", "small"):
        monkeypatch.setitem(MODELS, model_id, {**MODELS[model_id], "min_bytes": 10})
    return data / "checkpoints"


class FakeResponse:
    """Behaves like http.client: a dropped connection just returns b""."""

    def __init__(self, body: bytes, content_length: int | None):
        self._body = io.BytesIO(body)
        self._headers = {} if content_length is None else {"Content-Length": str(content_length)}

    def info(self):
        return self._headers

    def read(self, amount):
        return self._body.read(amount)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def serve(monkeypatch, body: bytes, content_length: int | None):
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: FakeResponse(body, content_length))


async def no_progress(*_args):
    pass


def download(model_id="tiny"):
    asyncio.run(ModelManager.download_model_async(model_id, no_progress))


class TestDownloadCompleteness:
    def test_a_dropped_connection_is_not_installed(self, monkeypatch, isolated_models):
        serve(monkeypatch, b"x" * 50, content_length=100)

        with pytest.raises(RuntimeError, match="interrupted"):
            download()

        assert list(isolated_models.iterdir()) == []

    @pytest.mark.parametrize("content_length", [100, None])
    def test_a_complete_download_is_installed(self, monkeypatch, isolated_models, content_length):
        serve(monkeypatch, b"x" * 100, content_length)

        download()

        assert (isolated_models / NAME).stat().st_size == 100

    def test_setup_script_rejects_a_dropped_connection(self, monkeypatch, isolated_models):
        serve(monkeypatch, b"x" * 50, content_length=100)

        assert setup_models.download("tiny", isolated_models) is False
        assert list(isolated_models.iterdir()) == []


class TestConcurrentDownloads:
    @pytest.mark.parametrize("second", ["tiny", "small"])
    def test_a_second_download_is_refused_and_the_first_completes(
        self, monkeypatch, isolated_models, second
    ):
        serve(monkeypatch, b"x" * 100, content_length=100)

        async def scenario():
            started, release = asyncio.Event(), asyncio.Event()

            async def hold(*_args):
                started.set()
                await release.wait()

            first = asyncio.create_task(ModelManager.download_model_async("tiny", hold))
            await started.wait()
            with pytest.raises(RuntimeError, match="already"):
                await ModelManager.download_model_async(second, no_progress)
            release.set()
            await first

        asyncio.run(scenario())

        assert (isolated_models / NAME).stat().st_size == 100

    def test_a_new_download_is_allowed_after_a_cancelled_one(self, monkeypatch, isolated_models):
        monkeypatch.setattr(model_manager, "DOWNLOAD_BLOCK_SIZE", 10)
        serve(monkeypatch, b"x" * 100, content_length=100)

        async def cancel(*_args):
            ModelManager.cancel_download()

        with pytest.raises(DownloadCancelled):
            asyncio.run(ModelManager.download_model_async("tiny", cancel))
        download()

        assert ModelManager.is_downloaded("tiny")


class TestBundledCheckpoints:
    """Portable and offline builds ship weights next to the executable."""

    @pytest.fixture
    def bundled(self, tmp_path, monkeypatch):
        folder = tmp_path / "app" / "checkpoints"
        folder.mkdir(parents=True)
        (folder / NAME).write_bytes(b"x" * 100)
        monkeypatch.setenv("ROTOFOX_APP_DIR", str(folder.parent))
        return folder

    def test_is_found_without_moving_the_download_folder(self, bundled, isolated_models):
        assert ModelManager.is_downloaded("tiny")
        assert ModelManager.checkpoint_path("tiny") == bundled / NAME
        assert ModelManager.get_checkpoints_dir() == isolated_models

    def test_is_found_when_the_user_chose_another_folder(self, bundled, tmp_path):
        ModelManager.save_config(str(tmp_path / "mine"))

        assert ModelManager.checkpoint_path("tiny") == bundled / NAME
        assert ModelManager.get_checkpoints_dir() == tmp_path / "mine"

    def test_the_users_own_copy_wins(self, bundled, isolated_models):
        (isolated_models / NAME).write_bytes(b"y" * 100)

        assert ModelManager.checkpoint_path("tiny") == isolated_models / NAME

    def test_is_listed_as_installed(self, bundled):
        tiny = next(m for m in ModelManager.get_system_info()["models"] if m["id"] == "tiny")

        assert tiny["downloaded"] is True
        assert tiny["partial"] is False
