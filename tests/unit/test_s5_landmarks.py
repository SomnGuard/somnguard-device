from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest

from app.analysis import landmarks as landmarks_module


class FakeLandmarker:
    def __init__(self, callback=None, error=None):
        self.callback = callback
        self.error = error
        self.closed = False

    def detect_async(self, image, timestamp_ms):
        if self.error:
            raise self.error
        if self.callback:
            self.callback(
                SimpleNamespace(face_landmarks=[]), image, timestamp_ms
            )

    def close(self):
        self.closed = True


def make_detector(landmarker=None):
    detector = landmarks_module.LandmarkDetector.__new__(
        landmarks_module.LandmarkDetector
    )
    detector._landmarker = landmarker or FakeLandmarker()
    detector._latest_result = None
    detector._initialized = True
    detector._detect_timeouts = 0
    detector.model_path = "model.task"
    detector.max_num_faces = 1
    detector.min_detection_confidence = 0.5
    detector.min_tracking_confidence = 0.5
    return detector


def test_get_key_points_returns_named_landmark_slices():
    points = np.arange(468 * 3, dtype=np.float32).reshape(468, 3)

    result = landmarks_module.get_key_points(points)

    assert set(result) == {
        "left_eye", "right_eye", "mouth", "nose_tip", "chin",
        "left_ear", "right_ear", "forehead",
    }
    np.testing.assert_array_equal(result["left_eye"], points[[33, 160, 158, 133, 153, 144]])
    np.testing.assert_array_equal(result["mouth"], points[[61, 13, 82, 291, 87, 14]])
    assert result["nose_tip"].shape == (1, 3)
    assert result["chin"].shape == (1, 3)


def test_constructor_wraps_mediapipe_initialization_failure(monkeypatch):
    def fail(_options):
        raise OSError("missing model")

    monkeypatch.setattr(
        landmarks_module.mp.tasks.vision.FaceLandmarker,
        "create_from_options",
        fail,
    )

    with pytest.raises(RuntimeError, match="model.task"):
        landmarks_module.LandmarkDetector(model_path="model.task")


@pytest.mark.asyncio
async def test_process_skips_missing_or_empty_frame():
    detector = make_detector()

    assert await detector.process(None) is None
    assert await detector.process(np.empty((0, 0, 3), dtype=np.uint8)) is None


@pytest.mark.asyncio
async def test_process_returns_face_landmarks_and_pixel_bounds():
    detector = make_detector()
    face = [
        SimpleNamespace(x=0.1, y=0.2, z=0.0),
        SimpleNamespace(x=0.8, y=0.7, z=0.1),
        SimpleNamespace(x=0.4, y=0.5, z=-0.1),
    ]

    def detect(image, timestamp_ms):
        detector._result_callback(
            SimpleNamespace(face_landmarks=[face]), image, timestamp_ms
        )

    detector._landmarker = FakeLandmarker()
    detector._landmarker.detect_async = detect
    frame = np.zeros((100, 200, 3), dtype=np.uint8)

    result = await detector.process(frame)

    assert result is not None
    assert result.landmarks.shape == (3, 3)
    assert result.bbox == (20, 20, 140, 50)
    assert result.image_shape == (100, 200)
    assert detector._detect_timeouts == 0


@pytest.mark.asyncio
async def test_process_returns_none_when_no_face_is_detected():
    detector = make_detector()

    result = await detector.process(np.zeros((16, 16, 3), dtype=np.uint8))

    assert result is None


@pytest.mark.asyncio
async def test_process_handles_detector_exception():
    detector = make_detector(FakeLandmarker(error=RuntimeError("detector failed")))

    result = await detector.process(np.zeros((16, 16, 3), dtype=np.uint8))

    assert result is None


@pytest.mark.asyncio
async def test_process_recreates_after_timeout_streak(monkeypatch):
    detector = make_detector()
    detector._detect_timeouts = 4
    recreate = AsyncMock()
    detector._recreate_landmarker = recreate
    original_wait_for = asyncio.wait_for

    async def timeout(awaitable, timeout):
        if isinstance(awaitable, asyncio.Future):
            awaitable.cancel()
        elif hasattr(awaitable, "close"):
            awaitable.close()
        raise TimeoutError

    monkeypatch.setattr(landmarks_module.asyncio, "wait_for", timeout)

    result = await detector.process(np.zeros((16, 16, 3), dtype=np.uint8))

    assert result is None
    assert detector._detect_timeouts == 0
    recreate.assert_awaited_once()
    monkeypatch.setattr(landmarks_module.asyncio, "wait_for", original_wait_for)


def test_close_and_safe_close_handle_present_missing_and_failing_landmarkers():
    detector = make_detector()
    detector.close()
    assert detector._landmarker.closed is True
    assert detector._initialized is False
    detector.close()

    landmarks_module.LandmarkDetector._safe_close(None)
    landmarks_module.LandmarkDetector._safe_close(object())

    failing = SimpleNamespace(close=lambda: (_ for _ in ()).throw(RuntimeError("closed")))
    landmarks_module.LandmarkDetector._safe_close(failing)
