"""Behavior tests for device services and edge conditions measured by S5."""
import asyncio
from types import SimpleNamespace

import numpy as np
import pytest

import app.alerting.sound_player as sound_mod
import app.capture.camera as camera_mod
from app.alerting.alert_queue import AlertQueue
from app.alerting.sound_player import SoundPlayer
from app.analysis.severity import (
    alert_for_event,
    build_event_dict,
    category_for_event,
    severity_for_event,
)
from app.capture.camera import Camera, CameraError
from app.common.models import AlertCode, DeviceConfig, SoundPattern
from app.sync.connectivity import ConnectivityMonitor


def test_camera_opens_reads_changes_resolution_and_releases(monkeypatch):
    class Capture:
        def __init__(self):
            self.settings = []
            self.released = False

        def isOpened(self):
            return True

        def set(self, key, value):
            self.settings.append((key, value))

        def read(self):
            return True, np.zeros((4, 6, 3), dtype=np.uint8)

        def release(self):
            self.released = True

    cap = Capture()
    monkeypatch.setattr(camera_mod.cv2, "VideoCapture", lambda *args: cap)

    async def scenario():
        camera = Camera((640, 360), 24)
        await camera.start()
        frame = await camera.read_frame()
        assert frame.shape == (4, 6, 3)
        await camera.set_resolution((800, 600))
        assert camera.config.resolution == (800, 600)
        await camera.stop()
        assert cap.released is True
        assert camera._cap is None

    asyncio.run(scenario())
    assert len(cap.settings) >= 6


def test_camera_rejects_unopened_capture_and_invalid_frames(monkeypatch):
    class ClosedCapture:
        def isOpened(self):
            return False

        def set(self, *args):
            pass

        def read(self):
            return False, None

        def release(self):
            pass

    monkeypatch.setattr(camera_mod.cv2, "VideoCapture", lambda *args: ClosedCapture())

    async def scenario():
        with pytest.raises(CameraError, match="abrir"):
            await Camera().start()

        camera = Camera()
        camera._cap = ClosedCapture()
        camera._running = True
        with pytest.raises(CameraError, match="frames válidos"):
            await camera._verify_camera()
        assert await camera.read_frame() is None
        await camera.set_resolution((320, 240))
        await camera.stop()

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(camera_mod.asyncio, "sleep", no_wait)
    asyncio.run(scenario())


def test_connectivity_monitor_handles_failures_and_recovery_callbacks():
    class Backend:
        online = False

        async def healthcheck(self):
            if self.online == "error":
                raise RuntimeError("network")
            return self.online

    backend = Backend()
    callbacks = []
    monitor = ConnectivityMonitor(backend, interval_sec=2, on_online=lambda: callbacks.append("up"))
    assert monitor.interval_sec == 5
    assert asyncio.run(monitor.check_once()) is False
    backend.online = True
    assert asyncio.run(monitor.check_once()) is True
    assert callbacks == ["up"]
    backend.online = "error"
    assert asyncio.run(monitor.check_once()) is False


def test_connectivity_sync_and_async_callbacks_are_supported():
    calls = []

    class Backend:
        async def healthcheck(self):
            return True

        def healthcheck_sync(self):
            return True

    async def callback():
        calls.append("async")

    monitor = ConnectivityMonitor(Backend(), on_online=callback)
    monitor.online = False
    async def scenario():
        monitor.online = False
        assert monitor.check_once_sync() is True
        await asyncio.sleep(0)
        assert calls == ["async"]
        monitor.online = False
        assert await monitor.check_once() is True
        assert calls == ["async", "async"]

    asyncio.run(scenario())


def test_alert_queue_prioritizes_fifo_and_reports_drops():
    queue = AlertQueue(maxsize=2)
    queue.enqueue_nowait("low", "AS-01", rank=0)
    queue.enqueue_nowait("first-high", "AS-04", rank=4)
    queue.enqueue_nowait("second-high", "AS-03", rank=4)
    assert queue.dropped == 1
    assert [item.pattern for item in queue._pending] == ["first-high", "second-high"]
    queue.configure("invalid")
    assert queue.maxsize == 2


def test_alert_queue_worker_and_drain_keep_running_after_player_error():
    class Player:
        def __init__(self):
            self.played = []

        async def play(self, pattern):
            if pattern == "bad":
                raise RuntimeError("device unavailable")
            self.played.append(pattern)

    async def scenario():
        queue = AlertQueue(maxsize=3)
        queue.enqueue_nowait("bad", "AS-01")
        queue.enqueue_nowait("good", "AS-02")
        player = Player()
        assert await queue.drain_now(player) == 1
        assert player.played == ["good"]
        await queue.start(player)
        queue.enqueue_nowait("worker", "AS-03")
        await queue._queue.join()
        await queue.stop()
        assert queue.played == 2

    asyncio.run(scenario())


def test_sound_player_volume_audio_generation_and_simpleaudio(monkeypatch):
    config = DeviceConfig(volume_scale=0.5)
    player = SoundPlayer(config)
    pattern = SoundPattern(AlertCode.AS_09, 440, 0.02, repetitions=2,
                           interval_sec=0.01, volume=0.8)
    assert player.effective_volume(pattern) == pytest.approx(0.4)
    assert player._calc_total_duration(pattern) == pytest.approx(0.05)
    assert player._calc_total_duration(SoundPattern(AlertCode.AS_01, 440, 0.02, loop=True)) == pytest.approx(1.02)
    audio = player._build_audio_numpy(pattern)
    assert audio.size > 0
    assert float(np.max(np.abs(audio))) <= 0.64

    calls = []

    class Playback:
        def wait_done(self):
            calls.append("wait")

    class Wave:
        def __init__(self, data, channels, width, rate):
            calls.append((channels, width, rate, len(data)))

        def play(self):
            return Playback()

    monkeypatch.setattr(sound_mod, "HAS_SIMPLEAUDIO", True)
    monkeypatch.setattr(sound_mod, "sa", SimpleNamespace(WaveObject=Wave))
    monkeypatch.setattr(player, "_build_audio_numpy", lambda _pattern: np.array([0.1], dtype=np.float32))
    monkeypatch.setattr(player, "_use_winsound", False)
    asyncio.run(player._play_simpleaudio(pattern))
    assert calls == [(1, 2, 44100, 2), "wait"]


def test_sound_player_handles_no_audio_and_winsound(monkeypatch):
    player = SoundPlayer(DeviceConfig(volume_scale=0))
    pattern = SoundPattern(AlertCode.AS_09, 440, 0.001, repetitions=2)
    assert player.effective_volume(pattern) == pytest.approx(0.4)  # zero falls back to default scale
    monkeypatch.setattr(sound_mod, "HAS_SIMPLEAUDIO", False)
    monkeypatch.setattr(player, "_use_winsound", False)
    asyncio.run(player._play_simpleaudio(pattern))

    beeps = []
    monkeypatch.setattr(sound_mod, "HAS_WINSOUND", True)
    monkeypatch.setattr(sound_mod, "winsound", SimpleNamespace(Beep=lambda f, d: beeps.append((f, d))), raising=False)
    monkeypatch.setattr(player, "_use_winsound", True)
    asyncio.run(player._play_winsound(pattern))
    assert beeps == [(440, 1), (700, 1)]


def test_sound_player_stops_active_playback():
    class Playback:
        def __init__(self):
            self.stopped = False

        def is_playing(self):
            return True

        def stop(self):
            self.stopped = True

    player = SoundPlayer(DeviceConfig())
    playing = Playback()
    player._playing = playing
    asyncio.run(player.stop())
    assert playing.stopped is True
    assert player._playing is None


def test_severity_helpers_return_canonical_and_fallback_events():
    event = build_event_dict("EV-SOM-04", extra={"confidence": 0.9})
    assert event["severity"] == "SEVERA"
    assert event["alert_code"] == "AS-03"
    assert event["confidence"] == 0.9
    assert severity_for_event("missing") == "INFO"
    assert alert_for_event("missing") == AlertCode.AS_09
    assert category_for_event("missing") == "SISTEMA"
