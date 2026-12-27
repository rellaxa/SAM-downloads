"""Qt desktop host using libmpv's OpenGL Render API.

The video is rendered into a QOpenGLWidget framebuffer. Qt WebEngine is a
transparent sibling widget above it, so the existing SAM HTML player remains
the sole UI while libmpv owns A/V decoding, clocking and seeking.
"""
from __future__ import annotations

import ctypes
import json
import locale
import math
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


ROOT = Path(__file__).resolve().parent
MPV_DIR = ROOT / "libmpv"
_DLL_DIRECTORY_HANDLES: list[Any] = []

# On Windows, Qt Quick defaults to Direct3D 11 while libmpv's Render API in
# this host uses OpenGL. QQuickWidget and QOpenGLWidget cannot share one
# top-level composition when their graphics APIs differ. Set the RHI backend
# before importing/constructing any Qt Quick scene graph objects.
_previous_qsg_backend = os.environ.get("QSG_RHI_BACKEND")
os.environ["QSG_RHI_BACKEND"] = "opengl"
os.environ["QT_OPENGL"] = "desktop"


def _prepare_mpv_dll() -> None:
    if sys.platform != "win32":
        raise RuntimeError("The integrated libmpv host is currently supported on Windows only.")
    if not (ctypes.sizeof(ctypes.c_void_p) == 8):
        raise RuntimeError("SAM's integrated player requires 64-bit Python and 64-bit libmpv.")

    candidates = [MPV_DIR, ROOT]
    custom_home = os.environ.get("MPV_HOME")
    if custom_home:
        candidates.insert(0, Path(custom_home))
    for candidate in candidates:
        dll = candidate / "mpv-2.dll"
        if dll.is_file():
            os.environ["PATH"] = str(candidate) + os.pathsep + os.environ.get("PATH", "")
            try:
                # Keep the handle alive for the lifetime of the process. Windows
                # removes a DLL directory from the search path when it is closed.
                _DLL_DIRECTORY_HANDLES.append(os.add_dll_directory(str(candidate)))
            except (AttributeError, OSError):
                pass
            return

    raise RuntimeError(
        "Не найдена libmpv (mpv-2.dll). Запусти Install-MPV-Dependencies.bat."
    )


_prepare_mpv_dll()
locale.setlocale(locale.LC_NUMERIC, "C")

try:
    import mpv  # type: ignore  # noqa: E402
except Exception as exc:  # pragma: no cover - depends on Windows runtime
    raise RuntimeError(f"Не удалось загрузить python-mpv/libmpv: {exc}") from exc

from PySide6.QtCore import (  # noqa: E402
    QByteArray,
    QCoreApplication,
    QObject,
    QThread,
    QTimer,
    Qt,
    Signal,
    Slot,
    QUrl,
)
from PySide6.QtGui import QColor, QKeySequence, QOpenGLContext, QShortcut, QSurfaceFormat  # noqa: E402
from PySide6.QtOpenGLWidgets import QOpenGLWidget  # noqa: E402
from PySide6.QtQuick import QQuickWindow, QSGRendererInterface  # noqa: E402
from PySide6.QtWebChannel import QWebChannel  # noqa: E402
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings  # noqa: E402
from PySide6.QtWebEngineWidgets import QWebEngineView  # noqa: E402
from PySide6.QtWidgets import QApplication, QMainWindow, QWidget  # noqa: E402


# Ask the actual Qt OpenGL context for function pointers. This matters on
# Windows where WGL entry points depend on the current context and driver.
def _get_gl_proc_address(_context: Any, name: bytes) -> int | None:
    gl_context = QOpenGLContext.currentContext()
    if gl_context is None or not gl_context.isValid():
        return None
    try:
        address = gl_context.getProcAddress(QByteArray(name))
        if not address:
            return None
        try:
            return int(address)
        except (TypeError, ValueError):
            pointer = ctypes.cast(address, ctypes.c_void_p).value
            return int(pointer) if pointer else None
    except Exception:
        return None


class MpvVideoWidget(QOpenGLWidget):
    """libmpv OpenGL render target embedded in Qt's widget composition."""

    renderWake = Signal()
    runtimeMessage = Signal(str)
    firstFrameRendered = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(0, 0)
        self.setAutoFillBackground(False)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self._closed = False
        self._render_context: Any = None
        self._proc_callback: Any = None
        self._first_render_logged = False
        self._frame_pending = False
        # Coalesce mpv redraw notifications: one pending GUI event is enough,
        # because the next paint always draws the newest available frame.
        self._render_wake_lock = threading.Lock()
        self._render_wake_pending = False
        self._render_frozen = False
        self._log_path = ROOT / "mpv-player.log"
        self.renderWake.connect(self._process_render_wake, Qt.ConnectionType.QueuedConnection)

        try:
            self.player = mpv.MPV(
                vo="libmpv",
                hwdec="auto-safe",
                keep_open="yes",
                gpu_api="opengl",
                idle=True,
                pause=True,
                # OSC is an mpv Lua script option, not a core libmpv option.
                # The bundled static runtime has no Lua/OSC script; SAM supplies
                # its own HTML controls, so do not pass osc=False here.
                input_default_bindings=False,
                input_vo_keyboard=False,
                terminal=False,
                audio_display="no",
                cache="yes",
                msg_level="all=warn",
                log_handler=self._mpv_log,
                loglevel="info",
            )
        except Exception as exc:
            raise RuntimeError(f"Не удалось создать libmpv: {exc}") from exc
        self._log(f"libmpv initialized: {getattr(self.player, 'mpv_version', 'unknown')}")

        self.frameSwapped.connect(self._report_swap)

    def _log(self, message: str) -> None:
        try:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            with self._log_path.open("a", encoding="utf-8") as stream:
                stream.write(f"[{stamp}] {message}\n")
        except Exception:
            pass

    def _mpv_log(self, level: Any, prefix: Any, text: Any) -> None:
        self._log(f"[libmpv {level} {prefix}] {str(text).rstrip()}")

    def reset_first_frame_watch(self) -> None:
        # Called on the GUI thread before a new media source is opened.
        self._first_render_logged = False
        self._frame_pending = False

    def initializeGL(self) -> None:  # noqa: N802 - Qt virtual
        # Qt calls initializeGL only after this widget is actually shown and
        # its top-level window has created the composition context. Do not try
        # to create libmpv's render context earlier from the constructor.
        gl_context = self.context()
        if gl_context is None or not gl_context.isValid():
            self._log(
                "initializeGL entered without a valid context: "
                f"visible={self.isVisible()} size={self.width()}x{self.height()}"
            )
            self.runtimeMessage.emit("Qt не создал OpenGL-контекст видеоповерхности.")
            return
        fmt = gl_context.format()
        try:
            vendor = gl_context.functions().glGetString(0x1F00)
            renderer = gl_context.functions().glGetString(0x1F01)
            version = gl_context.functions().glGetString(0x1F02)
            decode = lambda value: bytes(value).decode("ascii", "replace") if value else "unknown"
            self._log(
                "OpenGL context ready: "
                f"version={fmt.majorVersion()}.{fmt.minorVersion()} "
                f"vendor={decode(vendor)} renderer={decode(renderer)} "
                f"GL={decode(version)}"
            )
        except Exception as exc:
            self._log(f"OpenGL context ready; detailed GL info unavailable: {exc}")
        try:
            gl_context.aboutToBeDestroyed.connect(
                self._cleanup_render_context, Qt.ConnectionType.DirectConnection
            )
        except Exception as exc:
            self._log(f"Could not register OpenGL context destruction hook: {exc}")
        try:
            self._create_render_context()
        except Exception as exc:
            # Exceptions must not escape a Qt virtual callback. Preserve the
            # error in the log and let the host decide whether to fall back.
            self._log(f"initializeGL failed: {type(exc).__name__}: {exc}")
            self.runtimeMessage.emit(f"Не удалось инициализировать видеовывод: {exc}")

    def _create_render_context(self) -> None:
        if self._render_context is not None:
            return
        if self.context() is None or not self.context().isValid():
            raise RuntimeError("Qt did not create a valid OpenGL context for the video surface.")
        self._proc_callback = mpv.MpvGlGetProcAddressFn(_get_gl_proc_address)
        try:
            self._render_context = mpv.MpvRenderContext(
                self.player,
                "opengl",
                opengl_init_params={"get_proc_address": self._proc_callback},
            )
            self._render_context.update_cb = self._on_mpv_render_update
            self._log("libmpv OpenGL Render API created")
        except Exception as exc:
            self._log(f"RENDER CONTEXT ERROR: {type(exc).__name__}: {exc}")
            raise RuntimeError(f"Не удалось создать OpenGL Render API libmpv: {exc}") from exc

    def ensure_render_context(self) -> None:
        """Verify initialization after the widget has been shown and exposed."""
        if self._render_context is not None:
            return
        widget_context = self.context()
        if widget_context is None or not widget_context.isValid():
            current = QOpenGLContext.currentContext()
            self._log(
                "OpenGL context not ready after show/processEvents: "
                f"widget_visible={self.isVisible()} visible_to_window={self.isVisibleTo(self.window())} "
                f"size={self.width()}x{self.height()} "
                f"widget_context={widget_context is not None} "
                f"widget_context_valid={bool(widget_context and widget_context.isValid())} "
                f"current_context={current is not None} "
                f"current_context_valid={bool(current and current.isValid())}"
            )
            raise RuntimeError(
                "Qt не создал OpenGL-контекст видеоповерхности после показа окна. "
                "Подробности записаны в mpv-player.log."
            )
        self.makeCurrent()
        try:
            current = QOpenGLContext.currentContext()
            if current is None or not current.isValid():
                raise RuntimeError("QOpenGLWidget.makeCurrent() не активировал OpenGL-контекст.")
            if self._render_context is None:
                self._create_render_context()
        finally:
            self.doneCurrent()
        if self._render_context is None:
            raise RuntimeError("libmpv OpenGL Render API was not initialized.")

    def _on_mpv_render_update(self) -> None:
        # mpv calls this from its render thread. Never touch QWidget here.
        # Do not let a fast decoder flood Qt's GUI event queue with stale paints.
        with self._render_wake_lock:
            if self._closed or self._render_frozen or self._render_wake_pending:
                return
            self._render_wake_pending = True
        try:
            self.renderWake.emit()
        except RuntimeError:
            with self._render_wake_lock:
                self._render_wake_pending = False

    @Slot()
    def _process_render_wake(self) -> None:
        with self._render_wake_lock:
            self._render_wake_pending = False
            if self._closed or self._render_frozen:
                return
        ctx = self._render_context
        if self._closed or ctx is None:
            return
        try:
            if ctx.update():
                self._frame_pending = True
                self.update()
        except Exception as exc:
            self._log(f"Render update error: {type(exc).__name__}: {exc}")

    def toggle_render_freeze(self) -> bool:
        """Diagnostic-only: freeze video output without pausing mpv audio."""
        with self._render_wake_lock:
            self._render_frozen = not self._render_frozen
            frozen = self._render_frozen
        self._log(
            "[diagnostic] video rendering frozen; audio continues"
            if frozen else "[diagnostic] video rendering resumed"
        )
        if not frozen:
            # Request one fresh render after unfreezing; ordinary mpv callbacks
            # will coalesce with this wake if a frame arrives at the same time.
            self._on_mpv_render_update()
        return frozen

    def paintGL(self) -> None:  # noqa: N802 - Qt virtual
        with self._render_wake_lock:
            if self._render_frozen:
                return
        functions = self.context().functions()
        functions.glClearColor(0.0, 0.0, 0.0, 1.0)
        functions.glClear(0x00004000)  # GL_COLOR_BUFFER_BIT
        ctx = self._render_context
        if self._closed or ctx is None or self.width() <= 0 or self.height() <= 0:
            return
        dpr = float(self.devicePixelRatioF())
        width = max(1, round(self.width() * dpr))
        height = max(1, round(self.height() * dpr))
        try:
            ctx.render(
                opengl_fbo={
                    "fbo": int(self.defaultFramebufferObject()),
                    "w": width,
                    "h": height,
                    "internal_format": 0x8058,  # GL_RGBA8
                },
                flip_y=True,
            )
            if self._frame_pending:
                self._frame_pending = False
                if not self._first_render_logged:
                    self._first_render_logged = True
                    self._log(f"First decoded libmpv frame rendered to QOpenGLWidget ({width}x{height})")
                    self.firstFrameRendered.emit()
        except Exception as exc:
            self._log(f"RENDER ERROR: {type(exc).__name__}: {exc}")
            self.runtimeMessage.emit(f"Ошибка видеовывода libmpv: {exc}")

    @Slot()
    def _report_swap(self) -> None:
        # mpv must be notified after Qt has composited/swapped the top-level
        # frame, not from inside paintGL().
        ctx = self._render_context
        if self._closed or ctx is None:
            return
        try:
            ctx.report_swap()
        except Exception as exc:
            self._log(f"report_swap error: {type(exc).__name__}: {exc}")

    def resizeGL(self, width: int, height: int) -> None:  # noqa: N802 - Qt virtual
        del width, height
        self.update()

    def _cleanup_render_context(self) -> None:
        ctx = self._render_context
        if ctx is None:
            return
        try:
            self.makeCurrent()
            try:
                ctx.update_cb = None
                ctx.free()
            finally:
                self.doneCurrent()
            self._render_context = None
            self._proc_callback = None
            self._log("libmpv render context released")
        except Exception as exc:
            self._log(f"RENDER SHUTDOWN ERROR: {type(exc).__name__}: {exc}")

    def close_engine(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._cleanup_render_context()


class MpvEngineWorker(QObject):
    """All normal libmpv API calls run away from the OpenGL render thread."""

    stateChanged = Signal(str)
    messageChanged = Signal(str)
    stopped = Signal()

    def __init__(self, player: Any) -> None:
        super().__init__()
        self.player = player
        self._source = ""
        self._live_duration_hint = 0.0
        self._ready = False
        self._scrub_active = False
        self._scrub_was_playing = False
        self._pending_fast_seek: float | None = None
        self._exact_seek_target: float | None = None
        self._exact_seek_started = 0.0
        self._exact_seek_stable = 0
        self._seek_timer: QTimer | None = None
        self._poll_timer: QTimer | None = None
        self._last_state: dict[str, Any] = {}
        self._last_emit = 0.0
        self._released = False
        self._log_path = ROOT / "mpv-player.log"
        self._end_file_handler: Any = None

    def _log(self, text: str) -> None:
        try:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            with self._log_path.open("a", encoding="utf-8") as stream:
                stream.write(f"[{stamp}] [engine] {text}\n")
        except Exception:
            pass

    def _safe_property(self, name: str, default: Any = None) -> Any:
        try:
            value = getattr(self.player, name)
            return default if value is None else value
        except Exception:
            return default

    @Slot()
    def start(self) -> None:
        # mpv reports asynchronous demux/decoder failures as end-file events;
        # loadfile() itself can return before the URL is actually opened.
        def on_end_file(event: Any) -> None:
            try:
                info = event.data
                reason = int(getattr(info, "reason", -1))
                error_code = int(getattr(info, "error", 0))
                self._log(f"end-file event: reason={reason}, error={error_code}, source={self._source}")
                if reason == 4 and self._source:
                    self.messageChanged.emit(
                        f"Ошибка: libmpv не открыл запись: код ошибки {error_code}. Подробности см. в mpv-player.log."
                    )
            except Exception as exc:
                self._log(f"end-file handler error: {type(exc).__name__}: {exc}")

        self._end_file_handler = self.player.event_callback("end-file")(on_end_file)
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(40)
        self._poll_timer.timeout.connect(self._poll_state)
        self._poll_timer.start()
        self._seek_timer = QTimer(self)
        self._seek_timer.setSingleShot(True)
        self._seek_timer.setInterval(16)
        self._seek_timer.timeout.connect(self._flush_fast_seek)
        self._log("libmpv engine worker started")
        self._emit_state(force=True)

    @Slot(str, str)
    def execute(self, name: str, raw_args: str) -> None:
        if self._released:
            return
        try:
            args = json.loads(raw_args or "[]")
            if not isinstance(args, list):
                args = []
            if name == "openMedia": self._open_media(str(args[0] if args else ""))
            elif name == "play": self._play()
            elif name == "pause": self._pause()
            elif name == "beginScrub": self._begin_scrub()
            elif name == "seek": self._seek(float(args[0]), bool(args[1]) if len(args) > 1 else False)
            elif name == "finishScrub": self._finish_scrub(bool(args[0]) if args else False)
            elif name == "setVolume": self._set_volume(float(args[0]))
            elif name == "setMuted": self._set_muted(bool(args[0]))
            elif name == "setLiveDuration": self._set_live_duration(float(args[0]))
            elif name == "stop": self._stop()
            else: self._log(f"Unknown bridge command: {name}")
        except Exception as exc:
            self._log(f"COMMAND ERROR ({name}): {type(exc).__name__}: {exc}")
            if name == "openMedia":
                self.messageChanged.emit(f"Ошибка: libmpv не открыл запись: {exc}")
            else:
                self.messageChanged.emit(f"Ошибка libmpv ({name}): {exc}")

    @staticmethod
    def _local_media_url(source: str) -> bool:
        try:
            parsed = urlparse(source)
            return parsed.scheme in {"http", "https"} and parsed.hostname in {"127.0.0.1", "localhost"}
        except Exception:
            return False

    def _open_media(self, source: str) -> None:
        source = source.strip()
        if not source:
            self._stop()
            return
        if not self._local_media_url(source):
            self.messageChanged.emit("Ошибка: libmpv не открыл запись: разрешены только локальные медиассылки SAM.")
            return
        self._source = source
        self._ready = False
        self.player.pause = True
        self.player.loadfile(source, mode="replace")
        self._live_duration_hint = 0.0
        self._scrub_active = False
        self._pending_fast_seek = None
        self._exact_seek_target = None
        self._exact_seek_stable = 0
        self._last_state = {}
        if self._seek_timer:
            self._seek_timer.stop()
        self._log(f"loadfile: {source}")
        self.messageChanged.emit("libmpv: запись загружается.")
        self._emit_state(force=True)

    def _play(self) -> None:
        self.player.pause = False
        self._emit_state(force=True)

    def _pause(self) -> None:
        self.player.pause = True
        self._emit_state(force=True)

    def _begin_scrub(self) -> None:
        if self._scrub_active:
            return
        self._scrub_active = True
        self._scrub_was_playing = not bool(self._safe_property("pause", True))
        self._exact_seek_target = None
        self._exact_seek_stable = 0
        self._pending_fast_seek = None
        if self._seek_timer:
            self._seek_timer.stop()
        # Pause audio and video together during drag. This keeps the A/V clock
        # coherent while the video decoder paints keyframe seeks.
        self.player.pause = True
        self._emit_state(force=True)

    def _seek(self, seconds: float, fast: bool) -> None:
        target = max(0.0, float(seconds))
        duration = float(self._safe_property("duration", 0.0) or 0.0)
        if duration > 0:
            target = min(target, max(0.0, duration - 0.02))
        if fast:
            self._pending_fast_seek = target
            self._exact_seek_target = None
            if self._seek_timer:
                self._seek_timer.start()
            return
        self._pending_fast_seek = None
        if self._seek_timer:
            self._seek_timer.stop()
        self._issue_seek(target, exact=True)

    def _flush_fast_seek(self) -> None:
        target = self._pending_fast_seek
        if target is None or self._released:
            return
        self._pending_fast_seek = None
        self._issue_seek(target, exact=False)

    def _issue_seek(self, target: float, exact: bool) -> None:
        flag = "absolute+exact" if exact else "absolute+keyframes"
        self.player.command("seek", f"{target:.6f}", flag)
        if exact:
            self._exact_seek_target = target
            self._exact_seek_started = time.monotonic()
            self._exact_seek_stable = 0
        self._log(f"seek {flag}: {target:.3f}s")
        self._emit_state(force=True)

    def _finish_scrub(self, resume_playing: bool) -> None:
        self._scrub_active = False
        self._pending_fast_seek = None
        if self._seek_timer:
            self._seek_timer.stop()
        self.player.pause = not bool(resume_playing)
        self._emit_state(force=True)

    def _set_volume(self, value: float) -> None:
        self.player.volume = max(0.0, min(100.0, float(value) * 100.0))
        self._emit_state(force=True)

    def _set_muted(self, muted: bool) -> None:
        self.player.mute = bool(muted)
        self._emit_state(force=True)

    def _set_live_duration(self, duration: float) -> None:
        self._live_duration_hint = max(0.0, float(duration or 0.0))
        self._emit_state(force=True)

    def _stop(self) -> None:
        try:
            self.player.command("stop")
        except Exception:
            pass
        self._source = ""
        self._ready = False
        self._scrub_active = False
        self._pending_fast_seek = None
        self._exact_seek_target = None
        self._live_duration_hint = 0.0
        self._emit_state(force=True)

    def _poll_state(self) -> None:
        if self._released:
            return
        try:
            duration = max(0.0, float(self._safe_property("duration", 0.0) or 0.0), self._live_duration_hint)
            current = max(0.0, float(self._safe_property("time_pos", 0.0) or 0.0))
            width = max(0, int(self._safe_property("width", 0) or 0))
            height = max(0, int(self._safe_property("height", 0) or 0))
            ready = bool(self._source) and (duration > 0 or (width > 0 and height > 0))
            if ready and not self._ready:
                self._ready = True
                self._log(f"Media ready: duration={duration:.3f}s, video={width}x{height}")
                self.messageChanged.emit("libmpv: запись готова.")
                self._emit_state(force=True)

            engine_seeking = bool(self._safe_property("seeking", False))
            if self._exact_seek_target is not None:
                target = self._exact_seek_target
                elapsed = time.monotonic() - self._exact_seek_started
                if engine_seeking:
                    self._exact_seek_stable = 0
                elif elapsed >= 0.12 and abs(current - target) <= 0.16:
                    self._exact_seek_stable += 1
                else:
                    self._exact_seek_stable = 0
                if self._exact_seek_stable >= 2:
                    self._exact_seek_target = None
                    self._log(f"Exact seek completed at {current:.3f}s")
                    self._emit_state(force=True)
                elif elapsed > 5.0:
                    self._exact_seek_target = None
                    self._log(f"Exact seek timeout: target={target:.3f}s current={current:.3f}s")
                    self.messageChanged.emit("Предупреждение: libmpv не подтвердил точную позицию за 5 секунд.")
                    self._emit_state(force=True)

            if self._ready:
                self._emit_state(force=False, current=current, duration=duration, width=width, height=height)
        except Exception as exc:
            self._log(f"POLL ERROR: {type(exc).__name__}: {exc}")

    def _emit_state(self, force: bool = False, **known: Any) -> None:
        try:
            duration = max(0.0, float(known.get("duration", self._safe_property("duration", 0.0)) or 0.0), self._live_duration_hint)
            current = max(0.0, float(known.get("current", self._safe_property("time_pos", 0.0)) or 0.0))
            paused = bool(self._safe_property("pause", True))
            if self._scrub_active:
                paused = not self._scrub_was_playing
            width = max(0, int(known.get("width", self._safe_property("width", 0)) or 0))
            height = max(0, int(known.get("height", self._safe_property("height", 0)) or 0))
            volume = max(0.0, min(1.0, float(self._safe_property("volume", 100.0) or 0.0) / 100.0))
            muted = bool(self._safe_property("mute", False))
            seekable = bool(
                self._safe_property("seekable", False)
                or self._safe_property("partially_seekable", False)
                or self._live_duration_hint > 0
            )
            engine_seeking = bool(self._safe_property("seeking", False))
            state = {
                "currentTime": current,
                "duration": duration,
                "paused": paused,
                "ended": bool(self._safe_property("eof_reached", False)),
                "seeking": self._exact_seek_target is not None or engine_seeking,
                "readyState": 4 if self._ready else 0,
                "videoWidth": width,
                "videoHeight": height,
                "volume": volume,
                "muted": muted,
                "seekable": bool(seekable and duration > 0),
                "source": self._source,
            }
            now = time.monotonic()
            previous = self._last_state
            changed = state != previous
            non_time_keys = (
                "duration", "paused", "ended", "seeking", "readyState",
                "videoWidth", "videoHeight", "volume", "muted", "seekable", "source",
            )
            non_time_changed = any(state.get(key) != previous.get(key) for key in non_time_keys)
            if not force:
                if not changed and now - self._last_emit < 0.20:
                    return
                # Playback position alone is sent at 10 Hz. State transitions
                # (seek, pause, volume, metadata) still reach the UI immediately.
                if not non_time_changed and now - self._last_emit < 0.10:
                    return
                if not non_time_changed and abs(current - float(previous.get("currentTime", -1.0))) < 0.025:
                    return
            self._last_state = state
            self._last_emit = now
            self.stateChanged.emit(json.dumps(state, separators=(",", ":")))
        except Exception as exc:
            self._log(f"STATE ERROR: {type(exc).__name__}: {exc}")

    @Slot()
    def shutdown(self) -> None:
        if self._released:
            return
        self._released = True
        if self._seek_timer:
            self._seek_timer.stop()
        if self._poll_timer:
            self._poll_timer.stop()
        try:
            self.player.terminate()
            self._log("libmpv engine terminated")
        except Exception as exc:
            self._log(f"ENGINE SHUTDOWN ERROR: {type(exc).__name__}: {exc}")
        self.stopped.emit()


class MpvPlayerBridge(QObject):
    stateChanged = Signal(str)
    messageChanged = Signal(str)
    commandRequested = Signal(str, str)
    shutdownRequested = Signal()

    def __init__(self, video_widget: MpvVideoWidget, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.video_widget = video_widget
        self._video_rect: tuple[int, int, int, int] | None = None
        self._released = False
        self._thread = QThread(self)
        self._worker = MpvEngineWorker(video_widget.player)
        self._worker.moveToThread(self._thread)
        self.video_widget.runtimeMessage.connect(self.messageChanged, Qt.ConnectionType.QueuedConnection)
        self.video_widget.firstFrameRendered.connect(self._on_first_frame_rendered, Qt.ConnectionType.QueuedConnection)
        self._watch_source = ""
        self._first_frame_watchdog = QTimer(self)
        self._first_frame_watchdog.setSingleShot(True)
        self._first_frame_watchdog.setInterval(15000)
        self._first_frame_watchdog.timeout.connect(self._on_first_frame_timeout)
        self.commandRequested.connect(self._worker.execute, Qt.ConnectionType.QueuedConnection)
        self.shutdownRequested.connect(self._worker.shutdown, Qt.ConnectionType.QueuedConnection)
        self._worker.stateChanged.connect(self.stateChanged, Qt.ConnectionType.QueuedConnection)
        self._worker.messageChanged.connect(self.messageChanged, Qt.ConnectionType.QueuedConnection)
        self._worker.stopped.connect(self._thread.quit, Qt.ConnectionType.DirectConnection)
        self._thread.started.connect(self._worker.start)
        self._thread.start()

    def _send(self, name: str, *args: Any) -> None:
        if self._released:
            return
        try:
            self.commandRequested.emit(name, json.dumps(list(args), separators=(",", ":")))
        except Exception as exc:
            self.messageChanged.emit(f"Ошибка отправки команды libmpv: {exc}")

    @Slot(float, float, float, float, bool)
    def setVideoRect(self, x: float, y: float, width: float, height: float, visible: bool) -> None:
        if not visible or width < 40 or height < 40:
            self._video_rect = None
            if self.video_widget.isVisible():
                self.video_widget.hide()
            return
        # Convert fractional CSS bounds to an enclosing integer Qt rectangle.
        # Rounding x and width independently can leave a one-pixel uncovered
        # strip on the right edge, especially on fractional Windows DPI scales.
        left = math.floor(float(x))
        top = math.floor(float(y))
        right = math.ceil(float(x) + float(width))
        bottom = math.ceil(float(y) + float(height))
        rect = (left, top, max(1, right - left), max(1, bottom - top))
        geometry_changed = (
            self.video_widget.x(), self.video_widget.y(),
            self.video_widget.width(), self.video_widget.height()
        ) != rect
        was_visible = self.video_widget.isVisible()
        self._video_rect = rect
        if geometry_changed:
            self.video_widget.setGeometry(*rect)
        if not was_visible:
            self.video_widget.show()
        # The geometry poll runs periodically. Do not restack an unchanged GL
        # widget on every poll; that causes needless composition and repaints.
        if geometry_changed or not was_visible:
            self.video_widget.lower()

    @Slot(bool)
    def setFullscreen(self, active: bool) -> None:
        window = self.parent()
        set_native_fullscreen = getattr(window, "set_native_fullscreen", None)
        if callable(set_native_fullscreen):
            set_native_fullscreen(bool(active))

    @Slot(str)
    def openMedia(self, source: str) -> None:
        self._first_frame_watchdog.stop()
        self._watch_source = str(source or "")
        self.video_widget.reset_first_frame_watch()
        self._send("openMedia", self._watch_source)

    @Slot()
    def play(self) -> None:
        if self._watch_source and not self.video_widget._first_render_logged:
            self._first_frame_watchdog.start()
        self._send("play")

    @Slot()
    def pause(self) -> None:
        self._first_frame_watchdog.stop()
        self._send("pause")

    @Slot()
    def _on_first_frame_rendered(self) -> None:
        self._first_frame_watchdog.stop()

    @Slot()
    def _on_first_frame_timeout(self) -> None:
        if not self._watch_source or self.video_widget._first_render_logged:
            return
        self.video_widget._log(
            "FIRST FRAME TIMEOUT after Play request; "
            f"source={self._watch_source}; video_rect={self._video_rect}"
        )
        self.messageChanged.emit(
            "Ошибка видеовывода libmpv: первый кадр не появился за 15 секунд. "
            "Проверь mpv-player.log; SAM переключит эту запись на HTML5."
        )

    @Slot()
    def beginScrub(self) -> None:
        self._send("beginScrub")

    @Slot(float, bool)
    def seek(self, seconds: float, fast: bool = False) -> None:
        self._send("seek", float(seconds), bool(fast))

    @Slot(bool)
    def finishScrub(self, resume_playing: bool) -> None:
        self._send("finishScrub", bool(resume_playing))

    @Slot(float)
    def setVolume(self, value: float) -> None:
        self._send("setVolume", float(value))

    @Slot(bool)
    def setMuted(self, muted: bool) -> None:
        self._send("setMuted", bool(muted))

    @Slot(float)
    def setLiveDuration(self, duration: float) -> None:
        self._send("setLiveDuration", float(duration))

    @Slot()
    def stop(self) -> None:
        self._send("stop")

    def close(self) -> None:
        if self._released:
            return
        self._released = True
        # Free mpv's GL renderer while its Qt OpenGL context is still alive,
        # then destroy the engine on its command/polling thread.
        self._first_frame_watchdog.stop()
        self.video_widget.close_engine()
        self.shutdownRequested.emit()
        if not self._thread.wait(5000):
            self._thread.quit()
            self._thread.wait(2000)
        self.video_widget._log("MPV bridge closed")


class BrowserPage(QWebEnginePage):
    def __init__(self, profile: Any, create_window: Any, parent: QObject | None = None) -> None:
        super().__init__(profile, parent)
        self._create_window = create_window

    def createWindow(self, window_type: QWebEnginePage.WebWindowType) -> QWebEnginePage:  # noqa: N802
        del window_type
        return self._create_window()


class DashboardWindow(QMainWindow):
    def __init__(self, app: QApplication, url: str, new_window_factory: Any) -> None:
        super().__init__()
        self._app = app
        self.setWindowTitle("Stream Archive Manager")
        self.resize(1500, 900)
        self.web = QWebEngineView(self)
        self.setCentralWidget(self.web)
        page = BrowserPage(self.web.page().profile(), new_window_factory, self.web)
        page.settings().setAttribute(QWebEngineSettings.WebAttribute.FullScreenSupportEnabled, True)
        page.setBackgroundColor(QColor(0, 0, 0, 255))
        self.web.setPage(page)
        self.web.load(QUrl(url))

    def closeEvent(self, event: Any) -> None:  # noqa: N802
        super().closeEvent(event)
        self._app.quit()


class MpvPlayerWindow(QMainWindow):
    def __init__(self, app: QApplication, url: str, new_window_factory: Any) -> None:
        super().__init__()
        self.app = app
        self._new_window_factory = new_window_factory
        self._closing = False
        self._was_maximized = False
        self._native_fullscreen = False
        self.setWindowTitle("Stream Archive Manager Player")
        self.resize(1500, 900)

        central = QWidget(self)
        central.setContentsMargins(0, 0, 0, 0)
        central.setStyleSheet("background: #000;")
        self.setCentralWidget(central)

        self.video_widget = MpvVideoWidget(central)
        self.video_widget.setGeometry(central.rect())
        self.video_widget.show()

        self.web = QWebEngineView(central)
        self.web.setGeometry(central.rect())
        self.web.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.web.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.web.setAutoFillBackground(False)
        self.web.setStyleSheet("background: transparent;")
        self.page = BrowserPage(self.web.page().profile(), new_window_factory, self.web)
        self.page.setBackgroundColor(QColor(0, 0, 0, 0))
        self.page.settings().setAttribute(QWebEngineSettings.WebAttribute.FullScreenSupportEnabled, True)
        self.page.fullScreenRequested.connect(self._handle_fullscreen_request)
        self.page.windowCloseRequested.connect(self.close)
        self.web.setPage(self.page)

        self.bridge = MpvPlayerBridge(self.video_widget, self)
        self._render_freeze_shortcut = QShortcut(QKeySequence("F9"), self)
        self._render_freeze_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self._render_freeze_shortcut.activated.connect(self._toggle_video_render_test)
        self.channel = QWebChannel(self.page)
        self.channel.registerObject("samNative", self.bridge)
        self.page.setWebChannel(self.channel)
        self.web.hide()

        self._url = url
        self._render_bootstrapped = False
        self.show()
        # resizeEvent/_sync_layers must leave the GL widget visible until its
        # first initializeGL callback. Only then can libmpv create its Render
        # Context. The HTML overlay stays hidden during this bootstrap.
        self.video_widget.setGeometry(central.rect())
        self.video_widget.show()
        self.video_widget.raise_()
        self.video_widget.update()
        QApplication.processEvents()
        QApplication.processEvents()
        try:
            self.video_widget.ensure_render_context()
            self._render_bootstrapped = True
            self.video_widget._log("OpenGL bootstrap completed before WebEngine overlay was shown")
        except Exception:
            self.bridge.close()
            raise

        # Now the GL context and libmpv Render Context exist. It is safe to hide
        # the video surface until the HTML player reports the actual <video>
        # rectangle, and to reveal/load WebEngine above it.
        self._sync_layers()
        self.web.show()
        self.web.raise_()
        self.web.load(QUrl(url))

    def _toggle_video_render_test(self) -> None:
        frozen = self.video_widget.toggle_render_freeze()
        suffix = " [F9 TEST: VIDEO FROZEN]" if frozen else ""
        self.setWindowTitle("Stream Archive Manager Player" + suffix)

    def resizeEvent(self, event: Any) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_layers()

    def _sync_layers(self) -> None:
        if self._closing:
            return
        rect = self.centralWidget().rect()
        self.web.setGeometry(rect)
        if not hasattr(self, "bridge") or not hasattr(self, "video_widget"):
            return
        # Keep the video surface tied to the HTML <video> element's rectangle.
        # The WebEngine ResizeObserver sends the refreshed rect after a resize.
        # Resetting it to the whole window here would cover the chat/timeline.
        if self.video_widget._render_context is None:
            # During startup, keep the GL widget exposed and above the hidden
            # WebEngine view. Hiding it here prevents Qt from ever calling
            # initializeGL(), which leaves context() invalid forever.
            self.video_widget.setGeometry(rect)
            self.video_widget.show()
            self.video_widget.raise_()
            return
        if self.bridge._video_rect is None:
            self.video_widget.hide()
        else:
            x, y, width, height = self.bridge._video_rect
            self.video_widget.setGeometry(x, y, width, height)
            self.video_widget.show()
        self.video_widget.lower()
        if self.web.isVisible():
            self.web.raise_()

    def set_native_fullscreen(self, active: bool) -> None:
        active = bool(active)
        if active == self._native_fullscreen:
            return
        if active:
            self._was_maximized = self.isMaximized()
            self._native_fullscreen = True
            self.showFullScreen()
        else:
            self._native_fullscreen = False
            if self._was_maximized:
                self.showMaximized()
            else:
                self.showNormal()
        QTimer.singleShot(0, self._sync_layers)

    def _handle_fullscreen_request(self, request: Any) -> None:
        request.accept()
        if request.toggleOn():
            self._was_maximized = self.isMaximized()
            self.showFullScreen()
        elif self._was_maximized:
            self.showMaximized()
        else:
            self.showNormal()
        self._sync_layers()

    def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        try:
            self.bridge.close()
        except Exception:
            pass
        super().close()

    def closeEvent(self, event: Any) -> None:  # noqa: N802
        if not self._closing:
            self._closing = True
            try:
                self.bridge.close()
            except Exception:
                pass
        super().closeEvent(event)


def _ensure_qwebchannel_script() -> Path:
    from PySide6.QtCore import QFile, QIODevice

    resource = QFile(":/qtwebchannel/qwebchannel.js")
    if not resource.open(QIODevice.OpenModeFlag.ReadOnly):
        raise RuntimeError("Не удалось прочитать встроенный Qt WebChannel JS. Проверь установку PySide6.")
    try:
        payload = bytes(resource.readAll())
    finally:
        resource.close()
    if not payload:
        raise RuntimeError("Встроенный Qt WebChannel JS пустой.")
    static_dir = ROOT / "static"
    static_dir.mkdir(parents=True, exist_ok=True)
    destination = static_dir / "qwebchannel.js"
    if not destination.is_file() or destination.read_bytes() != payload:
        temporary = destination.with_suffix(".js.tmp")
        temporary.write_bytes(payload)
        temporary.replace(destination)
    return destination


def run_mpv_shell(url: str) -> int:
    # This must happen before QApplication and before the first QQuickWidget /
    # QQuickWindow is constructed. QSurfaceFormat alone does NOT select the
    # Qt Quick QRhi backend on Qt 6 (Windows defaults to Direct3D 11).
    if QApplication.instance() is not None:
        raise RuntimeError(
            "Qt graphics backend was initialized too early. "
            "run_mpv_shell() must configure Qt Quick before QApplication is created."
        )

    requested_api = QSGRendererInterface.GraphicsApi.OpenGL
    try:
        QQuickWindow.setGraphicsApi(requested_api)
        actual_api = QQuickWindow.graphicsApi()
    except Exception as exc:
        raise RuntimeError(
            f"Не удалось выбрать OpenGL для Qt Quick/QRhi: {type(exc).__name__}: {exc}"
        ) from exc
    if actual_api != requested_api:
        raise RuntimeError(
            f"Qt Quick выбрал несовместимый graphics API: {actual_api!r}; "
            "для libmpv требуется OpenGL. Проверь QSG_RHI_BACKEND=opengl."
        )

    _graphics_log = ROOT / "mpv-player.log"
    try:
        with _graphics_log.open("a", encoding="utf-8") as stream:
            stream.write(
                f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Qt Quick graphics API forced to OpenGL; "
                f"QSG_RHI_BACKEND={os.environ.get('QSG_RHI_BACKEND')!r}; "
                f"previous={_previous_qsg_backend!r}; QT_OPENGL={os.environ.get('QT_OPENGL')!r}\n"
            )
    except OSError:
        pass

    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_UseDesktopOpenGL)
    fmt = QSurfaceFormat()
    fmt.setRenderableType(QSurfaceFormat.RenderableType.OpenGL)
    fmt.setVersion(3, 2)
    fmt.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
    fmt.setSwapBehavior(QSurfaceFormat.SwapBehavior.DoubleBuffer)
    fmt.setDepthBufferSize(0)
    fmt.setStencilBufferSize(0)
    fmt.setSamples(0)
    fmt.setAlphaBufferSize(8)
    QSurfaceFormat.setDefaultFormat(fmt)

    app = QApplication.instance() or QApplication(sys.argv[:1])
    # Qt may change LC_NUMERIC during QApplication construction; libmpv
    # requires a dot decimal separator for its option/API parsing.
    locale.setlocale(locale.LC_NUMERIC, "C")
    app.setApplicationName("Stream Archive Manager")
    app.setQuitOnLastWindowClosed(True)
    _ensure_qwebchannel_script()

    player_windows: list[MpvPlayerWindow] = []

    def create_player_window() -> QWebEnginePage:
        window = MpvPlayerWindow(app, "about:blank", create_player_window)
        player_windows.append(window)
        return window.page

    dashboard = DashboardWindow(app, url, create_player_window)
    dashboard.show()
    result = app.exec()
    for window in list(player_windows):
        try:
            window.close()
        except Exception:
            pass
    return int(result)
