"""Native Windows Desktop GUI controller & pywebview bridge for OpenBagus."""

from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)


def _ts_label() -> str:
    return time.strftime("%H:%M:%S")


class OpenBagusDesktopAPI:
    """Thread-safe bridge exposed to pywebview JS UI, driving OpenBagusShell cleanly."""

    def __init__(
        self,
        shell: Any,
        startup_report: dict[str, Any] | None = None,
        warmup_callback: Callable[[Callable[[dict[str, Any]], None]], None] | None = None,
        auto_launch_companion: bool = True,
        auto_start_live: bool = False,
    ) -> None:
        self.shell = shell
        self._lock = threading.RLock()
        self._startup_report: dict[str, Any] = dict(startup_report or getattr(shell, "startup_report", {}) or {})
        self._startup_report.setdefault("warmup_done", False)
        self._messages: list[dict[str, Any]] = []
        self._msg_counter: int = 0
        self._is_busy: bool = False
        self._live_transitioning: bool = False
        self._last_live_snapshot: dict[str, Any] = {
            "live_running": False,
            "companion_active": False,
            "character_form": "WHITE",
            "mic_status": "-",
            "speaker_status": "-",
            "listening": False,
        }
        self._window: Any = None
        self._closing: bool = False
        self._force_quit: bool = False
        self._chat_visible: bool = False
        self._warmup_callback = warmup_callback
        self._auto_launch_companion = auto_launch_companion
        self._auto_start_live = auto_start_live
        self._companion_requested_close = False
        self._on_quit_callback: Callable[[], None] | None = None
        self._on_open_chart_callback: Callable[[dict[str, Any]], None] | None = None
        self._poller_stop = threading.Event()

    def attach_window(self, window: Any) -> None:
        self._window = window

    def mark_closing(self) -> None:
        self._closing = True
        self._poller_stop.set()
        self._window = None

    def show_chat_window(self) -> dict[str, Any]:
        win = self._window
        if win is not None:
            try:
                win.show()
                win.restore()
                self._chat_visible = True
            except Exception:
                pass
        return {"ok": True, "visible": self._chat_visible}

    def hide_chat_window(self) -> dict[str, Any]:
        win = self._window
        if win is not None:
            try:
                win.hide()
                self._chat_visible = False
            except Exception:
                pass
        return {"ok": True, "visible": self._chat_visible}

    def toggle_chat_window(self) -> dict[str, Any]:
        return self.hide_chat_window() if self._chat_visible else self.show_chat_window()

    def quit_application(self) -> dict[str, Any]:
        self._force_quit = True
        self._poller_stop.set()
        cb = self._on_quit_callback
        if cb is not None:
            try:
                cb()
            except Exception:
                pass
        return {"ok": True}

    def handle_ui_action(self, action: dict[str, Any]) -> None:
        if not isinstance(action, dict):
            return
        atype = str(action.get("type", "")).lower()
        if atype == "open_chat":
            self.show_chat_window()
        elif atype == "hide_chat":
            self.hide_chat_window()
        elif atype == "toggle_chat":
            self.toggle_chat_window()
        elif atype == "open_cli":
            self.open_cli_terminal()
        elif atype == "open_diagnostics":
            self.open_diagnostics()
        elif atype == "open_logs":
            self.open_logs_folder()
        elif atype == "open_chart":
            cb = self._on_open_chart_callback
            if cb is not None:
                try:
                    cb(action)
                except Exception as exc:
                    logger.warning("open_chart callback error: %s", exc)
        elif atype == "quit_app":
            self.quit_application()

    def _start_companion_action_poller(self) -> None:
        def _poll() -> None:
            while not self._poller_stop.is_set() and not self._closing:
                comp = getattr(self.shell, "_companion", None)
                if comp is not None and comp._is_connected():
                    try:
                        actions = comp.poll_ui_actions()
                        for act in actions:
                            if act == "toggle_chat":
                                self.toggle_chat_window()
                            elif act == "open_cli":
                                self.open_cli_terminal()
                            elif act == "open_diagnostics":
                                self.open_diagnostics()
                            elif act == "mode_fast":
                                self.set_mode("FAST")
                            elif act == "mode_deep":
                                self.set_mode("DEEP_REASONING")
                            elif act == "toggle_mute":
                                self.toggle_mute()
                            elif act == "stop_speaking":
                                self.stop_speaking()
                            elif act.startswith("dance:"):
                                track = act.split(":", 1)[1]
                                self._trigger_dance_with_audio(track)
                            elif act == "quit_app":
                                self.quit_application()
                    except Exception:
                        pass
                self._poller_stop.wait(0.30)

        threading.Thread(target=_poll, daemon=True, name="OpenBagusCompanionActionPoller").start()

    def _append_message(
        self,
        role: str,
        content: str,
        label: str | None = None,
        meta: str | None = None,
    ) -> None:
        cleaned = (content or "").strip()
        if not cleaned:
            return
        with self._lock:
            self._msg_counter += 1
            self._messages.append({
                "id": self._msg_counter,
                "role": role,
                "content": cleaned,
                "label": label or ("Anda" if role == "user" else ("Sistem" if role == "system" else "OpenBagus")),
                "meta": meta or "",
                "time": _ts_label(),
            })
            if len(self._messages) > 200:
                self._messages = self._messages[-200:]
        self._notify_ui()

    def _notify_ui(self) -> None:
        if self._closing:
            return
        win = self._window
        if win is None:
            return
        try:
            win.evaluate_js("window.refreshState && window.refreshState()")
        except Exception:
            pass

    def update_startup_report(self, updates: dict[str, Any]) -> None:
        with self._lock:
            self._startup_report.update(updates)
            self.shell.startup_report = dict(self._startup_report)
        self._notify_ui()

    def start_background_initialization(self) -> None:
        """Warm up local LLM, check data provider health, and open Bagusmax 3D (+ live voice in voice-first mode)."""

        def _init_worker() -> None:
            if self._warmup_callback is not None:
                try:
                    self._warmup_callback(self.update_startup_report)
                except Exception as exc:
                    logger.warning("Background warmup error: %s", exc)
                    self.update_startup_report({"state": "DEGRADED_READY", "warmup_done": True, "error": str(exc)})
            else:
                self.update_startup_report({"state": "READY", "warmup_done": True})

            if self._auto_start_live and not self._companion_requested_close:
                try:
                    res = self.shell.bagusmax_coordinator.start()
                    self._attach_voice_gui_callbacks()
                    self._start_companion_action_poller()
                    comp = getattr(self.shell, "_companion", None)
                    if comp is not None and comp._is_connected():
                        comp.trigger_gesture("wave")
                        comp.set_emotion("HAPPY", 3.5)
                    self._append_message("system", res.message.strip(), label="Bagusmax Live")
                except Exception as exc:
                    logger.warning("Auto-starting voice-first live session failed: %s", exc)
                    self._ensure_companion_open_only()
            elif self._auto_launch_companion and not self._companion_requested_close:
                self._ensure_companion_open_only()
                self._start_companion_action_poller()

        threading.Thread(target=_init_worker, daemon=True, name="OpenBagusGUIInit").start()

    def _ensure_companion_open_only(self) -> bool:
        try:
            from openbagus.companion.controller import CompanionController
            if self.shell._companion is None:
                self.shell._companion = CompanionController.get_instance()
            coord = self.shell.bagusmax_coordinator
            coord._companion = self.shell._companion
            cur_mode = getattr(self.shell, "current_mode", "FAST")
            self.shell._companion.set_mode(cur_mode)
            ok = self.shell._companion.show()
            if ok:
                self._append_message(
                    "system",
                    f"Bagusmax 3D aktif ({self.shell._companion.get_form()} — mode {cur_mode}). Klik 'Mulai Sesi Live' jika ingin mengaktifkan mikrofon suara.",
                    label="Bagusmax 3D",
                )
            return ok
        except Exception as exc:
            logger.warning("Auto-launching 3D companion failed: %s", exc)
            return False

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            transitioning = self._live_transitioning
            snapshot = dict(self._last_live_snapshot)
            coord = self.shell.bagusmax_coordinator

        if not transitioning:
            try:
                st = coord.status()
                snapshot = {
                    "live_running": bool(st.running),
                    "companion_active": bool(st.companion_active),
                    "character_form": st.character_form,
                    "mic_status": st.mic_status,
                    "speaker_status": st.speaker_status,
                    "listening": st.listening,
                }
                with self._lock:
                    self._last_live_snapshot = dict(snapshot)
            except Exception:
                pass

        with self._lock:
            vs = getattr(self.shell, "voice_session", None)
            mic_muted = bool(vs and getattr(vs.controller.capture_stream, "is_muted", False))

            return {
                "mode": getattr(self.shell, "current_mode", "FAST"),
                "startup": dict(self._startup_report),
                "companion_active": snapshot["companion_active"],
                "live_running": snapshot["live_running"],
                "live_transitioning": self._live_transitioning,
                "character_form": snapshot["character_form"],
                "mic_status": snapshot["mic_status"],
                "speaker_status": snapshot["speaker_status"],
                "listening": snapshot["listening"],
                "mic_muted": mic_muted,
                "is_busy": self._is_busy,
                "messages": list(self._messages),
            }

    def send_chat(self, text: str) -> dict[str, Any]:
        cleaned = (text or "").strip()
        if not cleaned:
            return {"accepted": False}
        with self._lock:
            if self._is_busy:
                return {"accepted": False, "reason": "busy"}
            self._is_busy = True

        self._append_message("user", cleaned)

        def _worker() -> None:
            try:
                if cleaned.startswith("/") or cleaned.lower().startswith(("bagus max", "exit", "quit")):
                    buf = io.StringIO()
                    norm = self.shell.precmd(cleaned)
                    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                        self.shell.onecmd(norm)
                    out = buf.getvalue().strip() or "Perintah selesai dijalankan."
                    self._append_message("system", out, label="Perintah")
                else:
                    from openbagus.ai.runtime.profiles import get_profile
                    mode = getattr(self.shell.provider_mgr, "_current_mode", getattr(self.shell, "current_mode", "FAST")) or "FAST"
                    self.shell.current_mode = mode
                    prof = get_profile(mode)
                    self.shell.runtime_profile = prof
                    resp = self.shell.agent_harness.run(
                        cleaned,
                        context=self.shell.working_context,
                        profile=prof,
                        mode=mode,
                    )
                    self.shell.last_agent_response = resp
                    if self.shell.working_context.active_ticker:
                        self.shell.session.last_asset = self.shell.working_context.active_ticker
                        self.shell.session.timeframe = self.shell.working_context.time_horizon
                    if self.shell.session.is_persistence_enabled():
                        from openbagus.ai.memory.session_store import SessionStore
                        SessionStore().save(self.shell.working_context)
                    meta = f"{resp.provider_name} • {resp.latency_ms:.0f} ms"
                    self._append_message("assistant", resp.content, label="Bagusmax", meta=meta)
                    if getattr(resp, "dance_audio", None):
                        self._trigger_dance_with_audio(str(resp.dance_audio))
                    else:
                        comp = getattr(self.shell, "_companion", None)
                        if comp is not None and comp._is_connected():
                            if getattr(resp, "gesture", None):
                                comp.trigger_gesture(str(resp.gesture))
                            if getattr(resp, "emotion", "NEUTRAL") != "NEUTRAL":
                                comp.set_emotion(str(resp.emotion))
                    if getattr(resp, "ui_action", None):
                        self.handle_ui_action(resp.ui_action)
            except Exception as exc:
                self._append_message("system", f"Gagal memproses permintaan: {exc}", label="Error")
            finally:
                with self._lock:
                    self._is_busy = False

        threading.Thread(target=_worker, daemon=True, name="OpenBagusGUIChat").start()
        return {"accepted": True}

    def set_mode(self, mode: str) -> dict[str, Any]:
        target = "deep" if "deep" in (mode or "").lower() else "fast"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.shell.do_mode(target)
        out = buf.getvalue().strip()
        if out:
            self._append_message("system", out, label="Mode")
        return {"ok": True, "mode": self.shell.current_mode}

    def _attach_voice_gui_callbacks(self) -> None:
        vs = getattr(self.shell, "voice_session", None)
        if not vs or getattr(vs, "_gui_hooked", False):
            return
        orig_user_cb = vs.controller.on_user_transcript
        orig_agent_cb = vs.controller.on_agent_response

        def _on_user(transcript: str, is_final: bool) -> None:
            if is_final and transcript:
                self._append_message("user", transcript, label="Anda (Suara)")
            if orig_user_cb:
                try:
                    orig_user_cb(transcript, is_final)
                except Exception:
                    pass

        def _on_agent(display_text: str, spoken_text: str) -> None:
            if display_text:
                mode_lbl = getattr(vs.controller.mode_controller, "current_mode", "FAST")
                self._append_message("assistant", display_text, label=f"Bagusmax ({mode_lbl})")
            if orig_agent_cb:
                try:
                    orig_agent_cb(display_text, spoken_text)
                except Exception:
                    pass

        vs.controller.on_user_transcript = _on_user
        vs.controller.on_agent_response = _on_agent
        vs.controller.on_ui_action = self.handle_ui_action
        vs._gui_hooked = True

    def start_live_session(self) -> dict[str, Any]:
        with self._lock:
            if self._live_transitioning:
                return {"ok": False, "reason": "transitioning"}
            self._live_transitioning = True
            self._companion_requested_close = False

        def _worker() -> None:
            try:
                res = self.shell.bagusmax_coordinator.start()
                self._attach_voice_gui_callbacks()
                self._append_message("system", res.message.strip(), label="Bagusmax Live")
            except Exception as exc:
                self._append_message("system", f"Gagal memulai sesi live: {exc}", label="Error")
            finally:
                with self._lock:
                    self._live_transitioning = False

        threading.Thread(target=_worker, daemon=True, name="OpenBagusLiveStart").start()
        return {"ok": True}

    def stop_live_session(self) -> dict[str, Any]:
        with self._lock:
            self._live_transitioning = True
            self._companion_requested_close = True

        def _worker() -> None:
            try:
                res = self.shell.bagusmax_coordinator.stop()
                self._append_message("system", res.message.strip(), label="Bagusmax Live")
            except Exception as exc:
                self._append_message("system", f"Gagal menghentikan sesi live: {exc}", label="Error")
            finally:
                with self._lock:
                    self._live_transitioning = False

        threading.Thread(target=_worker, daemon=True, name="OpenBagusLiveStop").start()
        return {"ok": True}

    def toggle_companion_only(self) -> dict[str, Any]:
        from openbagus.companion.controller import CompanionController
        if self.shell._companion is None:
            self.shell._companion = CompanionController.get_instance()
        coord = self.shell.bagusmax_coordinator
        coord._companion = self.shell._companion

        if self.shell._companion._is_running() and self.shell._companion._is_connected():
            self._companion_requested_close = True
            if coord.is_fully_ready():
                coord.stop()
            else:
                self.shell._companion.close()
            self._append_message("system", "Jendela 3D Bagusmax ditutup.", label="Bagusmax 3D")
            return {"active": False}

        def _worker() -> None:
            self._companion_requested_close = False
            self._ensure_companion_open_only()

        threading.Thread(target=_worker, daemon=True, name="OpenBagus3DToggle").start()
        return {"active": True}

    def toggle_mute(self) -> dict[str, Any]:
        vs = getattr(self.shell, "voice_session", None)
        if not vs:
            return {"ok": False}
        new_muted = not bool(vs.controller.capture_stream.is_muted)
        vs.set_muted(new_muted)
        return {"ok": True, "muted": new_muted}

    def stop_speaking(self) -> dict[str, Any]:
        vs = getattr(self.shell, "voice_session", None)
        if vs:
            vs.stop_speaking()
        comp = getattr(self.shell, "_companion", None)
        if comp is not None and comp._is_connected():
            comp.trigger_gesture("none")
        return {"ok": True}

    def _trigger_dance_with_audio(self, track_name: str) -> None:
        dur_s = 4.2 if track_name == "jokowi_joget" else 11.5
        comp = getattr(self.shell, "_companion", None)
        if comp is not None and comp._is_connected():
            comp.trigger_gesture(track_name, duration=dur_s)
            comp.set_emotion("HAPPY", duration=dur_s)

        def _play() -> None:
            try:
                from openbagus.voice.dance_audio import DanceAudioSynthesizer
                vs = getattr(self.shell, "voice_session", None)
                pm = vs.controller.playback_manager if vs else None
                tts = vs.controller.tts_engine if vs else None
                stop_ev = vs.controller.interruption.get_cancellation_event() if vs else None
                if pm is None:
                    from openbagus.voice.audio_playback import AudioPlaybackManager
                    pm = AudioPlaybackManager()
                DanceAudioSynthesizer.play_dance_audio(
                    track_name=track_name,
                    playback_manager=pm,
                    stop_event=stop_ev,
                    tts_engine=tts,
                    duration_s=4.0 if track_name == "jokowi_joget" else 11.4,
                )
            except Exception as exc:
                logger.warning("Dance audio playback failed: %s", exc)

        threading.Thread(target=_play, daemon=True, name="OpenBagusDanceAudio").start()

    def test_voice(self) -> dict[str, Any]:
        def _worker() -> None:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.shell.do_voice("test")
            out = buf.getvalue().strip()
            if out:
                self._append_message("system", out, label="Tes Audio")

        threading.Thread(target=_worker, daemon=True, name="OpenBagusVoiceTest").start()
        return {"ok": True}

    def control_companion(self, action: str, val: Any = None) -> dict[str, Any]:
        comp = self.shell._companion
        if comp is None or not (comp._is_running() and comp._is_connected()):
            self._ensure_companion_open_only()
            comp = self.shell._companion
        if comp is None:
            return {"ok": False}
        if action == "view":
            comp.set_view(str(val or "front"))
        elif action == "gesture":
            comp.trigger_gesture(str(val or "wave"))
        elif action == "emotion":
            comp.set_emotion(str(val or "happy"))
        elif action == "rotate":
            cur = float(comp.get_transform_state().get("yaw_degrees", 0.0))
            comp.set_rotation(yaw=(cur + float(val or 90)) % 360.0)
        elif action == "reset":
            comp.reset_transform()
        return {"ok": True}

    def open_cli_terminal(self) -> dict[str, Any]:
        frozen = bool(getattr(sys, "frozen", False))
        try:
            if frozen:
                cli_exe = Path(sys.executable).parent / "OpenBagus-CLI.exe"
                cmd = [str(cli_exe), "--shared"] if cli_exe.is_file() else [sys.executable, "--cli", "--shared"]
            else:
                cmd = [sys.executable, "-m", "openbagus.bootstrap", "--cli", "--shared"]
            cflags = subprocess.CREATE_NEW_CONSOLE if os.name == "nt" else 0
            subprocess.Popen(cmd, creationflags=cflags)
            return {"ok": True}
        except Exception as exc:
            self._append_message("system", f"Gagal membuka CLI terminal: {exc}", label="Error")
            return {"ok": False, "error": str(exc)}

    def open_diagnostics(self) -> dict[str, Any]:
        frozen = bool(getattr(sys, "frozen", False))
        try:
            if frozen:
                cli_exe = Path(sys.executable).parent / "OpenBagus-CLI.exe"
                cmd = [str(cli_exe), "--diagnostics"] if cli_exe.is_file() else [sys.executable, "--diagnostics"]
            else:
                cmd = [sys.executable, "-m", "openbagus.bootstrap", "--diagnostics"]
            cflags = subprocess.CREATE_NEW_CONSOLE if os.name == "nt" else 0
            subprocess.Popen(cmd, creationflags=cflags)
            return {"ok": True}
        except Exception as exc:
            self._append_message("system", f"Gagal membuka OpenBagus Diagnostics: {exc}", label="Error")
            return {"ok": False, "error": str(exc)}

    def open_logs_folder(self) -> dict[str, Any]:
        logs_dir = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "OpenBagus" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        try:
            if os.name == "nt":
                os.startfile(str(logs_dir))  # type: ignore[attr-defined]
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


class _FocusListenerHandle:
    """Clean lifecycle wrapper for single-instance focus socket."""

    def __init__(self, sock: socket.socket, stop_flag: list[bool], info_path: Path) -> None:
        self._sock = sock
        self._stop_flag = stop_flag
        self.info_path = info_path

    def close(self) -> None:
        self._stop_flag[0] = True
        try:
            self._sock.close()
        except Exception:
            pass
        try:
            if self.info_path.is_file():
                self.info_path.unlink()
        except Exception:
            pass


def _start_focus_listener(user_dir: Path, on_focus: Callable[[], None]) -> _FocusListenerHandle | None:
    """Listen on loopback ephemeral port so relaunching OpenBagus focuses the active GUI."""
    info_path = user_dir / "gui_focus.json"
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        srv.bind(("127.0.0.1", 0))
        srv.listen(2)
        srv.settimeout(1.0)
        port = int(srv.getsockname()[1])
        user_dir.mkdir(parents=True, exist_ok=True)
        info_path.write_text(json.dumps({"port": port, "pid": os.getpid()}), encoding="utf-8")
    except Exception:
        try:
            srv.close()
        except Exception:
            pass
        return None

    stop_flag = [False]

    def _serve() -> None:
        while not stop_flag[0]:
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                try:
                    data = conn.recv(256)
                    if b"focus" in data:
                        on_focus()
                        conn.sendall(b"ok\n")
                except Exception:
                    pass

    threading.Thread(target=_serve, daemon=True, name="OpenBagusFocusListener").start()
    return _FocusListenerHandle(srv, stop_flag, info_path)


def send_focus_to_running_gui(user_dir: Path) -> bool:
    """Attempt to focus an already-running OpenBagus Desktop GUI instance."""
    info_path = user_dir / "gui_focus.json"
    if not info_path.is_file():
        return False
    try:
        data = json.loads(info_path.read_text(encoding="utf-8"))
        port = int(data["port"])
        with socket.create_connection(("127.0.0.1", port), timeout=1.5) as s:
            s.sendall(b"focus\n")
            resp = s.recv(32)
            return b"ok" in resp
    except Exception:
        return False


def launch_desktop_gui(
    shell: Any,
    startup_report: dict[str, Any] | None = None,
    warmup_callback: Callable[[Callable[[dict[str, Any]], None]], None] | None = None,
    user_dir: Path | None = None,
    auto_launch_companion: bool = True,
    start_hidden: bool = True,
    auto_start_live: bool = True,
) -> int:
    """Launch OpenBagus voice-first 3D Companion with on-demand hidden WebView2 chat & chart windows."""
    target_user_dir = user_dir or (Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "OpenBagus")
    api = OpenBagusDesktopAPI(
        shell=shell,
        startup_report=startup_report,
        warmup_callback=warmup_callback,
        auto_launch_companion=auto_launch_companion,
        auto_start_live=auto_start_live,
    )
    api._chat_visible = not start_hidden

    ui_html = Path(__file__).resolve().with_name("ui.html")
    if not ui_html.is_file():
        raise FileNotFoundError(f"GUI asset missing: {ui_html}")

    import webview

    window = webview.create_window(
        "OpenBagus — Bagusmax",
        url=ui_html.as_uri(),
        js_api=api,
        width=1160,
        height=760,
        min_size=(880, 600),
        background_color="#070b14",
        text_select=True,
        hidden=start_hidden,
    )
    api.attach_window(window)

    chart_windows: list[Any] = []

    def _open_chart_window(action: dict[str, Any]) -> None:
        html_path = action.get("html_path")
        if not html_path or not Path(html_path).is_file():
            return
        title = str(action.get("title") or "Grafik — OpenBagus")
        cw = webview.create_window(
            title,
            url=Path(html_path).as_uri(),
            width=1060,
            height=680,
            min_size=(640, 420),
            background_color="#070b14",
        )
        chart_windows.append(cw)

    api._on_open_chart_callback = _open_chart_window

    def _focus_window() -> None:
        try:
            comp = getattr(shell, "_companion", None)
            if comp is not None and comp._is_running():
                comp.show()
                comp.trigger_gesture("wave")
            elif api._chat_visible:
                window.show()
                window.restore()
            else:
                api.show_chat_window()
        except Exception:
            pass

    focus_handle = _start_focus_listener(target_user_dir, _focus_window)

    _closing_done = [False]
    _init_started = [False]

    def _cleanup_all() -> None:
        if _closing_done[0]:
            return
        _closing_done[0] = True
        api.mark_closing()
        try:
            if tray is not None:
                tray.stop()
        except Exception:
            pass
        try:
            shell._shutdown_live_services()
        except Exception:
            pass
        try:
            if shell.session.is_persistence_enabled():
                shell.session.save_persistent()
        except Exception:
            pass
        try:
            from openbagus.intelligence.local_language import LocalLanguageEngine
            LocalLanguageEngine.shutdown_runtime()
        except Exception:
            pass

    def _quit_app() -> None:
        _cleanup_all()
        for cw in list(chart_windows):
            try:
                cw.destroy()
            except Exception:
                pass
        try:
            window.destroy()
        except Exception:
            pass

    api._on_quit_callback = _quit_app

    def _on_loaded() -> None:
        if _init_started[0]:
            return
        _init_started[0] = True
        api.start_background_initialization()

    def _on_closing():
        # In voice-first mode, clicking [X] on the Chat window hides it instead of killing Bagusmax 3D!
        if start_hidden and not api._force_quit:
            try:
                window.hide()
                api._chat_visible = False
            except Exception:
                pass
            return False
        _cleanup_all()
        return True

    window.events.loaded += _on_loaded
    window.events.closing += _on_closing

    ico_candidate = Path(__file__).resolve().parents[2] / "assets" / "openbagus.ico"
    icon_arg = str(ico_candidate) if ico_candidate.is_file() else None

    tray = None
    try:
        from openbagus.gui.tray import OpenBagusTrayIcon

        def _on_tray_action(act: str) -> None:
            if act == "toggle_chat":
                api.toggle_chat_window()
            elif act == "mode_fast":
                api.set_mode("FAST")
            elif act == "mode_deep":
                api.set_mode("DEEP_REASONING")
            elif act == "toggle_mute":
                api.toggle_mute()
            elif act == "quit_app":
                api.quit_application()

        tray = OpenBagusTrayIcon(icon_path=ico_candidate if ico_candidate.is_file() else None, on_action=_on_tray_action)
        tray.start()
    except Exception:
        tray = None

    try:
        try:
            webview.start(_on_loaded, icon=icon_arg)
        except TypeError:
            webview.start(_on_loaded)
        return 0
    except Exception as exc:
        logger.warning("pywebview unavailable (%s); falling back to local Edge/browser app mode", exc)
        return _launch_local_browser_fallback(api, ui_html, focus_handle, _cleanup_all)
    finally:
        if focus_handle is not None:
            focus_handle.close()
        _cleanup_all()


def _launch_local_browser_fallback(
    api: OpenBagusDesktopAPI,
    ui_html: Path,
    focus_handle: _FocusListenerHandle | None,
    on_closing: Callable[[], None],
) -> int:
    """Fallback local-loopback web UI if WebView2 cannot initialize."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import webbrowser

    html_bytes = ui_html.read_text(encoding="utf-8")
    # Inject a lightweight fetch shim when window.pywebview is absent
    shim = """
    <script>
    if (!window.pywebview) {
      const post = async (fn, body={}) => (await fetch('/api/' + fn, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)})).json();
      window.pywebview = { api: {
        get_state: () => fetch('/api/get_state').then(r => r.json()),
        send_chat: (text) => post('send_chat', {text}),
        set_mode: (mode) => post('set_mode', {mode}),
        start_live_session: () => post('start_live_session'),
        stop_live_session: () => post('stop_live_session'),
        toggle_companion_only: () => post('toggle_companion_only'),
        toggle_mute: () => post('toggle_mute'),
        stop_speaking: () => post('stop_speaking'),
        test_voice: () => post('test_voice'),
        control_companion: (action, val) => post('control_companion', {action, val}),
        open_cli_terminal: () => post('open_cli_terminal'),
        open_diagnostics: () => post('open_diagnostics'),
        open_logs_folder: () => post('open_logs_folder'),
      }};
      window.addEventListener('DOMContentLoaded', () => window.dispatchEvent(new Event('pywebviewready')));
    }
    </script>
    """
    patched_html = html_bytes.replace("</body>", shim + "</body>").encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/" or self.path == "/index.html":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(patched_html)
            elif self.path == "/api/get_state":
                body = json.dumps(api.get_state()).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            payload = json.loads(raw.decode("utf-8") or "{}")
            fn = self.path.removeprefix("/api/")
            res: Any = {"ok": False}
            if fn == "send_chat":
                res = api.send_chat(payload.get("text", ""))
            elif fn == "set_mode":
                res = api.set_mode(payload.get("mode", "FAST"))
            elif fn == "start_live_session":
                res = api.start_live_session()
            elif fn == "stop_live_session":
                res = api.stop_live_session()
            elif fn == "toggle_companion_only":
                res = api.toggle_companion_only()
            elif fn == "toggle_mute":
                res = api.toggle_mute()
            elif fn == "stop_speaking":
                res = api.stop_speaking()
            elif fn == "test_voice":
                res = api.test_voice()
            elif fn == "control_companion":
                res = api.control_companion(payload.get("action", ""), payload.get("val"))
            elif fn == "open_cli_terminal":
                res = api.open_cli_terminal()
            elif fn == "open_diagnostics":
                res = api.open_diagnostics()
            elif fn == "open_logs_folder":
                res = api.open_logs_folder()
            body = json.dumps(res).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    api.start_background_initialization()
    webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        on_closing()
    return 0
