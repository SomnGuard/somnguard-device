"""Publicador integrado HU-DEVICE-005 (un solo proceso, comparte cámara).

Usa el último frame del loop de captura (``ctx.last_frame``) en vez de abrir
la cámara dos veces. Solo publica si: streaming habilitado + credenciales +
cámara + estado ACTIVO + sesión activa en backend.

Sin ``websockets`` instalado se desactiva solo (warn una vez).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
import urllib.parse
from typing import Any

from app.streaming.frames import encode_live_frame
from app.streaming.session import StreamManager

logger = logging.getLogger(__name__)

_logged_no_ws = False


def load_stream_settings() -> dict[str, Any]:
    enabled_raw = (os.getenv("SOMNGUARD_STREAM_ENABLED", "") or "").strip().lower()
    enabled = enabled_raw in ("1", "true", "yes", "on")
    poll_sec = float(os.getenv("SOMNGUARD_STREAM_POLL_SEC", "5") or 5)
    width, height, fps, quality, auto_stop = 640, 480, 8.0, 55, 30.0
    try:
        import json as _json
        from pathlib import Path

        cfg = Path(__file__).parent.parent.parent / "config" / "device.default.json"
        if cfg.is_file():
            data = _json.loads(cfg.read_text(encoding="utf-8"))
            if not enabled_raw:
                enabled = bool(data.get("streaming_enabled", False))
            width = int(data.get("stream_width", width) or width)
            height = int(data.get("stream_height", height) or height)
            fps = float(data.get("stream_fps", fps) or fps)
            poll_sec = float(os.getenv("SOMNGUARD_STREAM_POLL_SEC", "") or data.get("stream_poll_sec", poll_sec) or poll_sec)
            auto_stop = float(data.get("stream_auto_stop_sec", auto_stop) or auto_stop)
    except Exception:
        pass
    return {
        "enabled": enabled,
        "poll_sec": min(60.0, max(2.0, poll_sec)),
        "width": width,
        "height": height,
        "fps": max(0.5, min(10.0, fps)),
        "quality": quality,
        "auto_stop_sec": auto_stop,
    }


def ws_url_for(api_base: str) -> str:
    explicit = (os.getenv("SOMNGUARD_WS_URL", "") or "").strip()
    if explicit:
        parsed_explicit = urllib.parse.urlparse(explicit)
        environment = os.getenv("SOMNGUARD_ENV", "production").strip().lower()
        if parsed_explicit.scheme not in {"wss", "ws"} or not parsed_explicit.netloc:
            raise ValueError("SOMNGUARD_WS_URL debe ser una URL WS(S) válida")
        if parsed_explicit.scheme == "ws" and environment != "development":
            raise ValueError("SOMNGUARD_WS_URL requiere WSS fuera del entorno development")
        return explicit.rstrip("/")
    u = urllib.parse.urlparse((api_base or "https://api.somnguard.tech").rstrip("/"))
    environment = os.getenv("SOMNGUARD_ENV", "production").strip().lower()
    if u.scheme not in {"https", "http"} or not u.netloc:
        raise ValueError("SOMNGUARD_API_URL debe ser una URL HTTP(S) válida")
    if u.scheme == "http" and environment != "development":
        raise ValueError("SOMNGUARD_API_URL requiere HTTPS fuera del entorno development")
    scheme = "wss:" if u.scheme == "https" else "ws:"
    return f"{scheme}//{u.netloc}/ws/stream"


async def run_stream_loop(ctx: Any) -> None:
    """Loop del publisher. Nunca lanza: ante error duerme y reintenta."""
    global _logged_no_ws
    try:
        import websockets  # noqa: F401
    except Exception:
        if not _logged_no_ws:
            logger.warning("Streaming desactivado: falta 'websockets' (py -m pip install websockets)")
            _logged_no_ws = True
        while getattr(ctx, "running", False):
            await asyncio.sleep(60.0)
        return

    import websockets as ws_lib

    settings = load_stream_settings()
    stream: StreamManager | None = getattr(ctx, "stream", None)
    if stream is None:
        stream = StreamManager(
            width=settings["width"], height=settings["height"], fps=int(settings["fps"]),
            auto_stop_sec=settings["auto_stop_sec"], enabled=settings["enabled"],
        )
        ctx.stream = stream
    else:
        stream.enabled = settings["enabled"]

    if not settings["enabled"]:
        logger.info("Streaming video desactivado (SOMNGUARD_STREAM_ENABLED=true para activar)")
        # La pausa manual se sigue leyendo: el botón debe funcionar sin video.
        while getattr(ctx, "running", False):
            await _poll_detection_paused(ctx)
            await asyncio.sleep(settings["poll_sec"])
        return

    logger.info(
        "Streaming en vivo activo: poll %.0fs, %dx%d q%d %.1ffps (solo ACTIVO + sesión)",
        settings["poll_sec"], settings["width"], settings["height"],
        settings["quality"], settings["fps"],
    )
    interval = 1.0 / settings["fps"]
    while getattr(ctx, "running", False):
        try:
            await _tick_once(ctx, stream, settings, interval, ws_lib)
            await _poll_detection_paused(ctx)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug("Stream tick falló: %s", e)
        await asyncio.sleep(settings["poll_sec"])


async def _poll_detection_paused(ctx: Any) -> None:
    """Lee pausa manual (portal) cada poll: prioritaria sobre presencia."""
    backend = getattr(ctx, "backend", None)
    identity = getattr(ctx, "identity", None)
    device_id = getattr(identity, "device_id", None)
    api_key = getattr(identity, "api_key", None)
    if backend is None or not device_id or not api_key:
        return
    try:
        paused = await backend.get_detection(str(device_id), str(api_key))
    except Exception:
        return
    if paused is None:
        return
    current = bool(getattr(ctx, "manual_detection_paused", False))
    if bool(paused) != current:
        ctx.manual_detection_paused = bool(paused)
        logger.info(
            "Detección %s por orden del portal (hasta reanudar o reiniciar)",
            "PAUSADA" if paused else "REANUDADA",
        )


async def _tick_once(ctx: Any, stream: StreamManager, settings: dict[str, Any],
                     interval: float, ws_lib: Any) -> None:
    from app.common.models import DeviceState

    backend = getattr(ctx, "backend", None)
    identity = getattr(ctx, "identity", None)
    device_id = getattr(identity, "device_id", None)
    api_key = getattr(identity, "api_key", None)
    if backend is None or not device_id or not api_key:
        return
    t0 = time.monotonic()
    try:
        body = await backend.get_stream_session(str(device_id), str(api_key))
    except Exception:
        if stream.is_live:
            stream.tick()
        return
    latency = time.monotonic() - t0
    if not body:
        # Without a session, the Pi stops immediately: it saves data and CPU.
        if stream.is_live:
            stream.stop()
            logger.info("Stream detenido (sin sesión en backend, 0 frames)")
        return
    session_id = str(body.get("session_id") or body.get("sessionId") or "")
    if not session_id:
        return
    # Fase 2: si el backend entrega URL+token LiveKit, publica al SFU
    # (funciona fuera de red local). Si no, relay P2P/MJPEG existente.
    lk_url = body.get("livekit_url") or body.get("livekitUrl") or ""
    lk_token = body.get("livekit_token") or body.get("livekitToken") or ""
    if lk_url and lk_token:
        try:
            from app.streaming.livekit_pub import livekit_available, publish_livekit

            if livekit_available():
                stream.wants_view(session_id)
                stream.heartbeat_viewer()
                await publish_livekit(
                    ctx, session_id, str(lk_url), str(lk_token),
                    width=int(settings["width"]), height=int(settings["height"]),
                    fps=float(settings["fps"]))
                return
        except Exception as e:
            logger.debug("LiveKit no disponible, sigue relay: %s", e)
    stream.adapt_bitrate(latency)
    try:
        forced = int((os.getenv("SOMNGUARD_QOS_FORCE", "") or "").strip())
        if forced in (0, 1, 2) and stream.force_qos(forced):
            logger.info("QoS forzada por env: nivel %d", forced)
    except (TypeError, ValueError):
        pass
    if int(getattr(stream, "qos_level", 0)) != int(getattr(stream, "qos_logged", -1)):
        stream.qos_logged = int(getattr(stream, "qos_level", 0))
        logger.info(
            "QoS video nivel %d: %dkbps q%d@%.0ffps",
            stream.qos_level, stream.bitrate_kbps, stream.qos_quality, stream.qos_fps,
        )
    is_active = getattr(ctx, "current_state", None) is DeviceState.ACTIVO
    if not is_active:
        if stream.is_live:
            stream.stop()
        return
    stream.wants_view(session_id)
    stream.heartbeat_viewer()
    await _publish_session(ctx, stream, settings, interval, session_id, ws_lib)


async def _publish_session(ctx: Any, stream: StreamManager, settings: dict[str, Any],
                           interval: float, session_id: str, ws_lib: Any) -> None:
    backend = getattr(ctx, "backend", None)
    identity = getattr(ctx, "identity", None)
    api_base = str(getattr(ctx, "env_config", {}).get("api_url", "http://localhost:8080"))
    url = ws_url_for(api_base)
    try:
        async with ws_lib.connect(url, max_size=2 * 1024 * 1024) as ws:
            await ws.send(json.dumps({"type": "hello", "session_id": session_id}))
            await ws.send(json.dumps({"type": "subscribe", "session_id": session_id}))
            logger.info("Publicando vivo sesión=%s", session_id[:8])
            stop_evt = asyncio.Event()
            state: dict[str, Any] = {"pc": None, "last_offer_at": 0.0}
            state["pc"] = await _maybe_start_webrtc(ctx, ws, session_id, settings)
            state["last_offer_at"] = time.monotonic()
            recv_task = asyncio.create_task(_recv_loop(ctx, ws, state, session_id, settings, stop_evt))
            last_validate = time.monotonic()
            try:
                while getattr(ctx, "running", False) and stream.is_live and not stop_evt.is_set():
                    from app.streaming.webrtc import is_connected as _rtc_on

                    pc = state.get("pc")
                    try:
                        interval = 1.0 / max(0.5, float(getattr(stream, "qos_fps", settings["fps"])))
                    except Exception:
                        pass
                    try:
                        pc_state = getattr(pc, "connectionState", "") if pc is not None else ""
                    except Exception:
                        pc_state = ""
                    if pc is not None and pc_state in ("failed", "closed"):
                        # Recuperación activa: re-oferta (máx 1 cada 10s).
                        try:
                            from app.streaming.webrtc import close_pc as _close2

                            await _close2(pc)
                        except Exception:
                            pass
                        state["pc"] = None
                        pc = None
                        if time.monotonic() - float(state.get("last_offer_at", 0.0)) >= 10.0:
                            state["pc"] = await _maybe_start_webrtc(ctx, ws, session_id, settings)
                            state["last_offer_at"] = time.monotonic()
                            pc = state.get("pc")
                    if pc is not None and _rtc_on(pc):
                        # WebRTC connected: no MJPEG (saves data).
                        stream.heartbeat_viewer()
                    else:
                        frame = getattr(ctx, "last_frame", None)
                        fresh = time.monotonic() - float(getattr(ctx, "last_frame_time", 0.0) or 0.0) < 2.0
                        if frame is not None and fresh:
                            jpg = encode_live_frame(
                                frame, settings["width"], settings["height"],
                                int(getattr(stream, "qos_quality", settings["quality"])))
                            if jpg is not None:
                                try:
                                    b64 = base64.b64encode(jpg).decode("ascii")
                                    await ws.send(json.dumps(
                                        {"type": "frame", "session_id": session_id, "data": b64}))
                                except Exception as e:
                                    logger.info("WS vivo cortado: %s", e)
                                    break
                    if stream.tick():
                        logger.info("Stream auto-stop 30s sin viewer")
                        break
                    # Revalida sesión cada 10s (no cada frame: saturaba la API a 8 req/s).
                    # Ahí mismo lee la pausa manual: si no, con sesión continua
                    # el poll de _tick_once nunca corre y la pausa no llega.
                    now = time.monotonic()
                    if now - last_validate >= 10.0:
                        last_validate = now
                        await _poll_detection_paused(ctx)
                        try:
                            body = await backend.get_stream_session(
                                str(identity.device_id), str(identity.api_key))
                            sid = str((body or {}).get("session_id") or (body or {}).get("sessionId") or "")
                            if not body or (sid and sid != session_id):
                                stream.stop()
                                break
                            stream.heartbeat_viewer()
                        except Exception:
                            pass
                    await asyncio.sleep(interval)
            finally:
                recv_task.cancel()
                try:
                    from app.streaming.webrtc import close_pc as _close

                    if state.get("pc") is not None:
                        await _close(state["pc"])
                    state["pc"] = None
                except Exception:
                    pass
    except Exception as e:
        logger.info("Publicador vivo terminado: %s", e)
    finally:
        stream.stop()


async def _maybe_start_webrtc(ctx: Any, ws: Any, session_id: str, settings: dict[str, Any]) -> Any:
    """Oferta WebRTC H.264 best-effort; None = sigue MJPEG."""
    try:
        from app.streaming.webrtc import create_offer, webrtc_available

        if not webrtc_available():
            return None
        pc, sdp = await create_offer(ctx, width=int(settings["width"]), height=int(settings["height"]))
        await ws.send(json.dumps({"type": "offer", "session_id": session_id, "sdp": sdp}))
        logger.info("WebRTC offer enviada (H.264)")
        return pc
    except Exception as e:
        logger.info("WebRTC no disponible, sigue MJPEG: %s", e)
        return None


async def _recv_loop(ctx: Any, ws: Any, state: dict[str, Any], session_id: str,
                   settings: dict[str, Any], stop_evt: Any) -> None:
    """Answer/ICE/stop/request-offer del viewer."""
    try:
        from app.streaming.webrtc import (
            close_pc,
            create_offer,
            handle_answer,
            handle_remote_ice,
            is_connected,
            webrtc_available,
        )
    except Exception:
        return
    try:
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if not isinstance(msg, dict) or msg.get("session_id") != session_id:
                continue
            t = msg.get("type")
            try:
                pc = state.get("pc")
                if t == "answer" and pc is not None and msg.get("sdp"):
                    await handle_answer(pc, str(msg["sdp"]))
                elif t == "ice" and pc is not None and msg.get("candidate") is not None:
                    await handle_remote_ice(pc, msg["candidate"])
                elif t == "request-offer" and webrtc_available():
                    # El viewer llegó tarde o reintentó: re-oferta (relay sin memoria).
                    if pc is None or not is_connected(pc):
                        if pc is not None:
                            await close_pc(pc)
                        fresh, sdp = await create_offer(
                            ctx, width=int(settings["width"]), height=int(settings["height"]))
                        state["pc"] = fresh
                        await ws.send(json.dumps(
                            {"type": "offer", "session_id": session_id, "sdp": sdp}))
                        logger.info("WebRTC re-offer enviada (H.264)")
                elif t == "stop":
                    stop_evt.set()
                    break
            except Exception as e:
                logger.debug("Señal WS ignorada: %s", e)
    except asyncio.CancelledError:
        raise
    except Exception:
        pass
