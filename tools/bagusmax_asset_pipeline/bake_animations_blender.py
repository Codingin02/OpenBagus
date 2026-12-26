"""Blender 5.3.1 headless skeletal animation authoring & baking pipeline for Bagusmax V5.6.

Authors 12 smooth Bezier-interpolated 32-joint skeletal animation clips on
``assets/bagusmax/source/bagusmax_white_anatomy_v4_1.blend`` WITHOUT altering
the source ``.blend`` or SHA-256-locked runtime ``.glb`` files.

Exports:
  - ``assets/bagusmax/source/bagusmax_animations_v5_6.blend`` (Blender workfile with all Actions)
  - ``assets/bagusmax/animations/*.json`` (compact 30 FPS glTF Y-up local-quaternion clips)

Usage:
  "D:\\Program Files\\Blender Foundation\\Blender 5.3\\blender.exe" --background ^
      assets\\bagusmax\\source\\bagusmax_white_anatomy_v4_1.blend ^
      --python tools\\bagusmax_asset_pipeline\\bake_animations_blender.py
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

import bpy
from mathutils import Euler, Matrix, Quaternion, Vector

# Basis change: Blender Z-up (X left, -Y forward, Z up) -> glTF Y-up (X left, Y up, Z forward)
C_B2G = Matrix((
    (1.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 1.0, 0.0),
    (0.0, -1.0, 0.0, 0.0),
    (0.0, 0.0, 0.0, 1.0),
))
C_G2B = C_B2G.transposed()

FPS = 30

# Canonical 32-joint order matching bagusmax_white_anatomy_v4_1.glb & bagusmax_armored_v1_1.glb
CANONICAL_JOINTS = [
    "Root", "Hips", "Spine", "Chest", "Neck", "Head",
    "Shoulder_L", "ShoulderVolume_L", "UpperArm_L", "ElbowVolume_L", "Forearm_L", "Hand_L",
    "Index_L", "Middle_L", "Ring_L", "Thumb_L",
    "Shoulder_R", "ShoulderVolume_R", "UpperArm_R", "ElbowVolume_R", "Forearm_R", "Hand_R",
    "Index_R", "Middle_R", "Ring_R", "Thumb_R",
    "Thigh_L", "Shin_L", "Foot_L",
    "Thigh_R", "Shin_R", "Foot_R",
]


def _euler_gltf_to_mat3(rx: float, ry: float, rz: float) -> Matrix:
    """YXZ rotation matrix in glTF Y-up coordinates (matches model_loader._euler_rotation_matrix)."""
    return (
        Matrix.Rotation(ry, 3, "Y")
        @ Matrix.Rotation(rx, 3, "X")
        @ Matrix.Rotation(rz, 3, "Z")
    )


def _quat_from_mat3_wxyz(m: Matrix) -> list[float]:
    q = m.to_quaternion().normalized()
    return [round(float(q.w), 6), round(float(q.x), 6), round(float(q.y), 6), round(float(q.z), 6)]


def _set_all_fcurves_bezier_auto(action: bpy.types.Action) -> None:
    """Apply smooth BEZIER AUTO_CLAMPED interpolation across Blender 4.x and 5.x Action APIs."""
    fcurves: list[Any] = []
    if hasattr(action, "fcurves") and action.fcurves is not None:
        try:
            fcurves.extend(list(action.fcurves))
        except Exception:
            pass
    if not fcurves and hasattr(action, "layers"):
        for layer in action.layers:
            for strip in getattr(layer, "strips", []):
                for cbag in getattr(strip, "channelbags", []):
                    fcurves.extend(list(getattr(cbag, "fcurves", [])))
    for fc in fcurves:
        for kp in fc.keyframe_points:
            kp.interpolation = "BEZIER"
            kp.handle_left_type = "AUTO_CLAMPED"
            kp.handle_right_type = "AUTO_CLAMPED"
        try:
            fc.update()
        except Exception:
            pass


def _reset_pose(arm_obj: bpy.types.Object) -> None:
    for pb in arm_obj.pose.bones:
        pb.rotation_mode = "QUATERNION"
        pb.location = (0.0, 0.0, 0.0)
        pb.rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
        pb.scale = (1.0, 1.0, 1.0)


def _expand_semantic_pose(raw: dict[str, Any]) -> tuple[dict[str, tuple[float, float, float]], dict[str, tuple[float, float, float]]]:
    """Expand friendly glTF-space pose dictionary into per-bone (rx, ry, rz) & Hips delta."""
    rot: dict[str, tuple[float, float, float]] = {}
    trans: dict[str, tuple[float, float, float]] = {}

    def _add(bone: str, rx: float = 0.0, ry: float = 0.0, rz: float = 0.0) -> None:
        prx, pry, prz = rot.get(bone, (0.0, 0.0, 0.0))
        rot[bone] = (prx + rx, pry + ry, prz + rz)

    hx = float(raw.get("hip_x", 0.0))
    hy = float(raw.get("hip_y", 0.0))
    hz = float(raw.get("hip_z", 0.0))
    if abs(hx) > 1e-6 or abs(hy) > 1e-6 or abs(hz) > 1e-6:
        trans["Hips"] = (hx, hy, hz)

    h_roll = float(raw.get("hip_roll", 0.0))
    h_yaw = float(raw.get("hip_yaw", 0.0))
    h_pitch = float(raw.get("hip_pitch", 0.0))
    if any(abs(v) > 1e-6 for v in (h_roll, h_yaw, h_pitch)):
        _add("Hips", h_pitch, h_yaw, h_roll)

    # Split torso bends cleanly between Spine (45%) & Chest (55%)
    tlx = float(raw.get("torso_lean_x", 0.0))
    tlz = float(raw.get("torso_lean_z", 0.0))
    tty = float(raw.get("torso_twist_y", 0.0))
    if any(abs(v) > 1e-6 for v in (tlx, tlz, tty)):
        _add("Spine", tlx * 0.45, tty * 0.45, tlz * 0.45)
        _add("Chest", tlx * 0.55, tty * 0.55, tlz * 0.55)

    # Neck (35%) & Head (65%)
    hn = float(raw.get("head_nod", 0.0))
    ht = float(raw.get("head_turn", 0.0))
    hl = float(raw.get("head_tilt", 0.0))
    if any(abs(v) > 1e-6 for v in (hn, ht, hl)):
        _add("Neck", hn * 0.35, ht * 0.35, hl * 0.35)
        _add("Head", hn * 0.65, ht * 0.65, hl * 0.65)

    # Arms distributed across Shoulder (22%) + Volume (35%) + UpperArm (78%)
    for side, sgn in (("l", 1.0), ("r", -1.0)):
        suf = side.upper()
        sh = float(raw.get(f"{side}_sh", 0.0))
        ap = float(raw.get(f"{side}_ap", 0.0))
        ay = float(raw.get(f"{side}_ay", 0.0))
        ar = float(raw.get(f"{side}_ar", 0.0))
        if any(abs(v) > 1e-6 for v in (sh, ap, ay, ar)):
            _add(f"Shoulder_{suf}", ap * 0.22, ay * 0.22, sgn * sh + ar * 0.22)
            _add(f"ShoulderVolume_{suf}", ap * 0.35, ay * 0.35, ar * 0.35)
            _add(f"UpperArm_{suf}", ap * 0.78, ay * 0.78, ar * 0.78)

        fp = float(raw.get(f"{side}_fp", 0.0))
        fy = float(raw.get(f"{side}_fy", 0.0))
        fr = float(raw.get(f"{side}_fr", 0.0))
        if any(abs(v) > 1e-6 for v in (fp, fy, fr)):
            _add(f"ElbowVolume_{suf}", fp * 0.45, fy * 0.45, fr * 0.45)
            _add(f"Forearm_{suf}", fp, fy, fr)

        hp = float(raw.get(f"{side}_hp", 0.0))
        hyw = float(raw.get(f"{side}_hy", 0.0))
        hr = float(raw.get(f"{side}_hr", 0.0))
        if any(abs(v) > 1e-6 for v in (hp, hyw, hr)):
            _add(f"Hand_{suf}", hp, hyw, hr)

        # Fingers: positive curl bends fingers inward toward palm
        # Left hand fingers curl around -Z, Right hand fingers curl around +Z
        curl = float(raw.get(f"{side}_curl", 0.14))
        spread = float(raw.get(f"{side}_spread", 0.0))
        idx_curl = float(raw.get(f"{side}_idx_curl", curl))
        mid_curl = float(raw.get(f"{side}_mid_curl", curl))
        rng_curl = float(raw.get(f"{side}_rng_curl", curl))
        thm_curl = float(raw.get(f"{side}_thm_curl", curl * 0.8))

        curl_sgn = -1.0 if side == "l" else 1.0
        _add(f"Index_{suf}", rx=spread * 0.90, rz=curl_sgn * idx_curl)
        _add(f"Middle_{suf}", rx=0.0, rz=curl_sgn * mid_curl)
        _add(f"Ring_{suf}", rx=-spread * 0.90, rz=curl_sgn * rng_curl)
        _add(f"Thumb_{suf}", rx=spread * 0.85 + thm_curl * 0.40, rz=curl_sgn * thm_curl * 0.65)

    # Legs & ankles
    for side in ("l", "r"):
        suf = side.upper()
        tp = float(raw.get(f"{side}_thigh_p", 0.0))
        tr = float(raw.get(f"{side}_thigh_r", 0.0))
        ty = float(raw.get(f"{side}_thigh_y", 0.0))
        sp = float(raw.get(f"{side}_shin_p", 0.0))
        f_p = float(raw.get(f"{side}_foot_p", 0.0))
        f_r = float(raw.get(f"{side}_foot_r", 0.0))
        if any(abs(v) > 1e-6 for v in (tp, tr, ty)):
            _add(f"Thigh_{suf}", tp, ty, tr)
        if abs(sp) > 1e-6:
            _add(f"Shin_{suf}", sp, 0.0, 0.0)
        if any(abs(v) > 1e-6 for v in (f_p, f_r)):
            _add(f"Foot_{suf}", f_p, 0.0, f_r)

    return rot, trans


def _apply_semantic_pose_to_blender(arm_obj: bpy.types.Object, raw_pose: dict[str, Any]) -> None:
    """Apply glTF Y-up semantic pose directly onto Blender pose bones via armature-space FK."""
    rot_map, trans_map = _expand_semantic_pose(raw_pose)
    _reset_pose(arm_obj)
    pb_map = {pb.name: pb for pb in arm_obj.pose.bones}

    # Build topological order (parent before child)
    skin_g: dict[str, Matrix] = {}

    def _compute_skin_g(bname: str) -> Matrix:
        if bname in skin_g:
            return skin_g[bname]
        pb = pb_map.get(bname)
        if pb is None:
            return Matrix.Identity(4)
        p_mat = _compute_skin_g(pb.parent.name) if pb.parent is not None else Matrix.Identity(4)

        rest_b = pb.bone.matrix_local.to_translation()
        rest_g = (C_B2G @ rest_b)

        rx, ry, rz = rot_map.get(bname, (0.0, 0.0, 0.0))
        tx, ty, tz = trans_map.get(bname, (0.0, 0.0, 0.0))
        R3 = _euler_gltf_to_mat3(rx, ry, rz)
        R4 = R3.to_4x4()
        local_delta = (
            Matrix.Translation(rest_g + Vector((tx, ty, tz)))
            @ R4
            @ Matrix.Translation(-rest_g)
        )
        m = p_mat @ local_delta
        skin_g[bname] = m
        return m

    for bname in CANONICAL_JOINTS:
        _compute_skin_g(bname)

    # Set Blender pose bones top-down so parent matrices are already updated
    for bname in CANONICAL_JOINTS:
        pb = pb_map.get(bname)
        if pb is None:
            continue
        S_b = C_G2B @ skin_g[bname] @ C_B2G
        target_arm_mat = S_b @ pb.bone.matrix_local
        pb.matrix = target_arm_mat
        bpy.context.view_layer.update()


def _keyframe_all_bones(arm_obj: bpy.types.Object, frame: int) -> None:
    for bname in CANONICAL_JOINTS:
        pb = arm_obj.pose.bones.get(bname)
        if pb is None:
            continue
        pb.keyframe_insert(data_path="rotation_quaternion", frame=frame)
        if bname == "Hips":
            pb.keyframe_insert(data_path="location", frame=frame)


def _sample_action_to_clip(
    arm_obj: bpy.types.Object,
    clip_name: str,
    total_frames: int,
    loop: bool,
    bpm: int | None = None,
) -> dict[str, Any]:
    """Evaluate Blender Action at every frame and convert to compact glTF Y-up JSON clip."""
    pb_map = {pb.name: pb for pb in arm_obj.pose.bones}
    hips_rest_g = C_B2G @ pb_map["Hips"].bone.matrix_local.to_translation()
    frames_data: list[dict[str, Any]] = []

    for f in range(total_frames):
        bpy.context.scene.frame_set(f)
        bpy.context.view_layer.update()

        world_rot: dict[str, Matrix] = {}
        hips_delta = [0.0, 0.0, 0.0]

        for bname in CANONICAL_JOINTS:
            pb = pb_map.get(bname)
            if pb is None:
                world_rot[bname] = Matrix.Identity(3)
                continue
            S_b = pb.matrix @ pb.bone.matrix_local.inverted()
            S_g = C_B2G @ S_b @ C_G2B
            world_rot[bname] = S_g.to_3x3()
            if bname == "Hips":
                cur_hips = S_g @ hips_rest_g
                d = cur_hips - hips_rest_g
                hips_delta = [round(float(d.x), 6), round(float(d.y), 6), round(float(d.z), 6)]

        rotations: list[list[float]] = []
        for bname in CANONICAL_JOINTS:
            pb = pb_map.get(bname)
            if pb is not None and pb.parent is not None and pb.parent.name in world_rot:
                R_local = world_rot[pb.parent.name].transposed() @ world_rot[bname]
            else:
                R_local = world_rot[bname]
            rotations.append(_quat_from_mat3_wxyz(R_local))

        frames_data.append({
            "hips_delta": hips_delta,
            "rotations": rotations,
        })

    duration = round(float(total_frames - 1) / float(FPS), 4) if total_frames > 1 else 0.0
    out: dict[str, Any] = {
        "name": clip_name,
        "fps": FPS,
        "loop": bool(loop),
        "duration": duration,
        "joints": list(CANONICAL_JOINTS),
        "frames": frames_data,
    }
    if bpm is not None:
        out["bpm"] = bpm
    return out


# ---------------------------------------------------------------------------
# Clip Keyframe Definitions (12 Blender-authored smooth Bezier animations)
# ---------------------------------------------------------------------------

def _build_clips() -> list[tuple[str, bool, int | None, list[tuple[float, dict[str, Any]]]]]:
    """Return list of (name, loop, bpm, [(time_sec, semantic_pose), ...])."""

    # 1. IDLE_GROUNDED — zero floating, zero ballooning, subtle natural posture & soft curled fingers
    idle_grounded = (
        "idle_grounded", True, None, [
            (0.0, {"hip_x": 0.000, "hip_roll": 0.00, "head_tilt": 0.015, "head_nod": 0.01,
                   "l_ar": 0.04, "r_ar": -0.04, "l_fp": -0.10, "r_fp": -0.10, "l_curl": 0.18, "r_curl": 0.18}),
            (1.2, {"hip_x": 0.014, "hip_roll": -0.018, "torso_lean_z": 0.022, "head_tilt": -0.025, "head_turn": 0.04,
                   "l_ar": 0.055, "r_ar": -0.035, "l_fp": -0.12, "r_fp": -0.08, "l_curl": 0.22, "r_curl": 0.16,
                   "l_thigh_p": -0.03, "l_shin_p": 0.05, "l_foot_p": -0.02}),
            (2.4, {"hip_x": -0.012, "hip_roll": 0.016, "torso_lean_z": -0.020, "head_tilt": 0.025, "head_turn": -0.04,
                   "l_ar": 0.035, "r_ar": -0.055, "l_fp": -0.08, "r_fp": -0.12, "l_curl": 0.16, "r_curl": 0.22,
                   "r_thigh_p": -0.03, "r_shin_p": 0.05, "r_foot_p": -0.02}),
            (4.0, {"hip_x": 0.000, "hip_roll": 0.00, "head_tilt": 0.015, "head_nod": 0.01,
                   "l_ar": 0.04, "r_ar": -0.04, "l_fp": -0.10, "r_fp": -0.10, "l_curl": 0.18, "r_curl": 0.18}),
        ]
    )

    # 2. THINKING_CHIN — realistic human pose: right hand & index tucked right under/beside chin
    thinking_chin = (
        "thinking_chin", True, None, [
            (0.0, {"torso_lean_x": 0.04, "torso_twist_y": 0.04, "head_tilt": 0.08, "head_nod": 0.12, "head_turn": -0.05,
                   "r_sh": 0.04, "r_ap": -0.96, "r_ar": 0.16, "r_ay": 0.18, "r_fp": -1.32, "r_fr": 0.62, "r_hp": 0.10,
                   "r_idx_curl": 0.05, "r_mid_curl": 0.82, "r_rng_curl": 0.88, "r_thm_curl": 0.18, "r_spread": 0.05,
                   "l_ap": -0.14, "l_ar": 0.14, "l_fp": -0.45, "l_curl": 0.28,
                   "hip_x": -0.012}),
            (1.1, {"torso_lean_x": 0.05, "torso_twist_y": 0.06, "head_tilt": 0.11, "head_nod": 0.08, "head_turn": 0.04,
                   "r_sh": 0.05, "r_ap": -0.99, "r_ar": 0.18, "r_ay": 0.20, "r_fp": -1.35, "r_fr": 0.65, "r_hp": 0.06,
                   "r_idx_curl": 0.22, "r_mid_curl": 0.85, "r_rng_curl": 0.90, "r_thm_curl": 0.24, "r_spread": 0.04,
                   "l_ap": -0.16, "l_ar": 0.15, "l_fp": -0.48, "l_curl": 0.32,
                   "hip_x": -0.015}),
            (2.2, {"torso_lean_x": 0.03, "torso_twist_y": 0.02, "head_tilt": 0.05, "head_nod": 0.14, "head_turn": -0.06,
                   "r_sh": 0.04, "r_ap": -0.94, "r_ar": 0.14, "r_ay": 0.16, "r_fp": -1.30, "r_fr": 0.58, "r_hp": 0.12,
                   "r_idx_curl": 0.04, "r_mid_curl": 0.80, "r_rng_curl": 0.86, "r_thm_curl": 0.16, "r_spread": 0.05,
                   "l_ap": -0.12, "l_ar": 0.13, "l_fp": -0.42, "l_curl": 0.24,
                   "hip_x": -0.010}),
            (3.6, {"torso_lean_x": 0.04, "torso_twist_y": 0.04, "head_tilt": 0.08, "head_nod": 0.12, "head_turn": -0.05,
                   "r_sh": 0.04, "r_ap": -0.96, "r_ar": 0.16, "r_ay": 0.18, "r_fp": -1.32, "r_fr": 0.62, "r_hp": 0.10,
                   "r_idx_curl": 0.05, "r_mid_curl": 0.82, "r_rng_curl": 0.88, "r_thm_curl": 0.18, "r_spread": 0.05,
                   "l_ap": -0.14, "l_ar": 0.14, "l_fp": -0.45, "l_curl": 0.28,
                   "hip_x": -0.012}),
        ]
    )

    # 3. PRABOWO_OKEGAS — 126 BPM seamless 8-beat loop (3.8095s)
    # Matching user's reference (01:34):
    #   Beats 0-3: BOTH bent-elbow hands angled diagonally FORWARD-LEFT (+X, +Z),
    #              stepping/hopping diagonally forward-left with bouncy "geper" knee spring!
    #   Beats 4-7: Exact mirror — BOTH bent-elbow hands angled diagonally FORWARD-RIGHT (-X, +Z),
    #              stepping/hopping diagonally forward-right with bouncy "geper" knee spring!
    b = 60.0 / 126.0  # 0.4762s per beat
    prabowo_okegas = (
        "prabowo_okegas", True, 126, [
            # Beat 0: Dip ready diagonally forward-left, both hands angled forward-left
            (0.0 * b, {
                "hip_x": 0.055, "hip_z": 0.055, "hip_y": -0.024, "hip_roll": -0.035, "hip_yaw": 0.30,
                "torso_lean_z": 0.04, "torso_twist_y": 0.16, "torso_lean_x": 0.08,
                "head_tilt": -0.08, "head_nod": 0.05, "head_turn": 0.10,
                "l_sh": 0.05, "l_ap": -0.82, "l_ar": 0.14, "l_ay": 0.28, "l_fp": -1.16, "l_fr": -0.14,
                "l_curl": 0.88, "l_thm_curl": 0.55,
                "r_sh": 0.06, "r_ap": -0.92, "r_ar": 0.22, "r_ay": 0.34, "r_fp": -1.04, "r_fr": 0.20,
                "r_curl": 0.82, "r_thm_curl": 0.50,
                "l_thigh_p": -0.24, "l_thigh_r": 0.035, "l_shin_p": 0.42, "l_foot_p": -0.18,
                "r_thigh_p": -0.16, "r_thigh_r": 0.035, "r_shin_p": 0.30, "r_foot_p": -0.14,
            }),
            # Beat 0.5: Springy "geper" bounce up forward-left
            (0.5 * b, {
                "hip_x": 0.060, "hip_z": 0.065, "hip_y": 0.008, "hip_roll": -0.025, "hip_yaw": 0.31,
                "torso_lean_z": 0.03, "torso_twist_y": 0.17, "torso_lean_x": 0.04,
                "head_tilt": -0.05, "head_nod": -0.04, "head_turn": 0.10,
                "l_sh": 0.06, "l_ap": -0.80, "l_ar": 0.15, "l_ay": 0.28, "l_fp": -1.16, "l_fr": -0.16,
                "l_curl": 0.65, "l_thm_curl": 0.40,
                "r_sh": 0.07, "r_ap": -0.88, "r_ar": 0.22, "r_ay": 0.34, "r_fp": -1.04, "r_fr": 0.20,
                "r_curl": 0.62, "r_thm_curl": 0.38,
                "l_thigh_p": -0.08, "l_thigh_r": 0.025, "l_shin_p": 0.14, "l_foot_p": -0.06,
                "r_thigh_p": -0.05, "r_thigh_r": 0.025, "r_shin_p": 0.10, "r_foot_p": -0.05,
            }),
            # Beat 1: Second geper dip further forward-left (hands pump slightly down-up)
            (1.0 * b, {
                "hip_x": 0.072, "hip_z": 0.080, "hip_y": -0.026, "hip_roll": -0.040, "hip_yaw": 0.33,
                "torso_lean_z": 0.04, "torso_twist_y": 0.18, "torso_lean_x": 0.08,
                "head_tilt": -0.09, "head_nod": 0.07, "head_turn": 0.12,
                "l_sh": 0.05, "l_ap": -0.74, "l_ar": 0.12, "l_ay": 0.25, "l_fp": -1.24, "l_fr": -0.16,
                "l_curl": 0.92, "l_thm_curl": 0.58,
                "r_sh": 0.06, "r_ap": -0.84, "r_ar": 0.22, "r_ay": 0.32, "r_fp": -1.14, "r_fr": 0.22,
                "r_curl": 0.88, "r_thm_curl": 0.55,
                "l_thigh_p": -0.26, "l_thigh_r": 0.040, "l_shin_p": 0.44, "l_foot_p": -0.18,
                "r_thigh_p": -0.17, "r_thigh_r": 0.040, "r_shin_p": 0.32, "r_foot_p": -0.15,
            }),
            # Beat 1.5: Springy bounce up again
            (1.5 * b, {
                "hip_x": 0.078, "hip_z": 0.088, "hip_y": 0.008, "hip_roll": -0.020, "hip_yaw": 0.32,
                "torso_lean_z": 0.03, "torso_twist_y": 0.16, "torso_lean_x": 0.04,
                "head_tilt": -0.06, "head_nod": -0.04, "head_turn": 0.10,
                "l_sh": 0.07, "l_ap": -0.82, "l_ar": 0.16, "l_ay": 0.28, "l_fp": -1.16, "l_fr": -0.18,
                "l_curl": 0.55, "l_thm_curl": 0.35, "l_spread": 0.08,
                "r_sh": 0.07, "r_ap": -0.90, "r_ar": 0.22, "r_ay": 0.34, "r_fp": -1.04, "r_fr": 0.22,
                "r_curl": 0.55, "r_thm_curl": 0.35, "r_spread": 0.08,
                "l_thigh_p": -0.10, "l_thigh_r": 0.02, "l_shin_p": 0.18, "l_foot_p": -0.08,
                "r_thigh_p": -0.06, "r_thigh_r": 0.02, "r_shin_p": 0.12, "r_foot_p": -0.06,
            }),
            # Beat 2: Deep groove forward-left dip
            (2.0 * b, {
                "hip_x": 0.085, "hip_z": 0.085, "hip_y": -0.026, "hip_roll": -0.04, "hip_yaw": 0.30,
                "torso_lean_z": 0.04, "torso_twist_y": 0.15, "torso_lean_x": 0.08,
                "head_tilt": -0.09, "head_nod": 0.06, "head_turn": 0.10,
                "l_sh": 0.06, "l_ap": -0.78, "l_ar": 0.14, "l_ay": 0.26, "l_fp": -1.18, "l_fr": -0.16,
                "l_curl": 0.90, "l_thm_curl": 0.55,
                "r_sh": 0.07, "r_ap": -0.88, "r_ar": 0.22, "r_ay": 0.32, "r_fp": -1.08, "r_fr": 0.22,
                "r_curl": 0.86, "r_thm_curl": 0.52,
                "l_thigh_p": -0.24, "l_thigh_r": 0.04, "l_shin_p": 0.42, "l_foot_p": -0.18,
                "r_thigh_p": -0.16, "r_thigh_r": 0.04, "r_shin_p": 0.30, "r_foot_p": -0.14,
            }),
            # Beat 3: Smooth center hop-pivot to switch side!
            (3.0 * b, {
                "hip_x": 0.000, "hip_z": 0.000, "hip_y": 0.000, "hip_roll": 0.00, "hip_yaw": 0.00,
                "torso_lean_z": 0.00, "torso_twist_y": 0.00, "torso_lean_x": 0.03,
                "head_tilt": 0.00, "head_nod": -0.03, "head_turn": 0.00,
                "l_sh": 0.05, "l_ap": -0.68, "l_ar": 0.18, "l_ay": 0.0, "l_fp": -1.08, "l_fr": 0.0,
                "l_curl": 0.50, "l_spread": 0.06,
                "r_sh": 0.05, "r_ap": -0.68, "r_ar": -0.18, "r_ay": 0.0, "r_fp": -1.08, "r_fr": 0.0,
                "r_curl": 0.50, "r_spread": 0.06,
                "l_thigh_p": -0.08, "l_shin_p": 0.14, "l_foot_p": -0.06,
                "r_thigh_p": -0.08, "r_shin_p": 0.14, "r_foot_p": -0.06,
            }),
            # Beat 4: Mirror — Dip ready diagonally forward-right, both hands angled forward-right
            (4.0 * b, {
                "hip_x": -0.055, "hip_z": 0.055, "hip_y": -0.024, "hip_roll": 0.035, "hip_yaw": -0.30,
                "torso_lean_z": -0.04, "torso_twist_y": -0.16, "torso_lean_x": 0.08,
                "head_tilt": 0.08, "head_nod": 0.05, "head_turn": -0.10,
                "r_sh": 0.05, "r_ap": -0.82, "r_ar": -0.14, "r_ay": -0.28, "r_fp": -1.16, "r_fr": 0.14,
                "r_curl": 0.88, "r_thm_curl": 0.55,
                "l_sh": 0.06, "l_ap": -0.92, "l_ar": -0.22, "l_ay": -0.34, "l_fp": -1.04, "l_fr": -0.20,
                "l_curl": 0.82, "l_thm_curl": 0.50,
                "r_thigh_p": -0.24, "r_thigh_r": -0.035, "r_shin_p": 0.42, "r_foot_p": -0.18,
                "l_thigh_p": -0.16, "l_thigh_r": -0.035, "l_shin_p": 0.30, "l_foot_p": -0.14,
            }),
            # Beat 4.5: Springy "geper" bounce up forward-right
            (4.5 * b, {
                "hip_x": -0.060, "hip_z": 0.065, "hip_y": 0.008, "hip_roll": 0.025, "hip_yaw": -0.31,
                "torso_lean_z": -0.03, "torso_twist_y": -0.17, "torso_lean_x": 0.04,
                "head_tilt": 0.05, "head_nod": -0.04, "head_turn": -0.10,
                "r_sh": 0.06, "r_ap": -0.80, "r_ar": -0.15, "r_ay": -0.28, "r_fp": -1.16, "r_fr": 0.16,
                "r_curl": 0.65, "r_thm_curl": 0.40,
                "l_sh": 0.07, "l_ap": -0.88, "l_ar": -0.22, "l_ay": -0.34, "l_fp": -1.04, "l_fr": -0.20,
                "l_curl": 0.62, "l_thm_curl": 0.38,
                "r_thigh_p": -0.08, "r_thigh_r": -0.025, "r_shin_p": 0.14, "r_foot_p": -0.06,
                "l_thigh_p": -0.05, "l_thigh_r": -0.025, "l_shin_p": 0.10, "l_foot_p": -0.05,
            }),
            # Beat 5: Second geper dip further forward-right
            (5.0 * b, {
                "hip_x": -0.072, "hip_z": 0.080, "hip_y": -0.026, "hip_roll": 0.040, "hip_yaw": -0.33,
                "torso_lean_z": -0.04, "torso_twist_y": -0.18, "torso_lean_x": 0.08,
                "head_tilt": 0.09, "head_nod": 0.07, "head_turn": -0.12,
                "r_sh": 0.05, "r_ap": -0.74, "r_ar": -0.12, "r_ay": -0.25, "r_fp": -1.24, "r_fr": 0.16,
                "r_curl": 0.92, "r_thm_curl": 0.58,
                "l_sh": 0.06, "l_ap": -0.84, "l_ar": -0.22, "l_ay": -0.32, "l_fp": -1.14, "l_fr": -0.22,
                "l_curl": 0.88, "l_thm_curl": 0.55,
                "r_thigh_p": -0.26, "r_thigh_r": -0.040, "r_shin_p": 0.44, "r_foot_p": -0.18,
                "l_thigh_p": -0.17, "l_thigh_r": -0.040, "l_shin_p": 0.32, "l_foot_p": -0.15,
            }),
            # Beat 5.5: Springy bounce up again
            (5.5 * b, {
                "hip_x": -0.078, "hip_z": 0.088, "hip_y": 0.008, "hip_roll": 0.020, "hip_yaw": -0.32,
                "torso_lean_z": -0.03, "torso_twist_y": -0.16, "torso_lean_x": 0.04,
                "head_tilt": 0.06, "head_nod": -0.04, "head_turn": -0.10,
                "r_sh": 0.07, "r_ap": -0.82, "r_ar": -0.16, "r_ay": -0.28, "r_fp": -1.16, "r_fr": 0.18,
                "r_curl": 0.55, "r_thm_curl": 0.35, "r_spread": 0.08,
                "l_sh": 0.07, "l_ap": -0.90, "l_ar": -0.22, "l_ay": -0.34, "l_fp": -1.04, "l_fr": -0.22,
                "l_curl": 0.55, "l_thm_curl": 0.35, "l_spread": 0.08,
                "r_thigh_p": -0.10, "r_thigh_r": -0.02, "r_shin_p": 0.18, "r_foot_p": -0.08,
                "l_thigh_p": -0.06, "l_thigh_r": -0.02, "l_shin_p": 0.12, "l_foot_p": -0.06,
            }),
            # Beat 6: Deep groove forward-right dip
            (6.0 * b, {
                "hip_x": -0.085, "hip_z": 0.085, "hip_y": -0.026, "hip_roll": 0.04, "hip_yaw": -0.30,
                "torso_lean_z": -0.04, "torso_twist_y": -0.15, "torso_lean_x": 0.08,
                "head_tilt": 0.09, "head_nod": 0.06, "head_turn": -0.10,
                "r_sh": 0.06, "r_ap": -0.78, "r_ar": -0.14, "r_ay": -0.26, "r_fp": -1.18, "r_fr": 0.16,
                "r_curl": 0.90, "r_thm_curl": 0.55,
                "l_sh": 0.07, "l_ap": -0.88, "l_ar": -0.22, "l_ay": -0.32, "l_fp": -1.08, "l_fr": -0.22,
                "l_curl": 0.86, "l_thm_curl": 0.52,
                "r_thigh_p": -0.24, "r_thigh_r": -0.04, "r_shin_p": 0.42, "r_foot_p": -0.18,
                "l_thigh_p": -0.16, "l_thigh_r": -0.04, "l_shin_p": 0.30, "l_foot_p": -0.14,
            }),
            # Beat 7: Smooth center pivot returning to seam
            (7.0 * b, {
                "hip_x": 0.000, "hip_z": 0.000, "hip_y": 0.000, "hip_roll": 0.00, "hip_yaw": 0.00,
                "torso_lean_z": 0.00, "torso_twist_y": 0.00, "torso_lean_x": 0.03,
                "head_tilt": 0.00, "head_nod": -0.03, "head_turn": 0.00,
                "l_sh": 0.05, "l_ap": -0.68, "l_ar": 0.18, "l_ay": 0.0, "l_fp": -1.08, "l_fr": 0.0,
                "l_curl": 0.50, "l_spread": 0.06,
                "r_sh": 0.05, "r_ap": -0.68, "r_ar": -0.18, "r_ay": 0.0, "r_fp": -1.08, "r_fr": 0.0,
                "r_curl": 0.50, "r_spread": 0.06,
                "l_thigh_p": -0.08, "l_shin_p": 0.14, "l_foot_p": -0.06,
                "r_thigh_p": -0.08, "r_shin_p": 0.14, "r_foot_p": -0.06,
            }),
            # Seam matches beat 0 identically
            (8.0 * b, {
                "hip_x": 0.055, "hip_z": 0.055, "hip_y": -0.024, "hip_roll": -0.035, "hip_yaw": 0.30,
                "torso_lean_z": 0.04, "torso_twist_y": 0.16, "torso_lean_x": 0.08,
                "head_tilt": -0.08, "head_nod": 0.05, "head_turn": 0.10,
                "l_sh": 0.05, "l_ap": -0.82, "l_ar": 0.14, "l_ay": 0.28, "l_fp": -1.16, "l_fr": -0.14,
                "l_curl": 0.88, "l_thm_curl": 0.55,
                "r_sh": 0.06, "r_ap": -0.92, "r_ar": 0.22, "r_ay": 0.34, "r_fp": -1.04, "r_fr": 0.20,
                "r_curl": 0.82, "r_thm_curl": 0.50,
                "l_thigh_p": -0.24, "l_thigh_r": 0.035, "l_shin_p": 0.42, "l_foot_p": -0.18,
                "r_thigh_p": -0.16, "r_thigh_r": 0.035, "r_shin_p": 0.30, "r_foot_p": -0.14,
            }),
        ]
    )

    # 4. JOKOWI_JOGET — 126 BPM energetic compact rally wave & grounded bounce ("Hidup Jokowi!")
    jokowi_joget = (
        "jokowi_joget", True, 126, [
            (0 * b, {
                "hip_x": -0.035, "hip_y": -0.015, "hip_roll": 0.035, "hip_yaw": -0.10,
                "torso_lean_z": -0.05, "torso_twist_y": -0.12, "torso_lean_x": -0.03,
                "head_tilt": 0.07, "head_nod": -0.05, "head_turn": -0.05,
                # Right arm enthusiastic raised wave (compact so hand stays completely inside window!)
                "r_sh": 0.08, "r_ap": -0.82, "r_ar": -0.42, "r_fp": -0.68, "r_fr": -0.22, "r_hr": -0.24,
                "r_curl": 0.04, "r_spread": 0.24,
                # Left arm proud thumbs-up / rhythmic pump
                "l_sh": 0.05, "l_ap": -0.58, "l_ar": 0.24, "l_fp": -1.08,
                "l_idx_curl": 0.92, "l_mid_curl": 0.95, "l_rng_curl": 0.95, "l_thm_curl": 0.0,
                "l_thigh_p": -0.12, "l_thigh_r": -0.035, "l_shin_p": 0.22, "l_foot_p": -0.10,
                "r_thigh_p": -0.08, "r_thigh_r": -0.035, "r_shin_p": 0.16, "r_foot_p": -0.08,
            }),
            (1 * b, {
                "hip_x": 0.000, "hip_y": 0.000, "hip_roll": 0.00, "hip_yaw": 0.02,
                "torso_lean_z": 0.00, "torso_twist_y": 0.02,
                "head_tilt": -0.02, "head_nod": 0.05,
                "r_sh": 0.08, "r_ap": -0.80, "r_ar": -0.38, "r_fp": -0.58, "r_fr": 0.28, "r_hr": 0.20,
                "r_curl": 0.04, "r_spread": 0.22,
                "l_sh": 0.05, "l_ap": -0.45, "l_ar": 0.20, "l_fp": -0.96,
                "l_idx_curl": 0.92, "l_mid_curl": 0.95, "l_rng_curl": 0.95, "l_thm_curl": 0.0,
                "l_thigh_p": -0.04, "l_shin_p": 0.08, "l_foot_p": -0.04,
                "r_thigh_p": -0.04, "r_shin_p": 0.08, "r_foot_p": -0.04,
            }),
            (2 * b, {
                "hip_x": 0.035, "hip_y": -0.015, "hip_roll": -0.035, "hip_yaw": 0.10,
                "torso_lean_z": 0.05, "torso_twist_y": 0.12, "torso_lean_x": -0.02,
                "head_tilt": -0.07, "head_nod": -0.05, "head_turn": 0.05,
                "r_sh": 0.08, "r_ap": -0.84, "r_ar": -0.44, "r_fp": -0.72, "r_fr": -0.24, "r_hr": -0.24,
                "r_curl": 0.04, "r_spread": 0.24,
                "l_sh": 0.06, "l_ap": -0.62, "l_ar": 0.28, "l_fp": -1.12,
                "l_idx_curl": 0.92, "l_mid_curl": 0.95, "l_rng_curl": 0.95, "l_thm_curl": 0.0,
                "r_thigh_p": -0.12, "r_thigh_r": 0.035, "r_shin_p": 0.22, "r_foot_p": -0.10,
                "l_thigh_p": -0.08, "l_thigh_r": 0.035, "l_shin_p": 0.16, "l_foot_p": -0.08,
            }),
            (3 * b, {
                "hip_x": 0.000, "hip_y": 0.000, "hip_roll": 0.00, "hip_yaw": 0.00,
                "head_nod": 0.04,
                "r_sh": 0.06, "r_ap": -0.62, "r_ar": -0.32, "r_fp": -0.80, "r_fr": 0.14,
                "r_curl": 0.16, "r_spread": 0.16,
                "l_sh": 0.06, "l_ap": -0.62, "l_ar": 0.32, "l_fp": -0.76, "l_fr": -0.14,
                "l_curl": 0.12, "l_spread": 0.20,
                "l_thigh_p": -0.04, "l_shin_p": 0.08, "l_foot_p": -0.04,
                "r_thigh_p": -0.04, "r_shin_p": 0.08, "r_foot_p": -0.04,
            }),
            # Beats 4-7: Switch high wave to Left hand, proud upbeat pump with Right hand!
            (4 * b, {
                "hip_x": 0.036, "hip_y": -0.016, "hip_roll": -0.038, "hip_yaw": 0.10,
                "torso_lean_z": 0.05, "torso_twist_y": 0.12, "torso_lean_x": -0.03,
                "head_tilt": -0.07, "head_nod": -0.05, "head_turn": 0.05,
                "l_sh": 0.08, "l_ap": -0.82, "l_ar": 0.42, "l_fp": -0.66, "l_fr": 0.24, "l_hr": 0.24,
                "l_curl": 0.04, "l_spread": 0.24,
                "r_sh": 0.05, "r_ap": -0.58, "r_ar": -0.24, "r_fp": -1.08,
                "r_idx_curl": 0.92, "r_mid_curl": 0.95, "r_rng_curl": 0.95, "r_thm_curl": 0.35,
                "r_thigh_p": -0.13, "r_thigh_r": 0.038, "r_shin_p": 0.24, "r_foot_p": -0.11,
                "l_thigh_p": -0.08, "l_thigh_r": 0.038, "l_shin_p": 0.15, "l_foot_p": -0.07,
            }),
            (5 * b, {
                "hip_x": 0.000, "hip_y": 0.000, "hip_roll": 0.00,
                "head_nod": 0.05,
                "l_sh": 0.08, "l_ap": -0.80, "l_ar": 0.38, "l_fp": -0.56, "l_fr": -0.26, "l_hr": -0.20,
                "l_curl": 0.04, "l_spread": 0.22,
                "r_sh": 0.06, "r_ap": -0.70, "r_ar": -0.26, "r_fp": -1.00,
                "r_idx_curl": 0.92, "r_mid_curl": 0.95, "r_rng_curl": 0.95, "r_thm_curl": 0.35,
                "l_thigh_p": -0.04, "l_shin_p": 0.08, "l_foot_p": -0.04,
                "r_thigh_p": -0.04, "r_shin_p": 0.08, "r_foot_p": -0.04,
            }),
            (6 * b, {
                "hip_x": -0.036, "hip_y": -0.016, "hip_roll": 0.038, "hip_yaw": -0.10,
                "torso_lean_z": -0.05, "torso_twist_y": -0.12, "torso_lean_x": -0.02,
                "head_tilt": 0.07, "head_nod": -0.05, "head_turn": -0.05,
                "l_sh": 0.08, "l_ap": -0.84, "l_ar": 0.44, "l_fp": -0.70, "l_fr": 0.26, "l_hr": 0.24,
                "l_curl": 0.04, "l_spread": 0.24,
                "r_sh": 0.06, "r_ap": -0.56, "r_ar": -0.26, "r_fp": -1.06,
                "r_idx_curl": 0.92, "r_mid_curl": 0.95, "r_rng_curl": 0.95, "r_thm_curl": 0.35,
                "l_thigh_p": -0.13, "l_thigh_r": -0.038, "l_shin_p": 0.24, "l_foot_p": -0.11,
                "r_thigh_p": -0.08, "r_thigh_r": -0.038, "r_shin_p": 0.15, "r_foot_p": -0.07,
            }),
            (7 * b, {
                "hip_x": -0.016, "hip_y": -0.008, "hip_roll": 0.018, "hip_yaw": -0.04,
                "torso_lean_z": -0.02, "torso_twist_y": -0.04,
                "head_nod": 0.03,
                "r_sh": 0.07, "r_ap": -0.68, "r_ar": -0.34, "r_fp": -0.74,
                "r_curl": 0.12, "r_spread": 0.18,
                "l_sh": 0.06, "l_ap": -0.56, "l_ar": 0.30, "l_fp": -0.94,
                "l_curl": 0.45, "l_spread": 0.08,
                "l_thigh_p": -0.08, "l_thigh_r": -0.018, "l_shin_p": 0.14, "l_foot_p": -0.06,
                "r_thigh_p": -0.05, "r_thigh_r": -0.018, "r_shin_p": 0.10, "r_foot_p": -0.05,
            }),
            (8 * b, {
                "hip_x": -0.035, "hip_y": -0.015, "hip_roll": 0.035, "hip_yaw": -0.10,
                "torso_lean_z": -0.05, "torso_twist_y": -0.12, "torso_lean_x": -0.03,
                "head_tilt": 0.07, "head_nod": -0.05, "head_turn": -0.05,
                "r_sh": 0.08, "r_ap": -0.82, "r_ar": -0.42, "r_fp": -0.68, "r_fr": -0.22, "r_hr": -0.24,
                "r_curl": 0.04, "r_spread": 0.24,
                "l_sh": 0.05, "l_ap": -0.58, "l_ar": 0.24, "l_fp": -1.08,
                "l_idx_curl": 0.92, "l_mid_curl": 0.95, "l_rng_curl": 0.95, "l_thm_curl": 0.0,
                "l_thigh_p": -0.12, "l_thigh_r": -0.035, "l_shin_p": 0.22, "l_foot_p": -0.10,
                "r_thigh_p": -0.08, "r_thigh_r": -0.035, "r_shin_p": 0.16, "r_foot_p": -0.08,
            }),
        ]
    )

    # 5. WAVE_HI — open fanned welcoming fingers
    wave_hi = (
        "wave_hi", False, None, [
            (0.0, {"l_ar": 0.05, "r_ar": -0.05, "l_curl": 0.18, "r_curl": 0.18}),
            (0.45, {"torso_lean_z": -0.05, "head_tilt": -0.10, "l_sh": 0.10, "l_ap": -0.22, "l_ar": 1.32,
                    "l_fp": -0.30, "l_fr": 0.35, "l_hr": 0.28, "l_curl": 0.02, "l_spread": 0.26, "r_ar": -0.06}),
            (0.90, {"torso_lean_z": -0.06, "head_tilt": -0.12, "l_sh": 0.10, "l_ap": -0.22, "l_ar": 1.32,
                    "l_fp": -0.26, "l_fr": -0.28, "l_hr": -0.24, "l_curl": 0.02, "l_spread": 0.26, "r_ar": -0.06}),
            (1.35, {"torso_lean_z": -0.05, "head_tilt": -0.10, "l_sh": 0.10, "l_ap": -0.22, "l_ar": 1.32,
                    "l_fp": -0.30, "l_fr": 0.35, "l_hr": 0.28, "l_curl": 0.02, "l_spread": 0.26, "r_ar": -0.06}),
            (1.80, {"torso_lean_z": -0.06, "head_tilt": -0.12, "l_sh": 0.10, "l_ap": -0.22, "l_ar": 1.32,
                    "l_fp": -0.26, "l_fr": -0.28, "l_hr": -0.24, "l_curl": 0.02, "l_spread": 0.26, "r_ar": -0.06}),
            (2.35, {"torso_lean_z": -0.03, "head_tilt": -0.04, "l_sh": 0.04, "l_ap": -0.12, "l_ar": 0.55,
                    "l_fp": -0.18, "l_curl": 0.10, "l_spread": 0.12, "r_ar": -0.05}),
            (3.00, {"l_ar": 0.05, "r_ar": -0.05, "l_curl": 0.18, "r_curl": 0.18}),
        ]
    )

    # 6. ANGRY_FIRM — tight clenched fists, tense shoulders, grounded firm forward lean
    angry_firm = (
        "angry_firm", True, None, [
            (0.0, {"torso_lean_x": 0.14, "head_nod": 0.12, "head_turn": -0.06,
                   "l_sh": 0.14, "r_sh": 0.14, "l_ar": 0.32, "r_ar": -0.32, "l_ap": -0.34, "r_ap": -0.34,
                   "l_fp": -0.82, "r_fp": -0.82, "l_curl": 1.12, "r_curl": 1.12, "l_thm_curl": 0.75, "r_thm_curl": 0.75,
                   "l_thigh_p": -0.08, "l_shin_p": 0.14, "l_foot_p": -0.06,
                   "r_thigh_p": -0.08, "r_shin_p": 0.14, "r_foot_p": -0.06}),
            (0.8, {"torso_lean_x": 0.17, "head_nod": 0.15, "head_turn": 0.08,
                   "l_sh": 0.16, "r_sh": 0.16, "l_ar": 0.36, "r_ar": -0.36, "l_ap": -0.40, "r_ap": -0.40,
                   "l_fp": -0.92, "r_fp": -0.92, "l_curl": 1.18, "r_curl": 1.18, "l_thm_curl": 0.80, "r_thm_curl": 0.80,
                   "l_thigh_p": -0.10, "l_shin_p": 0.18, "l_foot_p": -0.08,
                   "r_thigh_p": -0.10, "r_shin_p": 0.18, "r_foot_p": -0.08}),
            (1.6, {"torso_lean_x": 0.14, "head_nod": 0.12, "head_turn": -0.08,
                   "l_sh": 0.14, "r_sh": 0.14, "l_ar": 0.30, "r_ar": -0.30, "l_ap": -0.32, "r_ap": -0.32,
                   "l_fp": -0.80, "r_fp": -0.80, "l_curl": 1.10, "r_curl": 1.10, "l_thm_curl": 0.72, "r_thm_curl": 0.72,
                   "l_thigh_p": -0.08, "l_shin_p": 0.14, "l_foot_p": -0.06,
                   "r_thigh_p": -0.08, "r_shin_p": 0.14, "r_foot_p": -0.06}),
            (2.4, {"torso_lean_x": 0.16, "head_nod": 0.14, "head_turn": 0.05,
                   "l_sh": 0.16, "r_sh": 0.16, "l_ar": 0.35, "r_ar": -0.35, "l_ap": -0.38, "r_ap": -0.38,
                   "l_fp": -0.88, "r_fp": -0.88, "l_curl": 1.15, "r_curl": 1.15, "l_thm_curl": 0.78, "r_thm_curl": 0.78,
                   "l_thigh_p": -0.09, "l_shin_p": 0.16, "l_foot_p": -0.07,
                   "r_thigh_p": -0.09, "r_shin_p": 0.16, "r_foot_p": -0.07}),
            (3.2, {"torso_lean_x": 0.14, "head_nod": 0.12, "head_turn": -0.06,
                   "l_sh": 0.14, "r_sh": 0.14, "l_ar": 0.32, "r_ar": -0.32, "l_ap": -0.34, "r_ap": -0.34,
                   "l_fp": -0.82, "r_fp": -0.82, "l_curl": 1.12, "r_curl": 1.12, "l_thm_curl": 0.75, "r_thm_curl": 0.75,
                   "l_thigh_p": -0.08, "l_shin_p": 0.14, "l_foot_p": -0.06,
                   "r_thigh_p": -0.08, "r_shin_p": 0.14, "r_foot_p": -0.06}),
        ]
    )

    # 7. SAD_SLUMP — grounded drooped posture, limp relaxed fingers
    sad_slump = (
        "sad_slump", True, None, [
            (0.0, {"torso_lean_x": 0.14, "head_nod": 0.30, "head_tilt": 0.04,
                   "l_sh": -0.15, "r_sh": -0.15, "l_ap": -0.14, "r_ap": -0.14, "l_ar": -0.03, "r_ar": 0.03,
                   "l_fp": -0.12, "r_fp": -0.12, "l_curl": 0.08, "r_curl": 0.08,
                   "l_thigh_p": -0.06, "l_shin_p": 0.10, "l_foot_p": -0.04,
                   "r_thigh_p": -0.06, "r_shin_p": 0.10, "r_foot_p": -0.04}),
            (1.8, {"torso_lean_x": 0.18, "head_nod": 0.36, "head_tilt": -0.06,
                   "l_sh": -0.18, "r_sh": -0.18, "l_ap": -0.18, "r_ap": -0.18, "l_ar": -0.04, "r_ar": 0.04,
                   "l_fp": -0.16, "r_fp": -0.16, "l_curl": 0.05, "r_curl": 0.05,
                   "l_thigh_p": -0.08, "l_shin_p": 0.14, "l_foot_p": -0.06,
                   "r_thigh_p": -0.08, "r_shin_p": 0.14, "r_foot_p": -0.06}),
            (3.6, {"torso_lean_x": 0.14, "head_nod": 0.30, "head_tilt": 0.04,
                   "l_sh": -0.15, "r_sh": -0.15, "l_ap": -0.14, "r_ap": -0.14, "l_ar": -0.03, "r_ar": 0.03,
                   "l_fp": -0.12, "r_fp": -0.12, "l_curl": 0.08, "r_curl": 0.08,
                   "l_thigh_p": -0.06, "l_shin_p": 0.10, "l_foot_p": -0.04,
                   "r_thigh_p": -0.06, "r_shin_p": 0.10, "r_foot_p": -0.04}),
        ]
    )

    # 8. HAPPY_CHEER — joyful grounded knee bounce & open cheering arms
    happy_cheer = (
        "happy_cheer", True, None, [
            (0.0, {"l_sh": 0.14, "r_sh": 0.14, "l_ar": 1.32, "r_ar": -1.32, "l_fp": -0.25, "r_fp": -0.25,
                   "l_curl": 0.04, "r_curl": 0.04, "l_spread": 0.24, "r_spread": 0.24, "head_tilt": -0.07,
                   "l_thigh_p": -0.16, "l_shin_p": 0.28, "l_foot_p": -0.12,
                   "r_thigh_p": -0.16, "r_shin_p": 0.28, "r_foot_p": -0.12}),
            (0.8, {"l_sh": 0.16, "r_sh": 0.16, "l_ar": 1.48, "r_ar": -1.48, "l_fp": -0.18, "r_fp": -0.18,
                   "l_curl": 0.02, "r_curl": 0.02, "l_spread": 0.26, "r_spread": 0.26, "head_tilt": 0.07, "head_nod": -0.08,
                   "l_thigh_p": -0.04, "l_shin_p": 0.08, "l_foot_p": -0.04,
                   "r_thigh_p": -0.04, "r_shin_p": 0.08, "r_foot_p": -0.04}),
            (1.6, {"l_sh": 0.14, "r_sh": 0.14, "l_ar": 1.30, "r_ar": -1.30, "l_fp": -0.28, "r_fp": -0.28,
                   "l_curl": 0.04, "r_curl": 0.04, "l_spread": 0.24, "r_spread": 0.24, "head_tilt": -0.07,
                   "l_thigh_p": -0.18, "l_shin_p": 0.30, "l_foot_p": -0.12,
                   "r_thigh_p": -0.18, "r_shin_p": 0.30, "r_foot_p": -0.12}),
            (2.4, {"l_sh": 0.16, "r_sh": 0.16, "l_ar": 1.46, "r_ar": -1.46, "l_fp": -0.18, "r_fp": -0.18,
                   "l_curl": 0.02, "r_curl": 0.02, "l_spread": 0.26, "r_spread": 0.26, "head_tilt": 0.07, "head_nod": -0.08,
                   "l_thigh_p": -0.04, "l_shin_p": 0.08, "l_foot_p": -0.04,
                   "r_thigh_p": -0.04, "r_shin_p": 0.08, "r_foot_p": -0.04}),
            (3.2, {"l_sh": 0.14, "r_sh": 0.14, "l_ar": 1.32, "r_ar": -1.32, "l_fp": -0.25, "r_fp": -0.25,
                   "l_curl": 0.04, "r_curl": 0.04, "l_spread": 0.24, "r_spread": 0.24, "head_tilt": -0.07,
                   "l_thigh_p": -0.16, "l_shin_p": 0.28, "l_foot_p": -0.12,
                   "r_thigh_p": -0.16, "r_shin_p": 0.28, "r_foot_p": -0.12}),
        ]
    )

    # 9. SURPRISED_REACT
    surprised_react = (
        "surprised_react", False, None, [
            (0.0, {"l_curl": 0.18, "r_curl": 0.18}),
            (0.28, {"torso_lean_x": -0.14, "head_nod": -0.10, "l_sh": 0.12, "r_sh": 0.12,
                    "l_ar": 0.56, "r_ar": -0.56, "l_ap": -0.78, "r_ap": -0.78, "l_fp": -0.72, "r_fp": -0.72,
                    "l_curl": 0.0, "r_curl": 0.0, "l_spread": 0.28, "r_spread": 0.28,
                    "l_thigh_p": -0.12, "l_shin_p": 0.20, "l_foot_p": -0.08,
                    "r_thigh_p": -0.12, "r_shin_p": 0.20, "r_foot_p": -0.08}),
            (1.30, {"torso_lean_x": -0.09, "head_nod": -0.06, "l_sh": 0.08, "r_sh": 0.08,
                    "l_ar": 0.44, "r_ar": -0.44, "l_ap": -0.60, "r_ap": -0.60, "l_fp": -0.58, "r_fp": -0.58,
                    "l_curl": 0.02, "r_curl": 0.02, "l_spread": 0.24, "r_spread": 0.24}),
            (2.40, {"l_curl": 0.18, "r_curl": 0.18}),
        ]
    )

    # 10. CONFUSED_TILT
    confused_tilt = (
        "confused_tilt", True, None, [
            (0.0, {"head_tilt": 0.24, "head_nod": -0.02, "r_sh": 0.08, "r_ar": -0.50, "r_ap": -0.34, "r_fp": -0.82,
                   "r_curl": 0.08, "r_spread": 0.20, "l_ar": 0.08, "l_curl": 0.20}),
            (1.6, {"head_tilt": 0.28, "head_nod": 0.04, "head_turn": 0.08, "r_sh": 0.10, "r_ar": -0.56, "r_ap": -0.38,
                   "r_fp": -0.90, "r_curl": 0.04, "r_spread": 0.24, "l_ar": 0.10, "l_curl": 0.22}),
            (3.2, {"head_tilt": 0.24, "head_nod": -0.02, "r_sh": 0.08, "r_ar": -0.50, "r_ap": -0.34, "r_fp": -0.82,
                   "r_curl": 0.08, "r_spread": 0.20, "l_ar": 0.08, "l_curl": 0.20}),
        ]
    )

    # 11. BOW_RESPECT
    bow_respect = (
        "bow_respect", False, None, [
            (0.0, {"l_curl": 0.18, "r_curl": 0.18}),
            (0.75, {"torso_lean_x": 0.36, "head_nod": 0.22, "l_ap": -0.18, "r_ap": -0.18,
                    "l_ar": -0.04, "r_ar": 0.04, "l_fp": -0.38, "r_fp": -0.38, "l_curl": 0.08, "r_curl": 0.08}),
            (1.75, {"torso_lean_x": 0.36, "head_nod": 0.22, "l_ap": -0.18, "r_ap": -0.18,
                    "l_ar": -0.04, "r_ar": 0.04, "l_fp": -0.38, "r_fp": -0.38, "l_curl": 0.08, "r_curl": 0.08}),
            (2.80, {"l_curl": 0.18, "r_curl": 0.18}),
        ]
    )

    # 12. SHY_FIDGET
    shy_fidget = (
        "shy_fidget", True, None, [
            (0.0, {"head_tilt": 0.18, "head_nod": 0.14, "torso_twist_y": 0.10, "l_ap": -0.22, "r_ap": -0.22,
                   "l_ar": -0.05, "r_ar": 0.05, "l_fp": -0.35, "r_fp": -0.35, "l_curl": 0.38, "r_curl": 0.38}),
            (1.6, {"head_tilt": 0.22, "head_nod": 0.16, "torso_twist_y": -0.10, "l_ap": -0.25, "r_ap": -0.25,
                   "l_ar": -0.04, "r_ar": 0.04, "l_fp": -0.42, "r_fp": -0.42, "l_curl": 0.50, "r_curl": 0.50}),
            (3.2, {"head_tilt": 0.18, "head_nod": 0.14, "torso_twist_y": 0.10, "l_ap": -0.22, "r_ap": -0.22,
                   "l_ar": -0.05, "r_ar": 0.05, "l_fp": -0.35, "r_fp": -0.35, "l_curl": 0.38, "r_curl": 0.38}),
        ]
    )

    return [
        idle_grounded, thinking_chin, prabowo_okegas, jokowi_joget,
        wave_hi, angry_firm, sad_slump, happy_cheer,
        surprised_react, confused_tilt, bow_respect, shy_fidget,
    ]


def main() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    out_dir = repo_root / "assets" / "bagusmax" / "animations"
    out_dir.mkdir(parents=True, exist_ok=True)
    workfile_path = repo_root / "assets" / "bagusmax" / "source" / "bagusmax_animations_v5_6.blend"

    arm_obj = bpy.data.objects.get("Bagusmax_Rig")
    if arm_obj is None:
        raise RuntimeError("Bagusmax_Rig armature not found in loaded .blend file")

    bpy.context.view_layer.objects.active = arm_obj
    arm_obj.select_set(True)
    bpy.ops.object.mode_set(mode="POSE")
    bpy.context.scene.render.fps = FPS

    if arm_obj.animation_data is None:
        arm_obj.animation_data_create()

    clips = _build_clips()
    exported: list[str] = []

    for name, loop, bpm, keyframes in clips:
        action = bpy.data.actions.new(name=f"Bagusmax_{name}")
        action.use_fake_user = True
        arm_obj.animation_data.action = action

        duration = max(t for t, _ in keyframes)
        total_frames = max(2, int(round(duration * FPS)) + 1)
        bpy.context.scene.frame_start = 0
        bpy.context.scene.frame_end = total_frames - 1

        for t_sec, pose_dict in keyframes:
            frame = int(round(t_sec * FPS))
            bpy.context.scene.frame_set(frame)
            _apply_semantic_pose_to_blender(arm_obj, pose_dict)
            _keyframe_all_bones(arm_obj, frame)

        _set_all_fcurves_bezier_auto(action)

        clip_json = _sample_action_to_clip(arm_obj, name, total_frames, loop=loop, bpm=bpm)
        json_path = out_dir / f"{name}.json"
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(clip_json, f, separators=(",", ":"))
        exported.append(f"{name}.json ({total_frames}f, {clip_json['duration']}s)")
        print(f"[BlenderBake] Exported {json_path} ({total_frames} frames, {json_path.stat().st_size} bytes)")

    # Save workfile WITHOUT touching bagusmax_white_anatomy_v4_1.blend or runtime GLBs
    bpy.ops.wm.save_as_mainfile(filepath=str(workfile_path))
    print(f"[BlenderBake] Saved Blender animation workfile: {workfile_path}")
    print(f"[BlenderBake] Completed {len(exported)} clips: {', '.join(exported)}")


if __name__ == "__main__":
    main()
