"""Targeted regression tests for OpenBagus V5.5:
- 32-joint GPU/CPU skeletal skinning (White & Armored) for gestures and emotions
- Zero user-visible 'Codex' labels in GUI / companion window
- ASR repetition loop sanitization & Indonesian wake-word normalization
- Expressive TTS prosody & zero-disk guarantee
- AgentHarness voice intents (wave, dance, angry, sad, open/hide chat, standalone chart popup)
- [MOOD:...] / [GESTURE:...] tag stripping
"""

from __future__ import annotations

import pathlib
import sys
import unittest
from unittest.mock import MagicMock, patch
import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from openbagus.ai.harness.orchestrator import AgentHarness
from openbagus.ai.memory.working_context import WorkingContext
from openbagus.companion.model_loader import build_articulated_mesh, compute_skin_matrices, get_model_asset
from openbagus.companion.renderer import CharacterAnimator
from openbagus.voice.asr_engine import LocalASREngine
from openbagus.voice.asr_normalizer import ASRFinancialNormalizer
from openbagus.voice.privacy import PrivacyGuard
from openbagus.voice.voice_processor import VoiceProfileProcessor


class TestV55SkeletalAndEmotions(unittest.TestCase):
    def test_rest_pose_skin_matrices_are_identity(self):
        for form in ("white", "armored"):
            mats = compute_skin_matrices(form, {})
            self.assertEqual(mats.shape, (32, 4, 4))
            for i in range(32):
                np.testing.assert_allclose(mats[i], np.eye(4, dtype=np.float32), atol=1e-5)

    def test_gestures_and_emotions_move_joints_and_vertices_cleanly(self):
        for form in ("white", "armored"):
            asset = get_model_asset(form)
            self.assertEqual(asset.joints_count, 32)
            self.assertIsNotNone(asset._skinned_vdata)
            self.assertEqual(asset._skinned_vdata.shape[1], 21)

            for gesture in ("wave", "dance", "angry", "sad", "cheer", "surprised", "confused", "bow"):
                anim = CharacterAnimator()
                anim.set_gesture(gesture)
                for _ in range(30):
                    anim.update(0.05)
                params = anim.get_params()
                mats = compute_skin_matrices(form, params)
                self.assertTrue(np.all(np.isfinite(mats)), f"Non-finite skin matrices for {form}/{gesture}")
                moved = any(not np.allclose(mats[j], np.eye(4, dtype=np.float32), atol=1e-2) for j in range(32))
                self.assertTrue(moved, f"No joints moved for {form}/{gesture}")

            # Spot-check CPU articulated fallback produces finite deformed (N, 11) output
            anim_w = CharacterAnimator()
            anim_w.set_gesture("wave")
            for _ in range(25):
                anim_w.update(0.05)
            v_wave, i_wave = build_articulated_mesh(form, anim_w.get_params())
            self.assertEqual(v_wave.shape, asset._neutral_vdata.shape)
            self.assertEqual(i_wave.shape, asset._neutral_idata.shape)
            self.assertTrue(np.all(np.isfinite(v_wave)))
            self.assertGreater(np.max(np.abs(v_wave[:, :3] - asset._neutral_vdata[:, :3])), 0.05)

    def test_no_user_visible_codex_in_gui_and_window_title(self):
        root = pathlib.Path(__file__).resolve().parent.parent
        ui_html = (root / "openbagus" / "gui" / "ui.html").read_text(encoding="utf-8")
        app_py = (root / "openbagus" / "gui" / "app.py").read_text(encoding="utf-8")
        rend_py = (root / "openbagus" / "companion" / "renderer.py").read_text(encoding="utf-8")
        self.assertNotIn("codex", ui_html.lower())
        self.assertNotIn("codex", app_py.lower())
        self.assertIn('glfw.create_window(interaction.win_w, interaction.win_h, "Bagusmax 3D"', rend_py)


class TestV55ASRAndTTS(unittest.TestCase):
    def test_repetition_loop_sanitizer_strips_hai_spam(self):
        raw = "Hai lah terus apa bedanya dengan yang lain kan ini anda bisa kontrol 3D nya hai hai hai hai hai hai hai hai hai hai hai"
        cleaned, changed = LocalASREngine._sanitize_repetition_loops(raw)
        self.assertTrue(changed)
        self.assertNotIn("hai hai hai", cleaned.lower())
        self.assertIn("kontrol 3D nya", cleaned)

        pure_loop, changed2 = LocalASREngine._sanitize_repetition_loops("hai hai hai hai hai hai hai")
        self.assertTrue(changed2)
        self.assertEqual(pure_loop, "")

    def test_wake_word_phonetic_normalization(self):
        res = ASRFinancialNormalizer.normalize("Hai ob-toba coba sapa dulu dong")
        self.assertIn("Bagusmax", res.normalized_text)
        self.assertNotIn("ob-toba", res.normalized_text.lower())

    def test_trim_silence_removes_dead_padding(self):
        sr = 16000
        speech = (0.15 * np.sin(np.linspace(0, 200, sr // 2))).astype(np.float32)
        padded = np.concatenate([np.zeros(sr, dtype=np.float32), speech, np.zeros(sr, dtype=np.float32)])
        trimmed = LocalASREngine._trim_silence(padded, sample_rate=sr)
        self.assertLess(len(trimmed), len(padded) * 0.65)
        self.assertGreater(len(trimmed), len(speech) * 0.9)

    def test_voice_processor_expressive_prosody_and_zero_disk(self):
        proc = VoiceProfileProcessor()
        sr = 22050
        base = (0.25 * np.sin(2 * np.pi * 220 * np.linspace(0, 0.8, int(sr * 0.8)))).astype(np.float32)
        neutral = proc.process(base, sample_rate=sr, emotion="NEUTRAL")
        happy = proc.process(base, sample_rate=sr, emotion="HAPPY")
        sad = proc.process(base, sample_rate=sr, emotion="SAD")
        quest = proc.process(base, sample_rate=sr, emotion="NEUTRAL", is_question=True)
        self.assertEqual(len(neutral), len(base))
        self.assertFalse(np.allclose(neutral, happy))
        self.assertFalse(np.allclose(neutral, sad))
        self.assertFalse(np.allclose(neutral, quest))
        audit = PrivacyGuard.verify_zero_persistent_audio()
        self.assertTrue(audit["zero_audio_persisted"])


class TestV55AgentVoiceFirstIntents(unittest.TestCase):
    def setUp(self):
        self.harness = AgentHarness()

    def test_expression_tag_extraction(self):
        text, mood, gest = AgentHarness._extract_expression_tags("[MOOD:ANGRY] [GESTURE:shake] Jangan begitu dong!")
        self.assertEqual(text, "Jangan begitu dong!")
        self.assertEqual(mood, "ANGRY")
        self.assertEqual(gest, "shake")

    def test_gesture_and_emotion_intents(self):
        with patch("openbagus.companion.controller.CompanionController.get_instance") as mock_get:
            mock_comp = MagicMock()
            mock_get.return_value = mock_comp

            r_wave = self.harness.run("Hai coba lu gestur sapa dulu dong", context=WorkingContext())
            self.assertEqual(r_wave.gesture, "wave")
            self.assertEqual(r_wave.emotion, "HAPPY")
            mock_comp.trigger_gesture.assert_called_with("wave")

            r_dance = self.harness.run("Coba menari sekarang", context=WorkingContext())
            self.assertIn(r_dance.gesture, ("dance", "prabowo_okegas"))
            self.assertEqual(r_dance.emotion, "HAPPY")

            r_angry = self.harness.run("Coba ekspresi marah", context=WorkingContext())
            self.assertEqual(r_angry.gesture, "angry")
            self.assertEqual(r_angry.emotion, "ANGRY")

            r_sad = self.harness.run("Coba muka sedih", context=WorkingContext())
            self.assertEqual(r_sad.gesture, "sad")
            self.assertEqual(r_sad.emotion, "SAD")

    def test_open_and_hide_chat_intents(self):
        r_open = self.harness.run("Tolong buka percakapan", context=WorkingContext())
        self.assertIsNotNone(r_open.ui_action)
        self.assertEqual(r_open.ui_action["type"], "open_chat")

        r_hide = self.harness.run("Tutup percakapan", context=WorkingContext())
        self.assertIsNotNone(r_hide.ui_action)
        self.assertEqual(r_hide.ui_action["type"], "hide_chat")

    def test_standalone_chart_intent_generates_html_without_chat(self):
        fake_bars = [
            {"time": 1735000000000 + i * 3600000, "open": 95000 + i * 100, "high": 95200 + i * 100, "low": 94800 + i * 100, "close": 95100 + i * 100, "volume": 1000.0}
            for i in range(15)
        ]
        mock_res = MagicMock(success=True, data={"bars": fake_bars})
        with patch("openbagus.data.registry.BinanceVisionCryptoProvider.fetch_ohlcv", return_value=mock_res):
            resp = self.harness.run("Tampilkan grafik BTC H1", context=WorkingContext())
        self.assertIsNotNone(resp.ui_action)
        self.assertEqual(resp.ui_action["type"], "open_chart")
        self.assertEqual(resp.ui_action["asset"], "BTC")
        self.assertTrue(pathlib.Path(resp.ui_action["html_path"]).is_file())


if __name__ == "__main__":
    unittest.main()
