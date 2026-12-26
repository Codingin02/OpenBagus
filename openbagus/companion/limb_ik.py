"""Interactive mouse limb & leg/foot dragging with analytic 2-bone IK & gravity release."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from openbagus.companion.animation_clips import mat3_to_quat_wxyz, quat_wxyz_to_mat3

# Rest joint positions (shared identically by White V4.1 & Armored V1.1)
REST_POS = {
    "Neck": np.array([0.0, 1.370, 0.0], dtype=np.float32),
    "Head": np.array([0.0, 1.475, 0.0], dtype=np.float32),
    "UpperArm_L": np.array([0.3900, 1.3400, 0.0000], dtype=np.float32),
    "Forearm_L": np.array([0.4888, 0.9000, 0.0200], dtype=np.float32),
    "Hand_L": np.array([0.5017, 0.5500, 0.0660], dtype=np.float32),
    "UpperArm_R": np.array([-0.3900, 1.3400, 0.0000], dtype=np.float32),
    "Forearm_R": np.array([-0.4888, 0.9000, 0.0200], dtype=np.float32),
    "Hand_R": np.array([-0.5017, 0.5500, 0.0660], dtype=np.float32),
    "Thigh_L": np.array([0.1710, 0.4700, 0.0000], dtype=np.float32),
    "Shin_L": np.array([0.1710, 0.2400, 0.0000], dtype=np.float32),
    "Foot_L": np.array([0.1710, 0.0800, 0.0300], dtype=np.float32),
    "Thigh_R": np.array([-0.1710, 0.4700, 0.0000], dtype=np.float32),
    "Shin_R": np.array([-0.1710, 0.2400, 0.0000], dtype=np.float32),
    "Foot_R": np.array([-0.1710, 0.0800, 0.0300], dtype=np.float32),
}


def _rot_between_vectors(v_from: np.ndarray, v_to: np.ndarray) -> np.ndarray:
    """Return 3x3 rotation matrix rotating unit vector ``v_from`` onto ``v_to``."""
    a = np.asarray(v_from, dtype=np.float64)
    b = np.asarray(v_to, dtype=np.float64)
    na, nb = np.linalg.norm(a), np.linalg.norm(b)
    if na < 1e-8 or nb < 1e-8:
        return np.eye(3, dtype=np.float32)
    a /= na
    b /= nb
    c = float(np.clip(np.dot(a, b), -1.0, 1.0))
    if c > 1.0 - 1e-6:
        return np.eye(3, dtype=np.float32)
    if c < -1.0 + 1e-6:
        # 180 deg rotation around arbitrary orthogonal axis
        ortho = np.array([1.0, 0.0, 0.0], dtype=np.float64) if abs(a[0]) < 0.9 else np.array([0.0, 0.0, 1.0], dtype=np.float64)
        axis = np.cross(a, ortho)
        axis /= np.linalg.norm(axis)
        return (2.0 * np.outer(axis, axis) - np.eye(3)).astype(np.float32)
    v = np.cross(a, b)
    s = np.linalg.norm(v)
    vx = np.array([
        [0.0, -v[2], v[1]],
        [v[2], 0.0, -v[0]],
        [-v[1], v[0], 0.0],
    ], dtype=np.float64)
    R = np.eye(3) + vx + (vx @ vx) * ((1.0 - c) / (s * s))
    return R.astype(np.float32)


def solve_two_bone_ik(
    root_pos: np.ndarray,
    mid_rest: np.ndarray,
    end_rest: np.ndarray,
    target_pos: np.ndarray,
    pole_dir: np.ndarray,
    floor_y: float | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Analytic law-of-cosines 2-bone IK returning world-delta 3x3 rotations ``(R_upper, R_lower)``."""
    p0 = np.asarray(root_pos, dtype=np.float32)
    p1 = np.asarray(mid_rest, dtype=np.float32)
    p2 = np.asarray(end_rest, dtype=np.float32)
    tgt = np.asarray(target_pos, dtype=np.float32).copy()
    if floor_y is not None and tgt[1] < floor_y:
        tgt[1] = floor_y

    u1 = p1 - p0
    u2 = p2 - p1
    l1 = float(np.linalg.norm(u1))
    l2 = float(np.linalg.norm(u2))
    if l1 < 1e-5 or l2 < 1e-5:
        return np.eye(3, dtype=np.float32), np.eye(3, dtype=np.float32)

    to_t = tgt - p0
    dist_raw = float(np.linalg.norm(to_t))
    max_reach = (l1 + l2) * 0.992
    min_reach = abs(l1 - l2) + 0.03
    dist = max(min_reach, min(max_reach, dist_raw))
    dir_t = to_t / max(dist_raw, 1e-6)

    # Law of cosines for angle at root (alpha)
    cos_a = (l1 * l1 + dist * dist - l2 * l2) / max(2.0 * l1 * dist, 1e-6)
    cos_a = max(-1.0, min(1.0, cos_a))
    sin_a = math.sqrt(max(0.0, 1.0 - cos_a * cos_a))

    # Build bend plane normal orthogonal to dir_t aligned with pole_dir
    pole = np.asarray(pole_dir, dtype=np.float32)
    pole_perp = pole - float(np.dot(pole, dir_t)) * dir_t
    pnorm = float(np.linalg.norm(pole_perp))
    if pnorm < 1e-5:
        fallback = np.array([0.0, 0.0, 1.0], dtype=np.float32) if abs(dir_t[2]) < 0.9 else np.array([1.0, 0.0, 0.0], dtype=np.float32)
        pole_perp = fallback - float(np.dot(fallback, dir_t)) * dir_t
        pnorm = float(np.linalg.norm(pole_perp))
    pole_perp /= max(pnorm, 1e-6)

    mid_dir = dir_t * cos_a + pole_perp * sin_a
    solved_mid = p0 + mid_dir * l1
    solved_end = p0 + dir_t * dist
    low_dir = (solved_end - solved_mid) / max(float(np.linalg.norm(solved_end - solved_mid)), 1e-6)

    R_upper = _rot_between_vectors(u1 / l1, mid_dir)
    # Apply upper rotation to rest lower direction, then align to solved lower direction
    u2_after_upper = R_upper @ (u2 / l2)
    R_lower_delta = _rot_between_vectors(u2_after_upper, low_dir)
    R_lower_world = R_lower_delta @ R_upper
    return R_upper, R_lower_world


@dataclass
class LimbDragState:
    handle: str
    target_pos: np.ndarray
    rest_pos: np.ndarray
    velocity: np.ndarray = field(default_factory=lambda: np.zeros(3, dtype=np.float32))
    blend: float = 0.0
    grabbed: bool = False
    depth_z: float = 0.0


class InteractiveLimbController:
    """Allows grabbing Hands, Feet/Legs, and Head directly with the mouse, with real gravity release."""

    HANDLES = ("Hand_L", "Hand_R", "Foot_L", "Foot_R", "Head")
    HIT_RADIUS_PX = 46.0
    GRAVITY = 9.81

    def __init__(self) -> None:
        self.active_handle: str | None = None
        self.hovered_handle: str | None = None
        self.screen_handles: dict[str, tuple[float, float]] = {}
        self._mvp: np.ndarray = np.eye(4, dtype=np.float32)
        self._mvp_inv: np.ndarray = np.eye(4, dtype=np.float32)
        self._model_inv: np.ndarray = np.eye(4, dtype=np.float32)
        self._win_w: int = 480
        self._win_h: int = 560
        self._states: dict[str, LimbDragState] = {}
        self.landing_impulse: float = 0.0

    def update_projection(
        self,
        model: np.ndarray,
        view: np.ndarray,
        proj: np.ndarray,
        win_w: int,
        win_h: int,
        joint_positions_model: dict[str, np.ndarray],
    ) -> None:
        """Cache matrices (row-vector pyrr layout -> transpose to column-vector) and project handles."""
        self._win_w = max(1, int(win_w))
        self._win_h = max(1, int(win_h))
        # pyrr Matrix44 is row-major stored for OpenGL column-vector shader: mvp_col = proj.T @ view.T @ model.T
        m = np.asarray(model, dtype=np.float32).reshape(4, 4).T
        v = np.asarray(view, dtype=np.float32).reshape(4, 4).T
        p = np.asarray(proj, dtype=np.float32).reshape(4, 4).T
        mvp = p @ v @ m
        self._mvp = mvp
        try:
            self._mvp_inv = np.linalg.inv(mvp).astype(np.float32)
            self._model_inv = np.linalg.inv(m).astype(np.float32)
        except np.linalg.LinAlgError:
            self._mvp_inv = np.eye(4, dtype=np.float32)
            self._model_inv = np.eye(4, dtype=np.float32)

        projected: dict[str, tuple[float, float]] = {}
        for h in self.HANDLES:
            pt = joint_positions_model.get(h, REST_POS.get(h))
            if pt is None:
                continue
            ph = np.array([pt[0], pt[1], pt[2], 1.0], dtype=np.float32)
            clip = mvp @ ph
            if abs(clip[3]) < 1e-5:
                continue
            ndc = clip[:3] / clip[3]
            sx = (float(ndc[0]) * 0.5 + 0.5) * self._win_w
            sy = (1.0 - (float(ndc[1]) * 0.5 + 0.5)) * self._win_h
            projected[h] = (sx, sy)
        self.screen_handles = projected

    def pick_handle(self, cursor_x: float, cursor_y: float) -> str | None:
        best: str | None = None
        best_d = self.HIT_RADIUS_PX
        for h, (sx, sy) in self.screen_handles.items():
            d = math.hypot(cursor_x - sx, cursor_y - sy)
            if d < best_d:
                best_d = d
                best = h
        return best

    def _screen_to_model_pos(self, cursor_x: float, cursor_y: float, ndc_z: float) -> np.ndarray:
        ndc_x = (float(cursor_x) / self._win_w) * 2.0 - 1.0
        ndc_y = 1.0 - (float(cursor_y) / self._win_h) * 2.0
        clip = np.array([ndc_x, ndc_y, ndc_z, 1.0], dtype=np.float32)
        world = self._mvp_inv @ clip
        if abs(world[3]) > 1e-6:
            world = world / world[3]
        return world[:3].astype(np.float32)

    def _model_to_ndc_z(self, pt: np.ndarray) -> float:
        ph = np.array([pt[0], pt[1], pt[2], 1.0], dtype=np.float32)
        clip = self._mvp @ ph
        if abs(clip[3]) < 1e-5:
            return 0.5
        return float(clip[2] / clip[3])

    def start_drag(self, handle: str, cursor_x: float, cursor_y: float) -> bool:
        if handle not in self.HANDLES:
            return False
        rest = REST_POS[handle].copy()
        depth_z = self._model_to_ndc_z(rest)
        cur = self._screen_to_model_pos(cursor_x, cursor_y, depth_z)
        st = self._states.get(handle)
        if st is None:
            st = LimbDragState(handle=handle, target_pos=cur, rest_pos=rest, blend=1.0, grabbed=True, depth_z=depth_z)
            self._states[handle] = st
        else:
            st.target_pos = cur
            st.velocity[:] = 0.0
            st.grabbed = True
            st.blend = 1.0
            st.depth_z = depth_z
        self.active_handle = handle
        return True

    def update_drag(self, cursor_x: float, cursor_y: float) -> None:
        h = self.active_handle
        if not h or h not in self._states:
            return
        st = self._states[h]
        tgt = self._screen_to_model_pos(cursor_x, cursor_y, st.depth_z)
        # Keep feet above floor plane Y=0.08 and nudge slightly forward when lifted so knee bends naturally
        if h in ("Foot_L", "Foot_R"):
            tgt[1] = max(0.08, min(0.60, float(tgt[1])))
            lift = tgt[1] - 0.08
            tgt[2] = max(-0.18, min(0.32, float(tgt[2]) + lift * 0.25))
            tgt[0] = max(-0.48, min(0.48, float(tgt[0])))
        elif h in ("Hand_L", "Hand_R"):
            tgt[1] = max(0.28, min(1.88, float(tgt[1])))
            tgt[0] = max(-1.15, min(1.15, float(tgt[0])))
            # Gently lift forward in front of torso so dragging feels 3D & natural
            root = REST_POS["UpperArm_L" if h == "Hand_L" else "UpperArm_R"]
            tgt[2] = max(-0.25, min(0.65, float(tgt[2]) + 0.14 if tgt[1] > root[1] - 0.1 else float(tgt[2]) + 0.08))
        elif h == "Head":
            tgt[1] = max(1.25, min(1.75, float(tgt[1])))
            tgt[0] = max(-0.35, min(0.35, float(tgt[0])))
        st.target_pos = tgt
        st.blend = 1.0

    def release_drag(self) -> None:
        h = self.active_handle
        if h and h in self._states:
            self._states[h].grabbed = False
        self.active_handle = None

    def step(self, dt: float) -> None:
        """Advance gravity fall for released feet and critically damped springs for arms/head."""
        dt = max(0.0, min(0.05, float(dt)))
        self.landing_impulse = max(0.0, self.landing_impulse - dt * 1.5)
        done: list[str] = []
        for h, st in self._states.items():
            if st.grabbed:
                continue
            if h in ("Foot_L", "Foot_R"):
                # Real vertical gravity fall back to floor Y = rest_pos[1] (0.08)
                if st.target_pos[1] > st.rest_pos[1] + 0.004:
                    st.velocity[1] -= self.GRAVITY * dt
                    st.target_pos += st.velocity * dt
                    # Gentle horizontal return while dropping
                    st.target_pos[0] += (st.rest_pos[0] - st.target_pos[0]) * min(1.0, dt * 6.0)
                    st.target_pos[2] += (st.rest_pos[2] - st.target_pos[2]) * min(1.0, dt * 6.0)
                    if st.target_pos[1] <= st.rest_pos[1]:
                        st.target_pos[1] = st.rest_pos[1]
                        self.landing_impulse = min(0.16, abs(float(st.velocity[1])) * 0.04)
                        st.velocity[:] = 0.0
                else:
                    st.blend = max(0.0, st.blend - dt * 3.8)
            else:
                # Critically damped spring back to active animation
                diff = st.rest_pos - st.target_pos
                acc = diff * 22.0 - st.velocity * 9.0
                st.velocity += acc * dt
                st.target_pos += st.velocity * dt
                st.blend = max(0.0, st.blend - dt * 1.6)
            if st.blend <= 0.01:
                done.append(h)
        for h in done:
            del self._states[h]

    def has_active_overrides(self) -> bool:
        return bool(self._states)

    def get_balance_pose(self) -> dict[str, float]:
        """Compute active counterbalance shifts & arm extension while a leg/foot is lifted against gravity."""
        out: dict[str, float] = {}
        fl = self._states.get("Foot_L")
        fr = self._states.get("Foot_R")
        lift_l = 0.0
        lift_r = 0.0
        z_l = 0.0
        z_r = 0.0
        if fl is not None and fl.blend > 0.02:
            lift_l = max(0.0, min(1.0, (float(fl.target_pos[1]) - 0.08) / 0.24)) * float(fl.blend)
            z_l = float(fl.target_pos[2]) - float(fl.rest_pos[2])
        if fr is not None and fr.blend > 0.02:
            lift_r = max(0.0, min(1.0, (float(fr.target_pos[1]) - 0.08) / 0.24)) * float(fr.blend)
            z_r = float(fr.target_pos[2]) - float(fr.rest_pos[2])

        net_lift = lift_l - lift_r
        total_lift = max(lift_l, lift_r)
        if total_lift <= 0.01:
            return out

        # Shift hips directly over the planted support leg & lean torso opposite to prevent falling!
        out["hip_x"] = -0.115 * net_lift
        out["hip_roll"] = 0.055 * net_lift
        out["torso_lean_z"] = -0.135 * net_lift
        swing_z = z_l if lift_l >= lift_r else z_r
        out["torso_lean_x"] = max(-0.22, min(0.22, -swing_z * 0.65 * total_lift))
        # Bend planted standing knee slightly to absorb full body weight
        if lift_l > lift_r:
            out["r_knee_bend"] = 0.14 * lift_l
        else:
            out["l_knee_bend"] = 0.14 * lift_r
        # Instinctively extend both arms gently outward for dynamic balance
        if "Hand_L" not in self._states:
            out["l_arm_roll"] = 0.42 * total_lift
            out["l_forearm_pitch"] = -0.22 * total_lift
            out["l_finger_spread"] = 0.18 * total_lift
        if "Hand_R" not in self._states:
            out["r_arm_roll"] = -0.42 * total_lift
            out["r_forearm_pitch"] = -0.22 * total_lift
            out["r_finger_spread"] = 0.18 * total_lift
        return out

    def get_ik_overrides(self) -> dict[str, np.ndarray]:
        """Return per-joint world-space 3x3 rotation overrides for ``compute_skin_matrices``."""
        overrides: dict[str, np.ndarray] = {}
        if not self._states:
            return overrides

        for h, st in self._states.items():
            if st.blend <= 0.01:
                continue
            b = float(st.blend)
            if h in ("Hand_L", "Hand_R"):
                suf = "L" if h == "Hand_L" else "R"
                sgn = 1.0 if suf == "L" else -1.0
                root = REST_POS[f"UpperArm_{suf}"]
                mid = REST_POS[f"Forearm_{suf}"]
                end = REST_POS[f"Hand_{suf}"]
                pole = np.array([sgn * 0.5, -0.35, -0.85], dtype=np.float32)
                R_up, R_low = solve_two_bone_ik(root, mid, end, st.target_pos, pole)
                # Blend softly when returning to animation
                q_up = mat3_to_quat_wxyz(R_up)
                q_id = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
                from openbagus.companion.animation_clips import quat_slerp_batch
                q_up_b = quat_slerp_batch(q_id[None, :], q_up[None, :], b)[0]
                q_low_b = quat_slerp_batch(q_id[None, :], mat3_to_quat_wxyz(R_low)[None, :], b)[0]
                overrides[f"UpperArm_{suf}"] = quat_wxyz_to_mat3(q_up_b)
                overrides[f"ShoulderVolume_{suf}"] = quat_wxyz_to_mat3(quat_slerp_batch(q_id[None, :], q_up_b[None, :], 0.45)[0])
                overrides[f"Forearm_{suf}"] = quat_wxyz_to_mat3(q_low_b)
                overrides[f"ElbowVolume_{suf}"] = quat_wxyz_to_mat3(quat_slerp_batch(q_up_b[None, :], q_low_b[None, :], 0.45)[0])
                overrides[f"Hand_{suf}"] = quat_wxyz_to_mat3(q_low_b)
                # Gently open fingers while grabbed for natural lively feel
                curl_sgn = -1.0 if suf == "L" else 1.0
                f_angle = curl_sgn * 0.12 * b
                R_f = np.array([
                    [math.cos(f_angle), -math.sin(f_angle), 0.0],
                    [math.sin(f_angle), math.cos(f_angle), 0.0],
                    [0.0, 0.0, 1.0],
                ], dtype=np.float32) @ quat_wxyz_to_mat3(q_low_b)
                for fn in ("Index", "Middle", "Ring", "Thumb"):
                    overrides[f"{fn}_{suf}"] = R_f

            elif h in ("Foot_L", "Foot_R"):
                suf = "L" if h == "Foot_L" else "R"
                root = REST_POS[f"Thigh_{suf}"]
                mid = REST_POS[f"Shin_{suf}"]
                end = REST_POS[f"Foot_{suf}"]
                # Strictly forward +Z pole vector so knees NEVER bend backward!
                pole = np.array([0.0, 0.0, 1.0], dtype=np.float32)
                R_up, R_low = solve_two_bone_ik(root, mid, end, st.target_pos, pole, floor_y=0.08)
                q_id = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
                from openbagus.companion.animation_clips import quat_slerp_batch
                R_up_b = quat_wxyz_to_mat3(quat_slerp_batch(q_id[None, :], mat3_to_quat_wxyz(R_up)[None, :], b)[0])
                R_low_b = quat_wxyz_to_mat3(quat_slerp_batch(q_id[None, :], mat3_to_quat_wxyz(R_low)[None, :], b)[0])
                overrides[f"Thigh_{suf}"] = R_up_b
                overrides[f"Shin_{suf}"] = R_low_b
                # Keep foot roughly flat & realistic in world space
                overrides[f"Foot_{suf}"] = np.eye(3, dtype=np.float32)

            elif h == "Head":
                delta = st.target_pos - st.rest_pos
                yaw = max(-0.75, min(0.75, float(delta[0]) * 2.2)) * b
                pitch = max(-0.45, min(0.45, -float(delta[1]) * 1.8)) * b
                tilt = max(-0.35, min(0.35, -float(delta[0]) * 0.8)) * b
                cy, sy = math.cos(yaw), math.sin(yaw)
                cp, sp = math.cos(pitch), math.sin(pitch)
                ct, st_a = math.cos(tilt), math.sin(tilt)
                Ry = np.array([[cy, 0.0, sy], [0.0, 1.0, 0.0], [-sy, 0.0, cy]], dtype=np.float32)
                Rx = np.array([[1.0, 0.0, 0.0], [0.0, cp, -sp], [0.0, sp, cp]], dtype=np.float32)
                Rz = np.array([[ct, -st_a, 0.0], [st_a, ct, 0.0], [0.0, 0.0, 1.0]], dtype=np.float32)
                R_h = Ry @ Rx @ Rz
                overrides["Head"] = R_h
                overrides["Neck"] = quat_wxyz_to_mat3(
                    np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
                )
                from openbagus.companion.animation_clips import quat_slerp_batch
                q_id = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
                overrides["Neck"] = quat_wxyz_to_mat3(quat_slerp_batch(q_id[None, :], mat3_to_quat_wxyz(R_h)[None, :], 0.35)[0])

        return overrides
