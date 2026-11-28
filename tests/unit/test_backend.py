"""AC-004/AC-007: contratos HTTP self-register / heartbeat / config (sin red real)."""
import io
import json
import urllib.error

import pytest

import app.device.backend as backend_mod
from app.device.backend import (
    BackendAuthError,
    BackendClient,
    BackendConflictError,
    BackendError,
    _redact_headers,
)

API = "http://backend-test:8000"


class FakeResponse:
    def __init__(self, payload, status=200):
        self._raw = json.dumps(payload).encode()
        self.status = status
        self.length = len(self._raw)

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _install_urlopen(monkeypatch, handler):
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["headers"] = dict(req.header_items())
        captured["body"] = req.data and json.loads(req.data.decode())
        return handler(captured)

    monkeypatch.setattr(backend_mod.urllib.request, "urlopen", fake_urlopen)
    return captured


def test_self_register_201_parses_secrets_once(monkeypatch):
    captured = _install_urlopen(monkeypatch, lambda c: FakeResponse({
        "deviceId": "11111111-2222-3333-4444-555555555555",
        "status": "DEVICE_REGISTERED",
        "apiKey": "key-una-sola-vez",
        "claimCode": "AAAA-BBBB-CCCC",
    }, status=201))
    client = BackendClient(API)
    created, body = client.self_register_sync("SER-1", "0.2.0", "tok", "idem-1")
    assert created is True
    assert captured["url"] == f"{API}/api/v1/devices/self-register"
    assert captured["method"] == "POST"
    assert captured["body"] == {"serialNumber": "SER-1", "firmwareVersion": "0.2.0"}
    parsed = BackendClient.parse_self_register(body, created)
    assert parsed == {"device_id": "11111111-2222-3333-4444-555555555555",
                      "status": "DEVICE_REGISTERED", "api_key": "key-una-sola-vez",
                      "claim_code": "AAAA-BBBB-CCCC", "created": True}


def test_self_register_200_retry_without_secrets(monkeypatch):
    _install_urlopen(monkeypatch, lambda c: FakeResponse({
        "deviceId": "11111111-2222-3333-4444-555555555555",
        "status": "DEVICE_REGISTERED",
        "apiKey": None,
        "claimCode": None,
    }, status=200))
    created, body = BackendClient(API).self_register_sync("SER-1", "0.2.0", "tok", "idem-1")
    assert created is False
    parsed = BackendClient.parse_self_register(body, created)
    assert parsed["api_key"] is None  # ADR-010: el reintento no reexpone la key
    assert parsed["device_id"] == "11111111-2222-3333-4444-555555555555"


def test_self_register_rejects_bad_token_without_leaking(monkeypatch):
    def handler(c):
        raise urllib.error.HTTPError(c["url"], 401, "Unauthorized", {}, io.BytesIO(b"{}"))

    _install_urlopen(monkeypatch, handler)
    with pytest.raises(BackendAuthError):
        BackendClient(API).self_register_sync("SER-1", "0.2.0", "tok-malo", "idem-1")


def test_self_register_duplicate_serial_conflict(monkeypatch):
    def handler(c):
        raise urllib.error.HTTPError(c["url"], 409, "Conflict", {}, io.BytesIO(b"{}"))

    _install_urlopen(monkeypatch, handler)
    with pytest.raises(BackendConflictError):
        BackendClient(API).self_register_sync("SER-1", "0.2.0", "otro-tok", "idem-2")


def test_heartbeat_sends_contract_and_headers(monkeypatch):
    captured = _install_urlopen(monkeypatch, lambda c: FakeResponse({
        "deviceId": "11111111-2222-3333-4444-555555555555",
        "status": "DEVICE_ACTIVE",
        "lastHeartbeatAt": "2026-09-07T00:00:00Z",
    }))
    body = BackendClient(API).heartbeat_sync(
        "11111111-2222-3333-4444-555555555555", "key",
        {"firmware_version": "0.2.0", "pending_count": 0, "free_disk_pct": 80, "uptime_s": 12})
    headers = {k.lower(): v for k, v in captured["headers"].items()}
    assert captured["url"].endswith("/api/v1/devices/11111111-2222-3333-4444-555555555555/heartbeat")
    assert headers["x-device-id"] == "11111111-2222-3333-4444-555555555555"
    assert headers["x-api-key"] == "key"
    assert captured["body"] == {"firmware_version": "0.2.0", "pending_count": 0,
                                "free_disk_pct": 80, "uptime_s": 12}
    assert BackendClient.parse_heartbeat(body)["status"] == "DEVICE_ACTIVE"


def test_heartbeat_network_error_is_backend_error(monkeypatch):
    def handler(c):
        raise urllib.error.URLError("red caída")

    _install_urlopen(monkeypatch, handler)
    with pytest.raises(BackendError):
        BackendClient(API).heartbeat_sync("id", "key", {})


def test_fetch_config_404_means_not_available(monkeypatch):
    def handler(c):
        raise urllib.error.HTTPError(c["url"], 404, "Not Found", {}, io.BytesIO(b"{}"))

    _install_urlopen(monkeypatch, handler)
    backend_mod.CONFIG_ENDPOINT_AVAILABLE = True
    assert BackendClient(API).fetch_config_sync("id", "key") is None
    backend_mod.CONFIG_ENDPOINT_AVAILABLE = True  # restaurar para otros tests


def test_secrets_never_logged():
    headers = {"X-Provision-Token": "tok", "X-API-Key": "key", "Idempotency-Key": "idem",
               "Content-Type": "application/json"}
    redacted = _redact_headers(headers)
    assert redacted["X-Provision-Token"] == "***"
    assert redacted["X-API-Key"] == "***"
    assert redacted["Idempotency-Key"] == "***"  # también se ofusca por defecto
    assert redacted["Content-Type"] == "application/json"


def test_fetch_config_rejects_unexpected_status(monkeypatch):
    def handler(c):
        raise urllib.error.HTTPError(c["url"], 500, "broken", {}, io.BytesIO(b"bad"))

    _install_urlopen(monkeypatch, handler)
    with pytest.raises(BackendError):
        BackendClient(API).fetch_config_sync("id", "key")


@pytest.mark.parametrize("status", [404, 409])
def test_stream_session_absent_returns_none(monkeypatch, status):
    def handler(c):
        raise urllib.error.HTTPError(c["url"], status, "absent", {}, io.BytesIO(b"{}"))

    _install_urlopen(monkeypatch, handler)
    assert BackendClient(API).get_stream_session_sync("id", "key") is None


def test_stream_session_success_returns_body(monkeypatch):
    captured = _install_urlopen(monkeypatch, lambda _c: FakeResponse({"sessionId": "s1"}))
    assert BackendClient(API).get_stream_session_sync("id", "key") == {"sessionId": "s1"}
    assert captured["url"].endswith("/devices/id/stream/session")


def test_healthcheck_maps_status_and_network_errors(monkeypatch):
    client = BackendClient(API)
    _install_urlopen(monkeypatch, lambda _c: FakeResponse({}, status=204))
    assert client.healthcheck_sync() is True
    _install_urlopen(monkeypatch, lambda _c: FakeResponse({}, status=503))
    assert client.healthcheck_sync() is False
    monkeypatch.setattr(backend_mod.urllib.request, "urlopen",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(TimeoutError()))
    assert client.healthcheck_sync() is False


def test_post_events_empty_skips_request(monkeypatch):
    monkeypatch.setattr(backend_mod, "_do_request",
                        lambda *_args: pytest.fail("empty batches must not make a request"))
    assert BackendClient(API).post_events_sync("id", "key", []) == {
        "acked_ids": [], "duplicate_ids": []
    }


def test_post_events_limits_batch_and_normalizes_ack_keys(monkeypatch):
    captured = {}

    def response(_method, _url, _headers, payload, _timeout):
        captured["payload"] = payload
        return backend_mod.HttpResult(201, {"data": {"ackedIds": ["e1"], "duplicateIds": ["e2"]}})

    monkeypatch.setattr(backend_mod, "_do_request", response)
    events = [{"id": str(index)} for index in range(101)]
    result = BackendClient(API).post_events_sync("id", "key", events)
    assert len(captured["payload"]["events"]) == 100
    assert result == {"acked_ids": ["e1"], "duplicate_ids": ["e2"]}


def test_post_events_rejects_non_created_status(monkeypatch):
    monkeypatch.setattr(backend_mod, "_do_request",
                        lambda *_args: backend_mod.HttpResult(200, {}))
    with pytest.raises(BackendError, match="telemetry/events"):
        BackendClient(API).post_events_sync("id", "key", [{"id": "e1"}])


def test_upload_evidence_builds_multipart_request(tmp_path, monkeypatch):
    image = tmp_path / "event.jpg"
    image.write_bytes(b"jpeg-bytes")
    captured = {}

    def urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["headers"] = {key.lower(): value for key, value in req.header_items()}
        captured["body"] = req.data
        captured["timeout"] = timeout
        return FakeResponse({"stored": True}, status=201)

    monkeypatch.setattr(backend_mod.urllib.request, "urlopen", urlopen)
    result = BackendClient(API, timeout_sec=7).upload_evidence_sync(
        "device-1", "test-key", "event-1", str(image), "abc123")
    assert result == {"stored": True}
    assert captured["method"] == "POST"
    assert captured["url"].endswith("/telemetry/events/event-1/evidence")
    assert captured["headers"]["content-length"] == str(len(captured["body"]))
    assert b"jpeg-bytes" in captured["body"]
    assert b"abc123" in captured["body"]
    assert captured["timeout"] == 7


def test_upload_evidence_duplicate_and_missing_file(tmp_path, monkeypatch):
    image = tmp_path / "event.jpg"
    image.write_bytes(b"jpeg")

    def conflict(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 409, "duplicate", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(backend_mod.urllib.request, "urlopen", conflict)
    client = BackendClient(API)
    assert client.upload_evidence_sync("id", "key", "event", str(image), "sum") == {
        "duplicate": True
    }
    with pytest.raises(BackendError, match="evidencia ilegible"):
        client.upload_evidence_sync("id", "key", "event", str(image.with_name("missing.jpg")), "sum")


def test_get_detection_supports_nested_alias_and_network_fallback(monkeypatch):
    _install_urlopen(monkeypatch, lambda _c: FakeResponse({"data": {"detectionPaused": True}}))
    client = BackendClient(API)
    assert client.get_detection_sync("id", "key") is True
    monkeypatch.setattr(backend_mod, "_do_request",
                        lambda *_args: backend_mod.HttpResult(200, {}))
    assert client.get_detection_sync("id", "key") is None
    monkeypatch.setattr(backend_mod, "_do_request",
                        lambda *_args: (_ for _ in ()).throw(BackendError("offline")))
    assert client.get_detection_sync("id", "key") is None


def test_request_normalizes_empty_invalid_and_non_object_json(monkeypatch):
    class RawResponse(FakeResponse):
        def __init__(self, raw, status=200):
            self._raw = raw
            self.length = len(raw)
            self.status = status

    monkeypatch.setattr(backend_mod.urllib.request, "urlopen",
                        lambda *_args, **_kwargs: RawResponse(b"not-json"))
    assert backend_mod._do_request("GET", API, {}, None, 1).body == {}
    monkeypatch.setattr(backend_mod.urllib.request, "urlopen",
                        lambda *_args, **_kwargs: RawResponse(b"[1, 2]"))
    assert backend_mod._do_request("GET", API, {}, None, 1).body == {"data": [1, 2]}
    monkeypatch.setattr(backend_mod.urllib.request, "urlopen",
                        lambda *_args, **_kwargs: RawResponse(b"", status=204))
    assert backend_mod._do_request("GET", API, {}, None, 1).body == {}


def test_async_backend_wrapper_uses_executor(monkeypatch):
    import asyncio

    client = BackendClient(API)
    monkeypatch.setattr(client, "heartbeat_sync", lambda *_args: {"status": "ok"})
    assert asyncio.run(client.heartbeat("id", "key", {})) == {"status": "ok"}
