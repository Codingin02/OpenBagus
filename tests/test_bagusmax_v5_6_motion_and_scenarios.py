"""Regression & acceptance suite for OpenBagus V5.6.

Verifies:
  1. All 12 Blender 5.3.1 baked skeletal JSON clips load cleanly with 32 unit quaternions
     and real non-identity finger articulation (Index/Middle/Ring/Thumb).
  2. Zero floating & zero balloon chest scaling (breath_y == 0.0, breath_scale == 1.0,
     lowest foot sole stays grounded near Y = 0.003 across all clips).
  3. Direct mouse limb & leg/foot dragging with analytic 2-bone IK + real gravity release.
  4. RAM-only Indonesian dance backsound synthesizer (prabowo_okegas / jokowi_joget)
     with zero disk audio writes & immediate stop_event abort.
  5. ConversationalEmotionEngine with >= 1,500 unique scenarios (direct dances,
     ASR typo tolerance, AND non-hijacking conversational mood mirroring).
  6. Runtime GLB SHA-256 checksums untouched.
"""

from __future__ import annotations

import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np

from openbagus.companion.animation_clips import AnimationClipLibrary, blend_poses
from openbagus.companion.emotion_engine import ConversationalEmotionEngine
from openbagus.companion.limb_ik import InteractiveLimbController, REST_POS, solve_two_bone_ik
from openbagus.companion.model_loader import (
    EXPECTED_ARMORED_SHA256,
    EXPECTED_WHITE_SHA256,
    compute_file_sha256,
    compute_skin_matrices,
    get_joint_world_positions,
    get_model_asset,
    resolve_glb_path,
)
from openbagus.companion.renderer import CharacterAnimator, GravityPhysics
from openbagus.voice.asr_normalizer import ASRFinancialNormalizer
from openbagus.voice.dance_audio import DanceAudioSynthesizer


EXPECTED_CLIPS = [
    "idle_grounded",
    "thinking_chin",
    "prabowo_okegas",
    "jokowi_joget",
    "wave_hi",
    "angry_firm",
    "sad_slump",
    "happy_cheer",
    "surprised_react",
    "confused_tilt",
    "bow_respect",
    "shy_fidget",
]


class TestBagusmaxV56MotionAndScenarios(unittest.TestCase):
    def test_glb_hashes_preserved(self) -> None:
        _, w_path, _ = resolve_glb_path("white")
        _, a_path, _ = resolve_glb_path("armored")
        self.assertEqual(compute_file_sha256(w_path), EXPECTED_WHITE_SHA256)
        self.assertEqual(compute_file_sha256(a_path), EXPECTED_ARMORED_SHA256)

    def test_all_12_blender_clips_loaded_and_valid(self) -> None:
        lib = AnimationClipLibrary()
        names = lib.list_clips()
        for expected in EXPECTED_CLIPS:
            self.assertIn(expected, names, f"Missing Blender clip: {expected}")
            clip = lib.get_clip(expected)
            self.assertIsNotNone(clip)
            self.assertEqual(clip.rotations.shape[1:], (32, 4))
            # Check all quaternions are unit length
            norms = np.linalg.norm(clip.rotations, axis=-1)
            self.assertTrue(np.allclose(norms, 1.0, atol=1e-3), f"Non-unit quaternion in {expected}")

        # Verify SLERP cross-fade blending produces unit quaternions
        p_a = lib.sample_clip("idle_grounded", 0.5)
        p_b = lib.sample_clip("prabowo_okegas", 1.0)
        blended = blend_poses(p_a, p_b, 0.5)
        self.assertTrue(np.allclose(np.linalg.norm(blended[1], axis=-1), 1.0, atol=1e-3))

    def test_finger_articulation_non_identity(self) -> None:
        lib = AnimationClipLibrary()
        for clip_name in ("thinking_chin", "prabowo_okegas", "jokowi_joget", "angry_firm"):
            clip = lib.get_clip(clip_name)
            jidx = {nm: i for i, nm in enumerate(clip.joints)}
            finger_motion = max(
                float(np.max(np.abs(1.0 - np.abs(clip.rotations[:, jidx[f], 0]))))
                for f in ("Index_R", "Middle_R", "Ring_R", "Thumb_R", "Index_L", "Middle_L")
            )
            self.assertGreater(finger_motion, 0.02, f"Expected real finger articulation in {clip_name}")

        # Direct procedural finger params also move finger joints
        mats_rest = compute_skin_matrices("white", {})
        mats_fist = compute_skin_matrices("white", {"r_finger_curl": 1.1, "r_thumb_curl": 0.7})
        asset = get_model_asset("white")
        idx_r = asset.joint_index_by_name["Index_R"]
        self.assertTrue(np.allclose(mats_rest[idx_r], np.eye(4, dtype=np.float32), atol=1e-6))
        self.assertFalse(np.allclose(mats_fist[idx_r], np.eye(4, dtype=np.float32), atol=1e-3))

    def test_zero_floating_zero_balloon_and_grounded_feet(self) -> None:
        anim = CharacterAnimator()
        lib = AnimationClipLibrary()
        asset = get_model_asset("white")
        l_idx = asset.joint_index_by_name["Foot_L"]
        r_idx = asset.joint_index_by_name["Foot_R"]
        sole_l = np.array([0.171, 0.003, 0.05, 1.0], dtype=np.float32)
        sole_r = np.array([-0.171, 0.003, 0.05, 1.0], dtype=np.float32)

        for g in ("none", "thinking_chin", "prabowo_okegas", "jokowi_joget", "angry", "sad"):
            anim.set_gesture(g)
            for step in range(20):
                anim.update(0.1)
                params = anim.get_params()
                self.assertEqual(params["breath_y"], 0.0)
                self.assertEqual(params["breath_scale"], 1.0)
                self.assertEqual(params["bob_y"], 0.0)
                mats = compute_skin_matrices("white", params, clip_pose=params.get("clip_pose"), ground_feet=True)
                # Lowest sole probe point stays firmly on ground plane (~0.003)
                fl_y = float((mats[l_idx] @ sole_l)[1])
                fr_y = float((mats[r_idx] @ sole_r)[1])
                min_y = min(fl_y, fr_y)
                self.assertGreaterEqual(min_y, -0.04)
                self.assertLessEqual(min_y, 0.04)

        # Verify breath_scale param is permanently ignored on Chest joint
        mats_b = compute_skin_matrices("white", {"breath_scale": 1.35})
        chest_idx = asset.joint_index_by_name["Chest"]
        self.assertTrue(np.allclose(mats_b[chest_idx], np.eye(4, dtype=np.float32), atol=1e-6))

        # Verify Newtonian GravityPhysics drops back to ground without floating
        grav = GravityPhysics(g=9.81)
        grav.apply_impulse(2.5)
        max_h = 0.0
        for _ in range(120):
            h = grav.step(0.016)
            max_h = max(max_h, h)
        self.assertGreater(max_h, 0.25)
        self.assertEqual(grav.y, 0.0)

    def test_mouse_limb_and_leg_ik_with_gravity_release(self) -> None:
        ik = InteractiveLimbController()
        # Verify hand dragging rotates UpperArm_R & Forearm_R
        ik.start_drag("Hand_R", 100.0, 200.0)
        ik._states["Hand_R"].target_pos = np.array([-0.75, 1.35, 0.25], dtype=np.float32)
        ov_hand = ik.get_ik_overrides()
        self.assertIn("UpperArm_R", ov_hand)
        self.assertIn("Forearm_R", ov_hand)
        self.assertFalse(np.allclose(ov_hand["UpperArm_R"], np.eye(3, dtype=np.float32), atol=1e-2))

        # Verify foot dragging lifts Foot_L while keeping Foot_R grounded
        ik.release_drag()
        ik.start_drag("Foot_L", 240.0, 480.0)
        ik._states["Foot_L"].target_pos = np.array([0.20, 0.34, 0.16], dtype=np.float32)
        ov_foot = ik.get_ik_overrides()
        self.assertIn("Thigh_L", ov_foot)
        self.assertIn("Shin_L", ov_foot)
        mats = compute_skin_matrices("white", {}, ik_overrides=ov_foot, ground_feet=True)
        jpos = get_joint_world_positions("white", mats)
        self.assertGreater(jpos["Foot_L"][1], jpos["Foot_R"][1] + 0.08)

        # Release lifted foot -> gravity drops it cleanly back down to floor
        ik.release_drag()
        for _ in range(45):
            ik.step(0.02)
        self.assertFalse(ik.has_active_overrides())

        # Direct 2-bone IK solver never returns NaNs
        R_u, R_l = solve_two_bone_ik(
            REST_POS["Thigh_L"], REST_POS["Shin_L"], REST_POS["Foot_L"],
            np.array([0.20, 0.32, 0.18], dtype=np.float32),
            np.array([0.0, 0.0, 1.0], dtype=np.float32),
            floor_y=0.08,
        )
        self.assertTrue(np.all(np.isfinite(R_u)))
        self.assertTrue(np.all(np.isfinite(R_l)))

    def test_dance_audio_ram_only_and_barge_in_abort(self) -> None:
        sounds_dir = Path("runtime/appdata/sounds")
        before = set(sounds_dir.glob("*")) if sounds_dir.exists() else set()
        for track in ("prabowo_okegas", "jokowi_joget"):
            wave = DanceAudioSynthesizer.synthesize_track(track, duration_s=4.0, include_vocals=False)
            self.assertEqual(wave.dtype, np.float32)
            self.assertGreater(len(wave), 22050 * 3)
            self.assertTrue(np.all(np.isfinite(wave)))
            self.assertGreater(float(np.sqrt(np.mean(wave ** 2))), 0.05)
        after = set(sounds_dir.glob("*")) if sounds_dir.exists() else set()
        self.assertEqual(before, after)

        # Immediate abort on stop_event
        pm = MagicMock()
        pm.new_turn.return_value = 7
        pm.current_generation_id = 7
        stop_ev = threading.Event()
        stop_ev.set()
        DanceAudioSynthesizer.play_dance_audio("prabowo_okegas", pm, stop_event=stop_ev, duration_s=4.0)
        pm.enqueue.assert_not_called()

    def test_emotion_engine_has_1500_plus_scenarios_and_natural_control(self) -> None:
        eng = ConversationalEmotionEngine.get_instance()
        self.assertGreaterEqual(len(eng.scenarios), 1500)
        unique_ids = {s.scenario_id for s in eng.scenarios}
        self.assertGreaterEqual(len(unique_ids), 1500)

        # Direct dances (including colloquial/ASR variants)
        m1 = eng.analyze_utterance("tolong goyang pak prabowo oke gas oke gas")
        self.assertTrue(m1.is_direct_action)
        self.assertEqual(m1.gesture, "prabowo_okegas")
        self.assertEqual(m1.dance_audio, "prabowo_okegas")

        m2 = eng.analyze_utterance("joget okeboss oke gastorang")
        self.assertTrue(m2.is_direct_action)
        self.assertEqual(m2.gesture, "prabowo_okegas")

        m3 = eng.analyze_utterance("sekarang goyang yang idup jokow juga dong")
        self.assertTrue(m3.is_direct_action)
        self.assertEqual(m3.gesture, "jokowi_joget")
        self.assertEqual(m3.dance_audio, "jokowi_joget")

        # Conversational mirroring WITHOUT hijacking real topic!
        m4 = eng.analyze_utterance("pas kamu bahas saham BBCA ini aku jadi marah dan kesel banget!")
        self.assertFalse(m4.is_direct_action)
        self.assertEqual(m4.emotion, "ANGRY")
        self.assertEqual(m4.domain, "saham_pasar")
        self.assertTrue(bool(m4.llm_mood_instruction))

        m5 = eng.analyze_utterance("hari ini kerjaan bikin aku sedih dan kecewa banget")
        self.assertFalse(m5.is_direct_action)
        self.assertEqual(m5.emotion, "SAD")
        self.assertEqual(m5.domain, "kerja_kantor")

        # ASR normalizer cleanup for colloquial variants
        norm = ASRFinancialNormalizer.normalize("gentur joget okeboss prabowo subiant idup jokow").normalized_text.lower()
        self.assertIn("gestur", norm)
        self.assertIn("oke bos", norm)
        self.assertIn("jokowi", norm)


if __name__ == "__main__":
    unittest.main()
