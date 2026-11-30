"""HU-DEVICE-001 IT5: pipeline (AC-005/AC-006) + manager no bloqueante."""
import asyncio
from types import SimpleNamespace

import numpy as np

from app.analysis.pipeline import VisionPipeline


class _NoFace:
    async def process(self, frame):
        from app.analysis.detector import DetectionResult
        return DetectionResult(events=[], face_present=False, fov_ok=False, landmarks=None)

    async def load_model(self):
        pass

    def update_thresholds(self, th):
        pass


def _frame():
    return np.zeros((240, 320, 3), dtype=np.uint8)


def test_pipeline_no_face_no_crash_and_metrics():
    async def go():
        p = VisionPipeline({})
        p.obstruction._landmark_detector = _NoFace()
        # Evitar cargar modelo real: stub ya puesto vía _landmark_detector

        async def stub_process(frame):
            return await _NoFace().process(frame)
        p.obstruction.process = stub_process
        r = await p.process(_frame())
        assert r.events == []
        assert r.metrics["within_budget"] is True
        assert r.metrics["capture_to_validated_sec"] < 2.0
    asyncio.run(go())


def test_pipeline_latency_budget():
    async def go():
        p = VisionPipeline({"frame_budget_sec": 2.0})
        p.obstruction._landmark_detector = _NoFace()

        async def slow(frame):
            await asyncio.sleep(0.01)
            return await _NoFace().process(frame)
        p.obstruction.process = slow
        import time
        t0 = time.monotonic()
        r = await p.process(_frame(), capture_time=t0)
        assert r.metrics["process_sec"] < 2.0
    asyncio.run(go())


def test_pipeline_fallback_as09_on_subfailure():
    async def go():
        p = VisionPipeline({})
        async def boom(frame):
            raise RuntimeError("modelo roto")
        p.obstruction.process = boom
        r1 = await p.process(_frame())
        assert any(e["alert_code"] == "AS-09" for e in r1.events)
        r2 = await p.process(_frame())  # cooldown 30s: no repite
        assert r2.events == []
    asyncio.run(go())


def test_manager_handle_result_nonblocking():
    import time as _t

    import app.device.manager as mm
    from app.common.models import DeviceConfig, DeviceIdentity, DeviceState
    from app.monitoring.presence import PresenceMonitor

    class FakeSound:
        def __init__(self):
            self.played = []

        async def play(self, pattern):
            self.played.append(pattern)

        def update_config(self, c):
            pass

    async def go():
        mgr = mm.DeviceManager.__new__(mm.DeviceManager)
        from app.device.manager import DeviceContext
        mgr.ctx = DeviceContext(identity=DeviceIdentity(serial_number="S", firmware_version="F"),
                                config=DeviceConfig(), env_config={},
                                presence=PresenceMonitor(), sound_player=FakeSound(),
                                boot_start_monotonic=_t.monotonic(),
                                current_state=DeviceState.ACTIVO)
        mgr._shutdown = asyncio.Event()
        mgr._tasks = []
        from app.analysis.detector import DetectionResult
        res = DetectionResult(events=[{"alert_code": "AS-01", "message": "x",
                                       "event_type_id": "EV-SOM-01"}],
                              face_present=True, fov_ok=True)
        await mgr._handle_detection_result(res)
        await asyncio.sleep(0.05)  # background task suena sin bloquear
        assert len(mgr.ctx.sound_player.played) == 1
    asyncio.run(go())


def test_pipeline_skips_empty_and_scheduled_frames():
    async def go():
        pipe = VisionPipeline({})
        assert (await pipe.process(None)).events == []
        pipe._skip_next = 1
        skipped = await pipe.process(_frame())
        assert skipped.metrics["skipped"] is True
        assert pipe._skip_next == 0

    asyncio.run(go())


def test_pipeline_stops_after_obstruction_failure_and_throttles_fallback():
    async def go():
        pipe = VisionPipeline({})

        async def fail(_frame):
            raise RuntimeError("landmarker failed")

        pipe.obstruction.process = fail
        first = await pipe.process(_frame(), capture_time=100.0)
        second = await pipe.process(_frame(), capture_time=101.0)
        assert first.metrics["error"] is True
        assert first.events[0]["event_type_id"] == "EV-SYS-02"
        assert second.events == []

    asyncio.run(go())


def test_pipeline_returns_obstruction_events_when_no_face_found():
    async def go():
        pipe = VisionPipeline({})

        async def no_face(_frame):
            return SimpleNamespace(events=[{"event_type_id": "EV-SYS-01"}],
                                   face_present=False, fov_ok=False, landmarks=None)

        pipe.obstruction.process = no_face
        result = await pipe.process(_frame())
        assert result.events == [{"event_type_id": "EV-SYS-01"}]
        assert result.face_present is False

    asyncio.run(go())


def test_pipeline_runs_sensors_when_face_and_field_of_view_are_valid():
    async def go():
        pipe = VisionPipeline({})
        landmarks = object()

        async def obstruction(_frame):
            return SimpleNamespace(events=[], face_present=True, fov_ok=True,
                                   landmarks=landmarks)

        pipe.obstruction.process = obstruction
        pipe.somnolence.process_landmarks = lambda *_args: [{"event_type_id": "EV-SOM-01"}]
        pipe.distraction.gaze.from_landmarks = lambda _lm: (True, 0.4, 0.2)
        pipe.distraction.phone.detect = lambda _frame: (True, 0.9)
        pipe.distraction.movement_est.update = lambda _frame: True
        pipe.distraction.update = lambda *_args, **_kwargs: [{"event_type_id": "EV-DIS-01"}]
        pipe.seatbelt.vision = SimpleNamespace(
            detect=lambda _frame: (True, True, 0.9), available=True)
        pipe.seatbelt.update = lambda *_args: [{"event_type_id": "EV-SEC-01"}]
        result = await pipe.process(_frame())
        assert [event["event_type_id"] for event in result.events] == [
            "EV-SOM-01", "EV-DIS-01", "EV-SEC-01"
        ]
        assert result.face_present is True
        assert result.fov_ok is True

    asyncio.run(go())


def test_pipeline_runs_gaze_without_field_of_view_and_tolerates_optional_errors():
    async def go():
        pipe = VisionPipeline({})
        async def obstruction(_frame):
            return SimpleNamespace(events=[], face_present=True,
                                   fov_ok=False, landmarks=object())

        pipe.obstruction.process = obstruction
        pipe.somnolence.process_landmarks = lambda *_args: (_ for _ in ()).throw(RuntimeError())
        pipe.distraction.gaze.from_landmarks = lambda _lm: (True, 0.6, 0.1)
        updates = []
        pipe.distraction.update = lambda *args, **kwargs: updates.append((args, kwargs)) or []
        pipe.seatbelt.vision = SimpleNamespace(
            detect=lambda _frame: (_ for _ in ()).throw(RuntimeError()),
            available=True,
        )
        result = await pipe.process(_frame())
        assert result.events == []
        assert len(updates) == 1
        assert updates[0][1]["gaze_yaw"] == 0.6

    asyncio.run(go())


def test_pipeline_downscales_and_falls_back_if_resize_fails(monkeypatch):
    import sys
    import types

    frame = np.zeros((200, 1280, 3), dtype=np.uint8)
    pipe = VisionPipeline({}, max_width=640)
    small, scale = pipe._downscale(frame)
    assert small.shape == (100, 640, 3)
    assert scale == 0.5
    cv2_stub = types.SimpleNamespace(resize=lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError()))
    monkeypatch.setitem(sys.modules, "cv2", cv2_stub)
    original, fallback_scale = pipe._downscale(frame)
    assert original is frame
    assert fallback_scale == 1.0


async def _async_result(value):
    return value
