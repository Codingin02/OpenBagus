"""Unit tests for Desktop GUI API, bootstrap mode routing, CUDA DLL pathing, and companion IPC safety."""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openbagus.ai.providers.base import ChatMessage
from openbagus.ai.providers.llama_server import LlamaServerProvider
from openbagus.cli import OpenBagusShell
from openbagus.companion.controller import CompanionController, IPC_HOST, IPC_PORT
from openbagus.gui.app import OpenBagusDesktopAPI, _start_focus_listener, send_focus_to_running_gui
from openbagus.intelligence.local_language import get_llama_server_exe
from openbagus.voice.asr_engine import _register_nvidia_dll_paths
from openbagus.voice.audio_playback import AudioPlaybackManager


class TestDesktopGUIAndLaunch(unittest.TestCase):
    """Targeted regression tests for Windows Desktop GUI and launch reliability fixes."""

    def test_gui_ui_html_and_brand_icons_exist(self):
        root = Path(__file__).resolve().parent.parent
        self.assertTrue((root / "openbagus" / "gui" / "ui.html").is_file())
        self.assertTrue((root / "assets" / "openbagus.ico").is_file())
        self.assertTrue((root / "assets" / "openbagus.png").is_file())

    def test_desktop_api_state_and_mode_sync(self):
        shell = OpenBagusShell()
        api = OpenBagusDesktopAPI(
            shell=shell,
            startup_report={"state": "READY", "model": "Qwen3-4B-Q4_K_M.gguf", "warmup_done": True},
            auto_launch_companion=False,
        )
        st = api.get_state()
        self.assertIn("startup", st)
        self.assertTrue(st["startup"]["warmup_done"])
        self.assertEqual(st["startup"]["model"], "Qwen3-4B-Q4_K_M.gguf")

        api._append_message("user", "Halo Bagusmax")
        api._append_message("assistant", "Halo, ada yang bisa saya bantu?")
        st_after = api.get_state()
        self.assertEqual(len(st_after["messages"]), 2)
        self.assertEqual(st_after["messages"][0]["role"], "user")
        self.assertEqual(st_after["messages"][1]["content"], "Halo, ada yang bisa saya bantu?")

    def test_notify_ui_skips_after_mark_closing(self):
        shell = OpenBagusShell()
        api = OpenBagusDesktopAPI(shell=shell, auto_launch_companion=False)
        mock_win = MagicMock()
        api.attach_window(mock_win)
        api._notify_ui()
        self.assertEqual(mock_win.evaluate_js.call_count, 1)
        api.mark_closing()
        api._notify_ui()
        self.assertEqual(mock_win.evaluate_js.call_count, 1)

    def test_get_llama_server_exe_prefers_frozen_bundle_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundled = Path(tmp) / "llama_server" / ("llama-server.exe" if os.name == "nt" else "llama-server")
            bundled.parent.mkdir(parents=True)
            bundled.write_bytes(b"exe")
            with patch.dict(os.environ, {}, clear=False), \
                 patch.object(sys, "frozen", True, create=True), \
                 patch.object(sys, "_MEIPASS", tmp, create=True):
                os.environ.pop("OPENBAGUS_LLAMA_SERVER", None)
                os.environ.pop("OPENBAGUS_LLAMA_CLI", None)
                self.assertEqual(get_llama_server_exe(), bundled)

    def test_llama_server_provider_enable_thinking_and_reasoning_trace(self):
        fake_resp = MagicMock()
        fake_resp.__enter__.return_value.read.return_value = json.dumps({
            "model": "Qwen3-4B-Q4_K_M.gguf",
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "content": "IHSG adalah indeks saham gabungan.",
                    "reasoning_content": "Internal deep analysis trace.",
                },
            }],
            "usage": {"completion_tokens": 12},
        }).encode("utf-8")
        p = LlamaServerProvider(server_bin=Path("llama-server.exe"), model_path=Path("Qwen3-4B-Q4_K_M.gguf"), think=True)
        with patch.object(p, "_ensure_server", return_value=49999), \
             patch("openbagus.ai.providers.llama_server.urllib.request.urlopen", return_value=fake_resp) as urlopen:
            res = p.generate([ChatMessage(role="user", content="Apa itu IHSG?")])
        sent = json.loads(urlopen.call_args.args[0].data.decode("utf-8"))
        self.assertTrue(sent["chat_template_kwargs"]["enable_thinking"])
        self.assertEqual(res.content, "IHSG adalah indeks saham gabungan.")
        self.assertEqual(getattr(res, "thinking_trace", ""), "Internal deep analysis trace.")

    def test_single_instance_focus_listener_roundtrip(self):
        focused = [False]
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp)
            handle = _start_focus_listener(user_dir, lambda: focused.__setitem__(0, True))
            try:
                self.assertIsNotNone(handle)
                assert handle is not None
                self.assertTrue(handle.info_path.is_file())
                ok = send_focus_to_running_gui(user_dir)
                self.assertTrue(ok)
                self.assertTrue(focused[0])
            finally:
                if handle is not None:
                    handle.close()

    def test_companion_port_picker_avoids_busy_default_port(self):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            blocker.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            blocker.bind((IPC_HOST, 0))
            busy_port = blocker.getsockname()[1]
            with patch("openbagus.companion.controller.IPC_PORT", busy_port):
                chosen = CompanionController._pick_ipc_port()
                self.assertNotEqual(chosen, busy_port)
                self.assertGreater(chosen, 0)
        finally:
            blocker.close()

    def test_frozen_nvidia_cuda_dll_paths_registered(self):
        with tempfile.TemporaryDirectory() as tmp:
            cuda_dir = Path(tmp) / "nvidia" / "cublas" / "bin"
            llama_dir = Path(tmp) / "llama_server"
            ct2_dir = Path(tmp) / "ctranslate2"
            cuda_dir.mkdir(parents=True)
            llama_dir.mkdir(parents=True)
            ct2_dir.mkdir(parents=True)
            old_path = os.environ.get("PATH", "")
            try:
                with patch.object(sys, "frozen", True, create=True), patch.object(sys, "_MEIPASS", tmp, create=True):
                    _register_nvidia_dll_paths()
                new_path = os.environ.get("PATH", "")
                self.assertIn(str(cuda_dir), new_path)
                self.assertIn(str(llama_dir), new_path)
                self.assertIn(str(ct2_dir), new_path)
            finally:
                os.environ["PATH"] = old_path

    def test_persistent_audio_playback_rapid_multichunk_barge_in_no_heap_crash(self):
        """Regression for 0xC0000374: multi-chunk enqueue + instant stop_playback cycles must reuse one stream safely."""
        import numpy as np
        import threading
        import time

        interrupted = []
        pm = AudioPlaybackManager(on_interrupted=lambda: interrupted.append(True))
        try:
            for turn in range(6):
                gen_id = pm.new_turn()
                for c in range(5):
                    chunk = (0.04 * np.sin(np.linspace(0, 8 * np.pi, 4410))).astype(np.float32)
                    pm.enqueue(chunk, samplerate=22050, generation_id=gen_id)
                time.sleep(0.03)
                pm.stop_playback(interrupted=True)
                self.assertFalse(pm.is_playing)
                self.assertEqual(pm.queue_size, 0)
            self.assertGreaterEqual(len(interrupted), 1)
        finally:
            pm.close()
        self.assertIsNone(pm._stream)

    def test_concurrent_companion_show_serializes_launch(self):
        """Regression: concurrent CompanionController.show() callers must never spawn duplicate renderers."""
        import threading
        import time

        ctrl = CompanionController()
        launch_calls = 0
        running_flag = [False]
        mock_proc = MagicMock()
        mock_proc.poll.return_value = None
        mock_proc.pid = 43210

        def fake_launch():
            nonlocal launch_calls
            launch_calls += 1
            time.sleep(0.05)
            ctrl._process = mock_proc
            running_flag[0] = True
            return True

        with patch.object(ctrl, "_is_running", side_effect=lambda: running_flag[0]), \
             patch.object(ctrl, "_connect", return_value=False), \
             patch.object(ctrl, "_launch", side_effect=fake_launch), \
             patch.object(ctrl, "_send_event", return_value=True):
            barrier = threading.Barrier(4)
            results = []

            def worker():
                barrier.wait()
                results.append(ctrl.show())

            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=2.0)

        self.assertEqual(results, [True, True, True, True])
        self.assertEqual(launch_calls, 1)

    def test_companion_handshake_accepts_venv_child_ppid_and_rejects_foreign_pid(self):
        """Windows venvlauncher spawns grandchild python.exe; handshake must accept matching ppid/token."""
        ctrl = CompanionController()
        mock_proc = MagicMock()
        mock_proc.pid = 2360
        ctrl._process = mock_proc
        ctrl._launch_token = "tok_expected"

        # Accept child whose ppid matches venvlauncher PID + token
        mock_sock = MagicMock()
        mock_sock.recv.side_effect = [
            json.dumps({
                "status": "ok",
                "app": "openbagus_companion",
                "pid": 7308,
                "ppid": 2360,
                "token": "tok_expected",
                "readiness": {"is_fully_ready": True},
            }).encode("utf-8") + b"\n"
        ]
        ctrl._sock = mock_sock
        self.assertTrue(ctrl._verify_handshake())

        # Reject foreign process with mismatched pid/ppid and mismatched token
        mock_sock2 = MagicMock()
        mock_sock2.recv.side_effect = [
            json.dumps({
                "status": "ok",
                "app": "openbagus_companion",
                "pid": 9999,
                "ppid": 1111,
                "token": "tok_other",
                "readiness": {"is_fully_ready": True},
            }).encode("utf-8") + b"\n"
        ]
        ctrl._sock = mock_sock2
        self.assertFalse(ctrl._verify_handshake())

    def test_audio_capture_falls_back_when_primary_start_raises_host_error(self):
        """Capture start must fall back cleanly to 1ch WASAPI / DirectSound if 2ch throws PaErrorCode -9999."""
        from openbagus.voice.audio_capture import AudioCaptureStream

        stream_obj = AudioCaptureStream(device_id=18)
        calls = []

        class FakeStream:
            def __init__(self, ch, dev):
                self.ch = ch
                self.dev = dev
                self.active = True

            def start(self):
                if self.ch == 2:
                    raise RuntimeError("Error starting stream: Windows WDM-KS error -9999")

            def stop(self):
                self.active = False

            def close(self):
                self.active = False

        def fake_input_stream(**kwargs):
            calls.append((kwargs["device"], kwargs["samplerate"], kwargs["channels"]))
            return FakeStream(kwargs["channels"], kwargs["device"])

        fake_dev = {"name": "Microphone Array (Realtek(R) Audio)", "default_samplerate": 48000.0, "max_input_channels": 2}
        with patch("openbagus.voice.audio_capture.AudioDeviceManager.is_available", return_value=True), \
             patch("openbagus.voice.audio_capture.AudioDeviceManager.list_input_devices", return_value=[]), \
             patch("openbagus.voice.audio_capture.sd.query_devices", return_value=fake_dev), \
             patch("openbagus.voice.audio_capture.sd.InputStream", side_effect=fake_input_stream):
            ok = stream_obj.start()
            try:
                self.assertTrue(ok)
                self.assertEqual(calls, [(18, 48000, 2), (18, 48000, 1)])
                self.assertEqual(stream_obj._device_channels, 1)
            finally:
                stream_obj.stop()

    def test_brand_icons_have_transparent_background(self):
        import numpy as np
        from PIL import Image

        root = Path(__file__).resolve().parent.parent
        for rel in ("assets/openbagus.png", "assets/openbagus.ico"):
            arr = np.array(Image.open(root / rel).convert("RGBA"))
            self.assertEqual(int(arr[0, 0, 3]), 0, f"{rel} top-left corner must be transparent")
            self.assertEqual(int(arr[0, -1, 3]), 0, f"{rel} top-right corner must be transparent")
            trans_ratio = float(np.mean(arr[:, :, 3] == 0))
            self.assertGreaterEqual(trans_ratio, 0.30, f"{rel} should have no box background")

    def test_installer_creates_only_single_openbagus_shortcut(self):
        iss = (Path(__file__).resolve().parent.parent / "packaging" / "windows" / "OpenBagus.iss").read_text(encoding="utf-8")
        icons_section = iss.split("[Icons]", 1)[1].split("[", 1)[0]
        self.assertNotIn("OpenBagus CLI", icons_section)
        self.assertNotIn("OpenBagus Diagnostics", icons_section)
        self.assertIn(r'{userdesktop}\OpenBagus', icons_section)
        self.assertIn(r'{userprograms}\OpenBagus\OpenBagus', icons_section)
        self.assertIn("[InstallDelete]", iss)
        self.assertIn("OpenBagus CLI.lnk", iss)
        self.assertIn("OpenBagus Diagnostics.lnk", iss)

    def test_autonomous_open_cli_diagnostics_and_logs_intents(self):
        from openbagus.ai.harness.orchestrator import AgentHarness

        harness = AgentHarness()
        r_cli = harness.run("tolong bukain OpenBagus CLI dong")
        self.assertEqual(r_cli.ui_action, {"type": "open_cli"})
        r_diag = harness.run("buka OpenBagus Diagnostic")
        self.assertEqual(r_diag.ui_action, {"type": "open_diagnostics"})
        r_log = harness.run("bukain folder log")
        self.assertEqual(r_log.ui_action, {"type": "open_logs"})

        shell = OpenBagusShell()
        api = OpenBagusDesktopAPI(shell=shell, auto_launch_companion=False)
        with patch("openbagus.gui.app.subprocess.Popen") as popen:
            api.handle_ui_action({"type": "open_cli"})
            self.assertIn("--shared", popen.call_args.args[0])
            api.handle_ui_action({"type": "open_diagnostics"})
            self.assertIn("--diagnostics", popen.call_args.args[0])

    def test_managed_llama_server_attach_does_not_kill_external_on_stop(self):
        from openbagus.intelligence.local_language import _ManagedLlamaServer

        fake_resp = MagicMock()
        fake_resp.__enter__.return_value.status = 200
        with patch("openbagus.intelligence.local_language.urllib.request.urlopen", return_value=fake_resp):
            ok = _ManagedLlamaServer.attach(54321, Path("llama-server.exe"), Path("Qwen3-4B-Q4_K_M.gguf"), backend="CUDA")
            self.assertTrue(ok)
            self.assertTrue(_ManagedLlamaServer._external)
            self.assertEqual(_ManagedLlamaServer._port, 54321)
            _ManagedLlamaServer.stop()
            self.assertFalse(_ManagedLlamaServer._external)
            self.assertIsNone(_ManagedLlamaServer._port)


if __name__ == "__main__":
    unittest.main()
