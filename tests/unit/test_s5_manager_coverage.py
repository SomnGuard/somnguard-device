"""Focused unit coverage for device manager branches used in S5."""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest

import app.device.manager as manager_mod
from app.common.models import DeviceConfig, DeviceIdentity, DeviceState
from app.device.backend import BackendAuthError, BackendConflictError, BackendError
from app.device.manager import DeviceContext, DeviceManager
from app.monitoring.presence import PresenceMonitor


class FakeSound:
    def __init__(self):
        self.played = []
        self.updated = []

    async def play(self, pattern):
        self.played.append(pattern)

    def update_config(self, config):
        self.updated.append(config)


class FakeBackend:
    def __init__(self, *, config=None, heartbeat=None, error=None):
        self.config = config
        self.heartbeat_body = heartbeat or {"status": "DEVICE_ACTIVE"}
        self.error = error
        self.sync_args = None

    async def fetch_config(self, *_args):
        if self.error:
            raise self.error
        return self.config

    async def self_register(self, *_args):
        if self.error:
            raise self.error
        return True, {
            "deviceId": "device-2", "status": "DEVICE_REGISTERED",
            "apiKey": "key-2", "claimCode": "claim-2",
        }

    @staticmethod
    def parse_self_register(body, _created):
        return {
            "device_id": body.get("deviceId"),
            "api_key": body.get("apiKey"),
            "status": body.get("status"),
        }

    async def heartbeat(self, *_args):
        if self.error:
            raise self.error
        return self.heartbeat_body

    def parse_heartbeat(self, body):
        return body


def make_manager(tmp_path, monkeypatch, *, state=DeviceState.REGISTRADO,
                 credentials=True, backend=None):
    monkeypatch.setenv("SOMNGUARD_DATA_DIR", str(tmp_path))
    identity = DeviceIdentity(
        serial_number="S5-DEVICE", firmware_version="1.0.0",
        device_id="device-1" if credentials else None,
        api_key="test-key" if credentials else None,
        state=state,
    )
    ctx = DeviceContext(
        identity=identity,
        config=DeviceConfig(),
        env_config={"api_url": "http://test", "provision_token": ""},
        backend=backend or FakeBackend(),
        current_state=state,
        boot_start_monotonic=time.monotonic(),
        presence=PresenceMonitor(),
        sound_player=FakeSound(),
    )
    manager = DeviceManager.__new__(DeviceManager)
    manager.ctx = ctx
    manager._shutdown = asyncio.Event()
    manager._tasks = []
    manager._last_priority_alert = None
    return manager


def run(coro):
    return asyncio.run(coro)


def test_edge_sync_initializes_local_buffer(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    manager._init_edge_sync()
    assert manager.ctx.buffer is not None
    assert manager.ctx.sync_engine is not None
    assert manager.ctx.connectivity is not None


def test_edge_sync_falls_back_when_buffer_cannot_open(tmp_path, monkeypatch):
    from app.storage import buffer as buffer_module

    def fail(_path):
        raise OSError("disk unavailable")

    monkeypatch.setattr(buffer_module, "EventBuffer", fail)
    manager = make_manager(tmp_path, monkeypatch)
    manager._init_edge_sync()
    assert manager.ctx.buffer is None
    assert manager.ctx.sync_engine is None
    assert manager.ctx.connectivity is None


def test_reconnected_resets_sync_backoff(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    calls = []
    manager.ctx.sync_engine = SimpleNamespace(_register_success=lambda: calls.append(True))
    manager._on_reconnected()
    assert calls == [True]


def test_reconnected_without_engine_is_safe(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    manager._on_reconnected()


def test_reconnected_ignores_engine_callback_failure(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)

    def fail():
        raise RuntimeError("engine not ready")

    manager.ctx.sync_engine = SimpleNamespace(_register_success=fail)
    manager._on_reconnected()


def test_constructor_builds_runtime_context_and_services(tmp_path, monkeypatch):
    identity = DeviceIdentity("S5-CONSTRUCTOR", "1.0.0")
    config = DeviceConfig()
    monkeypatch.setattr(manager_mod, "load_or_create_identity", lambda: identity)
    monkeypatch.setattr(manager_mod, "load_env_config", lambda: {"api_url": "http://local"})
    monkeypatch.setattr(manager_mod, "load_default_config", lambda: config)
    monkeypatch.setattr(manager_mod, "load_cached_remote", lambda value, _path: value)
    monkeypatch.setattr(manager_mod, "load_local_override", lambda value, _path: value)
    monkeypatch.setattr(manager_mod, "data_dir", lambda: tmp_path)
    manager = DeviceManager()
    assert manager.ctx.identity is identity
    assert manager.ctx.config is config
    assert manager.ctx.backend is not None
    assert manager.ctx.buffer is not None
    assert manager._escalation is not None
    assert manager._alert_queue is not None


def test_detector_failure_enters_degraded_mode(tmp_path, monkeypatch):
    class BrokenDetector:
        def __init__(self, _thresholds):
            pass

        async def load_model(self):
            raise RuntimeError("model missing")

    monkeypatch.setattr(manager_mod, "Detector", BrokenDetector)
    manager = make_manager(tmp_path, monkeypatch)
    run(manager._init_detector())
    assert manager.ctx.detect_available is False
    assert manager.ctx.last_detector_retry > 0
    assert manager.ctx.sound_player.played


def test_initialize_runs_ordered_phases_and_marks_running(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    phases = []

    monkeypatch.setattr(manager_mod, "SoundPlayer", lambda _config: manager.ctx.sound_player)
    async def start_queue(_sound_player):
        raise RuntimeError("worker starts after the loop is ready")

    manager._alert_queue = SimpleNamespace(start=start_queue)
    monkeypatch.setattr(manager, "_configure_alerting", lambda: None)

    async def timed(name, _coro):
        phases.append(name)

    monkeypatch.setattr(manager, "_timed", timed)
    run(manager.initialize())
    assert phases == ["cámara", "modelo visión", "presencia", "registro", "chequeo inicial"]
    assert manager.ctx.running is True


def test_timed_runs_async_phase(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    seen = []

    async def phase(value):
        seen.append(value)

    run(manager._timed("test", phase, 7))
    assert seen == [7]


def test_timed_logs_and_propagates_phase_exception(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)

    async def fail():
        raise RuntimeError("phase failed")

    with pytest.raises(RuntimeError, match="phase failed"):
        run(manager._timed("test", fail))


def test_detector_loads_models_and_pipeline(tmp_path, monkeypatch):
    class GoodDetector:
        def __init__(self, _thresholds):
            self.loaded = False

        async def load_model(self):
            self.loaded = True

        def update_thresholds(self, _thresholds):
            pass

    class GoodPipeline:
        def __init__(self, _thresholds):
            self.models_status = "ready"
            self.obstruction = None

        def update_thresholds(self, _thresholds):
            pass

        async def load_models(self):
            self.loaded = True

    monkeypatch.setattr(manager_mod, "Detector", GoodDetector)
    monkeypatch.setattr(manager_mod, "VisionPipeline", GoodPipeline)
    monkeypatch.setattr(manager_mod, "HAS_PIPELINE", True)
    manager = make_manager(tmp_path, monkeypatch)
    run(manager._init_detector())
    assert manager.ctx.detect_available is True
    assert manager.ctx.pipeline.loaded is True
    assert manager.ctx.pipeline.obstruction is manager.ctx.detector


def test_detector_pipeline_failure_keeps_detector_available(tmp_path, monkeypatch):
    class GoodDetector:
        def __init__(self, _thresholds):
            pass

        async def load_model(self):
            pass

        def update_thresholds(self, _thresholds):
            pass

    class BrokenPipeline:
        def __init__(self, _thresholds):
            pass

        def update_thresholds(self, _thresholds):
            pass

        async def load_models(self):
            raise RuntimeError("secondary model unavailable")

    monkeypatch.setattr(manager_mod, "Detector", GoodDetector)
    monkeypatch.setattr(manager_mod, "VisionPipeline", BrokenPipeline)
    monkeypatch.setattr(manager_mod, "HAS_PIPELINE", True)
    manager = make_manager(tmp_path, monkeypatch)
    run(manager._init_detector())
    assert manager.ctx.detect_available is True
    assert manager.ctx.pipeline is None


@pytest.mark.parametrize("faces,fov_bad,expected_state", [
    (True, False, DeviceState.ACTIVO),
    (True, True, DeviceState.ACTIVO),
    (False, False, DeviceState.ACTIVO),
])
def test_initial_face_check_sets_state_and_obstruction_timer(
        tmp_path, monkeypatch, faces, fov_bad, expected_state):
    from types import SimpleNamespace

    class Camera:
        async def read_frame(self):
            return object()

    class Detector:
        _obstruction_start_time = None
        _alert_stage = 0

        async def detect_face_only(self, _frame):
            return faces

        async def process(self, _frame):
            return SimpleNamespace(fov_ok=not fov_bad)

    manager = make_manager(tmp_path, monkeypatch)
    manager.ctx.camera = Camera()
    manager.ctx.detector = Detector()
    manager.ctx.detect_available = True
    transitions = []

    async def transition(state):
        transitions.append(state)

    monkeypatch.setattr(manager, "_transition_to", transition)
    run(manager._initial_face_check())
    assert transitions == [expected_state]
    if not faces or fov_bad:
        assert manager.ctx.detector._obstruction_start_time is not None
    else:
        assert manager.ctx.detector._obstruction_start_time is None


def test_initial_face_check_with_no_frames_starts_timer(tmp_path, monkeypatch):
    class Camera:
        async def read_frame(self):
            return None

    class Detector:
        _obstruction_start_time = None
        _alert_stage = 0

    manager = make_manager(tmp_path, monkeypatch)
    manager.ctx.camera = Camera()
    manager.ctx.detector = Detector()
    manager.ctx.detect_available = True
    transitions = []

    async def transition(state):
        transitions.append(state)

    monkeypatch.setattr(manager, "_transition_to", transition)
    run(manager._initial_face_check())
    assert transitions == [DeviceState.ACTIVO]
    assert manager.ctx.detector._obstruction_start_time is not None


def test_register_device_returns_when_identity_already_has_credentials(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    run(manager._register_device())
    assert manager.ctx.backend_available is True


def test_register_device_saves_new_credentials(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, credentials=False,
                           backend=FakeBackend())
    manager.ctx.env_config["provision_token"] = "provision-token"
    monkeypatch.setattr(manager_mod, "save_credentials", lambda identity, device_id, key:
                        DeviceIdentity(identity.serial_number, identity.firmware_version,
                                       device_id=device_id, api_key=key))
    run(manager._register_device())
    assert manager.ctx.identity.device_id == "device-2"
    assert manager.ctx.backend_available is True


@pytest.mark.parametrize("error", [
    BackendAuthError("bad token"),
    BackendConflictError("duplicate serial"),
    BackendError("network unavailable"),
])
def test_registration_failures_fall_back_to_local_mode(tmp_path, monkeypatch, error):
    manager = make_manager(tmp_path, monkeypatch, credentials=False,
                           backend=FakeBackend(error=error))
    manager.ctx.env_config["provision_token"] = "provision-token"
    monkeypatch.setattr(manager_mod, "SELF_REGISTER_BOOT_ATTEMPTS", 1)
    run(manager._register_device())
    assert manager.ctx.identity.device_id == "local-S5-DEVICE"
    assert manager.ctx.backend_available is False


def test_registration_invalid_response_falls_back_to_local_mode(tmp_path, monkeypatch):
    class InvalidBackend(FakeBackend):
        async def self_register(self, *_args):
            return False, {"status": "DEVICE_REGISTERED"}

    manager = make_manager(tmp_path, monkeypatch, credentials=False,
                           backend=InvalidBackend())
    manager.ctx.env_config["provision_token"] = "provision-token"
    run(manager._register_device())
    assert manager.ctx.identity.device_id == "local-S5-DEVICE"


def test_transition_to_active_resets_detector_and_pipeline(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, state=DeviceState.ESPERA)
    resets = []
    observation = SimpleNamespace(reset_obstruction=lambda: resets.append("pipeline"))
    manager.ctx.detector = SimpleNamespace(reset_obstruction=lambda: resets.append("detector"))
    manager.ctx.pipeline = SimpleNamespace(obstruction=observation)
    monkeypatch.setattr(manager_mod, "update_state", lambda identity, _state: identity)
    run(manager._transition_to(DeviceState.ACTIVO))
    assert manager.ctx.current_state == DeviceState.ACTIVO
    assert resets == ["detector", "pipeline"]


def test_transition_to_same_state_is_noop(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, state=DeviceState.ACTIVO)
    monkeypatch.setattr(manager_mod, "update_state", lambda *_args: pytest.fail("unexpected persistence"))
    run(manager._transition_to(DeviceState.ACTIVO))


def test_retry_detector_obeys_cooldown_and_recovers(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    manager.ctx.last_detector_retry = time.monotonic()
    run(manager._maybe_retry_detector())
    assert manager.ctx.detect_available is False

    class Detector:
        async def load_model(self):
            pass

    manager.ctx.last_detector_retry = 0
    manager.ctx.detector = Detector()
    run(manager._maybe_retry_detector())
    assert manager.ctx.detect_available is True


def test_retry_detector_handles_model_failure(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)

    class Detector:
        async def load_model(self):
            raise RuntimeError("not ready")

    manager.ctx.last_detector_retry = 0
    manager.ctx.detector = Detector()
    run(manager._maybe_retry_detector())
    assert manager.ctx.detect_available is False
    assert manager.ctx.last_detector_retry > 0


def test_obstruction_pause_notifies_once_while_offline(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, state=DeviceState.OFFLINE)
    manager.ctx.detector = SimpleNamespace(needs_detection_pause=True, _alert_stage=2)
    run(manager._check_obstruction_pause())
    assert manager.ctx.detector._alert_stage == 3
    assert manager.ctx.sound_player.played


def test_sleep_interruptible_stops_when_shutdown_is_set(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    manager._shutdown.set()
    run(manager._sleep_interruptible(10))


def test_heartbeat_loop_sends_immediate_heartbeat(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    calls = []

    async def heartbeat():
        calls.append(True)

    async def stop_after_initial(_seconds):
        manager.ctx.running = False

    monkeypatch.setattr(manager, "_heartbeat_once", heartbeat)
    monkeypatch.setattr(manager, "_sleep_interruptible", stop_after_initial)
    manager.ctx.running = True
    run(manager._heartbeat_loop())
    assert calls == [True]


def test_maybe_background_register_waits_for_token_and_retry_window(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, credentials=False)
    calls = []

    async def register():
        calls.append(True)

    monkeypatch.setattr(manager, "_register_device", register)
    run(manager._maybe_background_register())
    assert calls == []
    manager.ctx.env_config["provision_token"] = "token"
    manager.ctx.last_register_attempt = time.monotonic()
    run(manager._maybe_background_register())
    assert calls == []
    manager.ctx.last_register_attempt = 0
    run(manager._maybe_background_register())
    assert calls == [True]


def test_heartbeat_payload_tolerates_disk_and_buffer_errors(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)

    def fail(_path):
        raise OSError("unavailable")

    monkeypatch.setattr(manager_mod.shutil, "disk_usage", fail)
    manager.ctx.buffer = SimpleNamespace(count_pending=lambda: (_ for _ in ()).throw(RuntimeError()))
    payload = manager._heartbeat_payload()
    assert payload.free_disk_pct == 100
    assert payload.pending_count == 0


def test_play_alert_background_swallows_sound_error(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)

    async def fail(_pattern):
        raise RuntimeError("audio unavailable")

    manager.ctx.sound_player.play = fail
    run(manager._play_alert_background(object(), "AS-09"))


def test_enqueue_events_without_data_directory_keeps_event_logical(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    calls = []

    async def enqueue(*args, **kwargs):
        calls.append((args, kwargs))
        return 1

    monkeypatch.setattr(manager_mod, "enqueue_events", enqueue)
    monkeypatch.setattr(manager_mod, "data_dir", lambda: (_ for _ in ()).throw(OSError("no dir")))
    assert run(manager._enqueue_events([{"event_type_id": "EV-1"}])) == 1
    assert calls[0][1]["data_directory"] is None


def test_stream_loop_delegates_to_publisher(tmp_path, monkeypatch):
    import sys
    import types

    module = types.ModuleType("app.streaming.publisher")
    calls = []

    async def stream(ctx):
        calls.append(ctx)

    module.run_stream_loop = stream
    monkeypatch.setitem(sys.modules, "app.streaming.publisher", module)
    manager = make_manager(tmp_path, monkeypatch)
    run(manager._stream_loop())
    assert calls == [manager.ctx]


def test_presence_timeout_uses_default_when_invalid(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    manager.ctx.config.detection_thresholds["face_absence_timeout_sec"] = "invalid"
    run(manager._init_presence())
    assert manager.ctx.presence.timeout_sec == 30


def test_presence_callback_without_running_loop_is_safe(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, state=DeviceState.ESPERA)
    manager._on_presence_change(True)
    assert manager.ctx.current_state == DeviceState.ESPERA


def test_initial_face_check_degrades_without_camera(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    manager.ctx.camera = None
    manager.ctx.detector = None
    manager.ctx.detect_available = False
    transitions = []

    async def transition(state):
        transitions.append(state)

    monkeypatch.setattr(manager, "_transition_to", transition)
    run(manager._initial_face_check())
    assert transitions == [DeviceState.ESPERA]
    assert manager.ctx.sound_player.played


def test_registration_without_token_uses_local_mode(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, credentials=False)
    run(manager._register_device())
    assert manager.ctx.identity.device_id == "local-S5-DEVICE"
    assert manager.ctx.backend_available is False


def test_config_pull_skips_without_credentials(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, credentials=False)
    assert run(manager._pull_remote_config("test")) is False


@pytest.mark.parametrize("error", [BackendAuthError("401"), BackendError("network")])
def test_config_pull_handles_backend_errors(tmp_path, monkeypatch, error):
    manager = make_manager(tmp_path, monkeypatch, backend=FakeBackend(error=error))
    assert run(manager._pull_remote_config("test")) is False


def test_config_pull_handles_empty_response(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, backend=FakeBackend(config=None))
    assert run(manager._pull_remote_config("test")) is False


def test_config_pull_applies_changed_config_and_caches(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, backend=FakeBackend(config={"v": 2}))
    merged = SimpleNamespace(
        applied_config_version=0, detection_thresholds={}, sound_patterns={},
        event_sound_map={}, volume_scale=1.0, heartbeat_interval_sec=30,
        sync_interval_sec=30,
    )
    monkeypatch.setattr(manager_mod, "apply_remote_config", lambda _old, _remote: (merged, True))
    monkeypatch.setattr(manager_mod, "extract_config_version", lambda _remote: 2)
    reconfigured = []

    async def reconfigure():
        reconfigured.append(True)

    monkeypatch.setattr(manager, "_reconfigure_services", reconfigure)
    assert run(manager._pull_remote_config("test")) is True
    cache = json.loads((tmp_path / "device_config.cache.json").read_text(encoding="utf-8"))
    assert cache["config"] == {"v": 2}
    assert merged.applied_config_version == 2
    assert reconfigured == [True]


def test_config_pull_records_version_when_no_fields_change(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, backend=FakeBackend(config={"version": 3}))
    manager.ctx.config.applied_config_version = 3
    monkeypatch.setattr(manager_mod, "apply_remote_config", lambda old, _remote: (old, False))
    monkeypatch.setattr(manager_mod, "extract_config_version", lambda _remote: 3)
    assert run(manager._pull_remote_config("test")) is False
    assert manager.ctx.config.applied_config_version == 3
    assert manager.ctx.last_config_pull > 0


def test_cache_remote_config_writes_json(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    manager._cache_remote_config({"version": 4})
    parsed = json.loads((tmp_path / "device_config.cache.json").read_text(encoding="utf-8"))
    assert parsed["config"] == {"version": 4}
    assert parsed["pulled_at"]


def test_cache_remote_config_swallows_filesystem_error(tmp_path, monkeypatch):
    from pathlib import Path

    manager = make_manager(tmp_path, monkeypatch)

    def fail(*_args, **_kwargs):
        raise OSError("read-only filesystem")

    monkeypatch.setattr(Path, "mkdir", fail)
    manager._cache_remote_config({"version": 5})


def test_reconfigure_updates_services_and_camera(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    manager.ctx.config.detection_thresholds["face_absence_timeout_sec"] = 45
    calls = []
    manager.ctx.detector = SimpleNamespace(update_thresholds=lambda value: calls.append(("detector", value)))
    manager.ctx.pipeline = SimpleNamespace(update_thresholds=lambda value: calls.append(("pipeline", value)))
    manager.ctx.camera = SimpleNamespace(set_resolution=lambda value: _async_append(calls, ("camera", value)))
    run(manager._reconfigure_services())
    assert manager.ctx.presence.timeout_sec == 45.0
    assert manager.ctx.sound_player.updated == [manager.ctx.config]
    assert {name for name, _value in calls} == {"detector", "pipeline", "camera"}


def test_reconfigure_tolerates_optional_service_failures(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    manager.ctx.config.detection_thresholds["face_absence_timeout_sec"] = "invalid"
    manager.ctx.pipeline = SimpleNamespace(
        update_thresholds=lambda _value: (_ for _ in ()).throw(RuntimeError("pipeline")))
    manager.ctx.camera = None
    run(manager._reconfigure_services())


async def _async_append(values, value):
    values.append(value)


def test_enter_offline_saves_previous_operational_state(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, state=DeviceState.ACTIVO)
    transitions = []

    async def transition(state):
        transitions.append(state)
        manager.ctx.current_state = state

    monkeypatch.setattr(manager, "_transition_to", transition)
    run(manager._enter_offline("network"))
    assert manager.ctx.backend_available is False
    assert manager.ctx.pre_offline_state == DeviceState.ACTIVO
    assert transitions == [DeviceState.OFFLINE]


@pytest.mark.parametrize("face_present,expected", [(True, DeviceState.ACTIVO), (False, DeviceState.ESPERA)])
def test_recover_from_offline_uses_presence(tmp_path, monkeypatch, face_present, expected):
    manager = make_manager(tmp_path, monkeypatch, state=DeviceState.OFFLINE)
    if face_present:
        manager.ctx.presence.mark_present()
    else:
        manager.ctx.presence.mark_absent()
    transitions = []

    async def transition(state):
        transitions.append(state)

    monkeypatch.setattr(manager, "_transition_to", transition)
    run(manager._recover_from_offline())
    assert transitions == [expected]


def test_backend_status_imposes_suspend_state(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, state=DeviceState.ACTIVO)
    monkeypatch.setattr(manager_mod, "update_state", lambda identity, state: identity)
    manager._apply_backend_status("device_suspended")
    assert manager.ctx.current_state == DeviceState.SUSPENDIDO


def test_backend_unknown_status_is_ignored(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, state=DeviceState.ACTIVO)
    manager._apply_backend_status("new-status")
    manager._apply_backend_status(None)
    assert manager.ctx.current_state == DeviceState.ACTIVO


def test_sync_batch_returns_skip_without_engine(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    assert run(manager._do_sync_batch()) == {"synced": 0, "skipped": True}


def test_sync_batch_records_success_and_auth_data(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)

    class Engine:
        async def sync_once(self, device_id, api_key, **kwargs):
            self.args = (device_id, api_key, kwargs)
            return {"synced": 2}

    engine = Engine()
    manager.ctx.sync_engine = engine
    assert run(manager._do_sync_batch()) == {"synced": 2}
    assert manager.ctx.backend_available is True
    assert engine.args[0:2] == ("device-1", "test-key")


def test_sync_batch_converts_engine_error_to_result(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)

    class Engine:
        async def sync_once(self, *_args, **_kwargs):
            raise RuntimeError("db unavailable")

    manager.ctx.sync_engine = Engine()
    assert run(manager._do_sync_batch()) == {"synced": 0, "error": "db unavailable"}


def test_retention_purges_old_rows_and_evidence(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    calls = []

    class Buffer:
        def purge_old_failed(self, **kwargs):
            calls.append(("failed", kwargs))
            return 1

        def purge_old_evidence_files(self, path, **kwargs):
            calls.append(("evidence", path, kwargs))
            return 2

    manager.ctx.buffer = Buffer()
    run(manager._run_retention_if_due())
    assert manager.ctx.last_retention_monotonic > 0
    assert [row[0] for row in calls] == ["failed", "evidence"]


def test_storage_critical_alerts_and_purges(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    calls = []

    class Buffer:
        def purge_old_failed(self, **kwargs):
            calls.append("failed")

        def purge_old_evidence_files(self, *_args, **_kwargs):
            calls.append("evidence")

    manager.ctx.buffer = Buffer()
    monkeypatch.setattr(manager_mod.shutil, "disk_usage", lambda _path: SimpleNamespace(total=100, free=5))
    alerts = []

    async def alert():
        alerts.append(True)

    monkeypatch.setattr(manager, "_play_error_alert", alert)
    run(manager._check_storage_crit())
    assert calls == ["failed", "evidence"]
    assert alerts == [True]
    assert manager.ctx.last_storage_alert_monotonic > 0


def test_storage_critical_respects_alert_cooldown(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    manager.ctx.last_storage_alert_monotonic = time.monotonic()
    monkeypatch.setattr(manager_mod.shutil, "disk_usage", lambda _path: SimpleNamespace(total=100, free=5))
    alerts = []
    monkeypatch.setattr(manager, "_play_error_alert", lambda: _async_append(alerts, True))
    run(manager._check_storage_crit())
    assert alerts == []


def test_heartbeat_auth_failure_keeps_backend_reachable(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, backend=FakeBackend(error=BackendAuthError("401")))
    manager.ctx.backend_available = False
    run(manager._heartbeat_once())
    assert manager.ctx.backend_available is True


def test_heartbeat_backend_failure_enters_offline(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, state=DeviceState.ACTIVO,
                           backend=FakeBackend(error=BackendError("offline")))
    transitions = []

    async def transition(state):
        transitions.append(state)
        manager.ctx.current_state = state

    monkeypatch.setattr(manager, "_transition_to", transition)
    run(manager._heartbeat_once())
    assert manager.ctx.current_state == DeviceState.OFFLINE
    assert transitions == [DeviceState.OFFLINE]


def test_heartbeat_pending_config_triggers_pull(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, backend=FakeBackend(heartbeat={
        "status": "DEVICE_ACTIVE", "config_pending": True
    }))
    pulls = []

    async def pull(reason):
        pulls.append(reason)
        return True

    monkeypatch.setattr(manager, "_pull_remote_config", pull)
    run(manager._heartbeat_once())
    assert pulls == ["pending-flag"]


def test_shutdown_stops_services_and_cancels_tasks(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    stops = []

    class Queue:
        async def stop(self):
            stops.append("queue")

    class Camera:
        async def stop(self):
            stops.append("camera")

    manager._alert_queue = Queue()
    manager.ctx.camera = Camera()
    run(manager.shutdown())
    assert manager.ctx.running is False
    assert manager._shutdown.is_set()
    assert stops == ["queue", "camera"]


def test_capture_loop_processes_frame_in_active_state(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, state=DeviceState.ACTIVO)
    manager.ctx.running = True
    manager.ctx.detect_available = True
    manager.ctx.config.camera_fps = 10_000
    calls = []

    class Camera:
        async def read_frame(self):
            manager.ctx.running = False
            return "frame"

    class Detector:
        async def process(self, frame):
            calls.append(("process", frame))
            return SimpleNamespace(events=[], face_present=True, fov_ok=True, metrics={})

    manager.ctx.camera = Camera()
    manager.ctx.detector = Detector()
    manager.ctx.pipeline = None

    async def handle(_result, frame):
        calls.append(("handle", frame))

    async def check_obstruction():
        calls.append(("obstruction",))

    monkeypatch.setattr(manager, "_handle_detection_result", handle)
    monkeypatch.setattr(manager, "_check_obstruction_pause", check_obstruction)
    run(manager._capture_loop())
    assert calls == [("process", "frame"), ("handle", "frame"), ("obstruction",)]


def test_capture_loop_uses_face_only_in_wait_state(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, state=DeviceState.ESPERA)
    manager.ctx.running = True
    manager.ctx.detect_available = True
    manager.ctx.config.camera_fps = 10_000
    frames = []

    class Camera:
        async def read_frame(self):
            manager.ctx.running = False
            return "frame"

    class Detector:
        async def detect_face_only(self, frame):
            frames.append(frame)
            return True

    manager.ctx.camera = Camera()
    manager.ctx.detector = Detector()
    run(manager._capture_loop())
    assert frames == ["frame"]
    assert manager.ctx.presence.face_present is True


def test_capture_loop_handles_camera_exception(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, state=DeviceState.ACTIVO)
    manager.ctx.running = True
    manager.ctx.detect_available = True
    manager.ctx.config.camera_fps = 10_000

    class Camera:
        async def read_frame(self):
            manager.ctx.running = False
            raise RuntimeError("camera disconnected")

    manager.ctx.camera = Camera()
    run(manager._capture_loop())


def test_sync_loop_checks_storage_and_retention_without_credentials(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, credentials=False)
    manager.ctx.running = True
    calls = []

    async def storage_check():
        calls.append("storage")

    async def retention_check():
        calls.append("retention")
        manager.ctx.running = False

    async def interruptible_sleep(_seconds):
        return None

    monkeypatch.setattr(manager, "_check_storage_crit", storage_check)
    monkeypatch.setattr(manager, "_run_retention_if_due", retention_check)
    monkeypatch.setattr(manager, "_sleep_interruptible", interruptible_sleep)
    monkeypatch.setattr(manager_mod.asyncio, "sleep", _no_sleep)
    run(manager._sync_loop())
    assert calls == ["storage", "retention"]


async def _no_sleep(_seconds):
    return None


def test_retention_skips_recent_check(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)
    manager.ctx.last_retention_monotonic = time.monotonic()
    manager.ctx.buffer = SimpleNamespace(
        purge_old_failed=lambda **_kwargs: pytest.fail("recent retention should skip"))
    run(manager._run_retention_if_due())


def test_heartbeat_loop_tolerates_immediate_failure(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)

    async def fail():
        raise RuntimeError("offline")

    monkeypatch.setattr(manager, "_heartbeat_once", fail)
    manager.ctx.running = False
    run(manager._heartbeat_loop())


def test_configure_alerting_keeps_previous_values_on_invalid_thresholds(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch)

    class InvalidEscalation:
        def configure(self, *_args):
            raise ValueError("bad escalation settings")

    class InvalidQueue:
        def configure(self, *_args):
            raise TypeError("bad queue size")

    manager.ctx.config.detection_thresholds.update({
        "escalation_interval_sec": "bad", "alert_queue_max": "bad"
    })
    manager._escalation = InvalidEscalation()
    manager._alert_queue = InvalidQueue()
    manager._configure_alerting()


def test_transition_from_offline_records_backend_outage(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, state=DeviceState.OFFLINE)
    run(manager._enter_offline("still offline"))
    assert manager.ctx.backend_available is False
    assert manager.ctx.current_state == DeviceState.OFFLINE


def test_recovery_ignores_non_offline_state(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, state=DeviceState.ACTIVO)
    run(manager._recover_from_offline())
    assert manager.ctx.current_state == DeviceState.ACTIVO


def test_backend_status_persistence_failure_does_not_escape(tmp_path, monkeypatch):
    manager = make_manager(tmp_path, monkeypatch, state=DeviceState.ACTIVO)

    def fail(*_args):
        raise OSError("read-only")

    monkeypatch.setattr(manager_mod, "update_state", fail)
    manager._apply_backend_status("DEVICE_SUSPENDED")
    assert manager.ctx.current_state == DeviceState.SUSPENDIDO


def test_run_schedules_workers_and_shuts_down(tmp_path, monkeypatch):
    import app.common.watchdog as watchdog

    manager = make_manager(tmp_path, monkeypatch)
    manager._shutdown.set()
    monkeypatch.setattr(watchdog, "start_loop_watchdog", lambda: None)

    async def done():
        return None

    monkeypatch.setattr(manager, "_capture_loop", done)
    monkeypatch.setattr(manager, "_heartbeat_loop", done)
    monkeypatch.setattr(manager, "_sync_loop", done)
    monkeypatch.setattr(manager, "_stream_loop", done)
    run(manager.run())
    assert len(manager._tasks) == 4
    assert manager.ctx.running is False


@pytest.mark.parametrize("failure", ["camera", "other"])
def test_manager_main_exits_for_startup_errors(tmp_path, monkeypatch, failure):
    class FakeManager:
        async def initialize(self):
            if failure == "camera":
                raise manager_mod.CameraError("camera unavailable")
            raise RuntimeError("startup error")

        async def run(self):
            return None

    monkeypatch.setattr(manager_mod, "DeviceManager", FakeManager)
    with pytest.raises(SystemExit):
        run(manager_mod.main())


def test_app_entrypoint_calls_device_main(tmp_path, monkeypatch):
    import runpy

    calls = []

    async def device_main():
        calls.append("started")

    monkeypatch.setattr(manager_mod, "main", device_main)
    runpy.run_module("app.main", run_name="__main__")
    assert calls == ["started"]
