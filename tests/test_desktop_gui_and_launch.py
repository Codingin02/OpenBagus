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

from openbagus.cli import OpenBagusShell
from openbagus.companion.controller import CompanionController, IPC_HOST, IPC_PORT
from openbagus.gui.app import OpenBagusDesktopAPI, _start_focus_listener, send_focus_to_running_gui
from openbagus.voice.asr_engine import _register_nvidia_dll_paths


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
            startup_report={"state": "READY", "model": "qwen3.5:2b-q4_K_M", "warmup_done": True},
            auto_launch_companion=False,
        )
        st = api.get_state()
        self.assertIn("startup", st)
        self.assertTrue(st["startup"]["warmup_done"])
        self.assertEqual(st["startup"]["model"], "qwen3.5:2b-q4_K_M")

        api._append_message("user", "Halo Bagusmax")
        api._append_message("assistant", "Halo, ada yang bisa saya bantu?")
        st_after = api.get_state()
        self.assertEqual(len(st_after["messages"]), 2)
        self.assertEqual(st_after["messages"][0]["role"], "user")
        self.assertEqual(st_after["messages"][1]["content"], "Halo, ada yang bisa saya bantu?")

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
            cuda_dir = Path(tmp) / "ollama" / "lib" / "ollama" / "cuda_v12"
            ct2_dir = Path(tmp) / "ctranslate2"
            cuda_dir.mkdir(parents=True)
            ct2_dir.mkdir(parents=True)
            old_path = os.environ.get("PATH", "")
            try:
                with patch.object(sys, "frozen", True, create=True), patch.object(sys, "_MEIPASS", tmp, create=True):
                    _register_nvidia_dll_paths()
                new_path = os.environ.get("PATH", "")
                self.assertIn(str(cuda_dir), new_path)
                self.assertIn(str(ct2_dir), new_path)
            finally:
                os.environ["PATH"] = old_path


if __name__ == "__main__":
    unittest.main()
