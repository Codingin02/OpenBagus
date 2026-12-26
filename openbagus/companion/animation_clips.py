"""Runtime loader, SLERP sampler, and cross-fade blender for Blender-baked skeletal clips."""

from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


def _quat_normalize(q: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(q, axis=-1, keepdims=True)
    n = np.where(n < 1e-8, 1.0, n)
    return (q / n).astype(np.float32)


def quat_slerp_batch(q0: np.ndarray, q1: np.ndarray, alpha: float) -> np.ndarray:
    """Vectorized shortest-path quaternion SLERP for arrays of shape (J, 4) [w, x, y, z]."""
    a = float(max(0.0, min(1.0, alpha)))
    if a <= 1e-6:
        return q0.astype(np.float32, copy=True)
    if a >= 1.0 - 1e-6:
        return q1.astype(np.float32, copy=True)

    q0n = _quat_normalize(q0)
    q1n = _quat_normalize(q1)
    dot = np.sum(q0n * q1n, axis=-1, keepdims=True)
    # Shortest-path sign flip
    q1n = np.where(dot < 0.0, -q1n, q1n)
    dot = np.clip(np.abs(dot), 0.0, 1.0)

    # Linear fallback when quaternions are nearly identical
    linear = _quat_normalize((1.0 - a) * q0n + a * q1n)
    theta_0 = np.arccos(dot)
    sin_theta_0 = np.sin(theta_0)
    safe_sin = np.where(sin_theta_0 < 1e-5, 1.0, sin_theta_0)
    s0 = np.sin((1.0 - a) * theta_0) / safe_sin
    s1 = np.sin(a * theta_0) / safe_sin
    slerped = _quat_normalize(s0 * q0n + s1 * q1n)
    return np.where(sin_theta_0 < 1e-5, linear, slerped).astype(np.float32)


def quat_wxyz_to_mat3(q: np.ndarray) -> np.ndarray:
    """Convert unit quaternion [w, x, y, z] to 3x3 rotation matrix."""
    w, x, y, z = float(q[0]), float(q[1]), float(q[2]), float(q[3])
    n = (w * w + x * x + y * y + z * z) ** 0.5
    if n < 1e-8:
        return np.eye(3, dtype=np.float32)
    w, x, y, z = w / n, x / n, y / n, z / n
    return np.array([
        [1.0 - 2.0 * (y * y + z * z), 2.0 * (x * y - z * w), 2.0 * (x * z + y * w)],
        [2.0 * (x * y + z * w), 1.0 - 2.0 * (x * x + z * z), 2.0 * (y * z - x * w)],
        [2.0 * (x * z - y * w), 2.0 * (y * z + x * w), 1.0 - 2.0 * (x * x + y * y)],
    ], dtype=np.float32)


def mat3_to_quat_wxyz(m: np.ndarray) -> np.ndarray:
    """Convert 3x3 rotation matrix to unit quaternion [w, x, y, z]."""
    tr = float(m[0, 0] + m[1, 1] + m[2, 2])
    if tr > 0.0:
        s = (tr + 1.0) ** 0.5 * 2.0
        w = 0.25 * s
        x = (m[2, 1] - m[1, 2]) / s
        y = (m[0, 2] - m[2, 0]) / s
        z = (m[1, 0] - m[0, 1]) / s
    elif m[0, 0] > m[1, 1] and m[0, 0] > m[2, 2]:
        s = (1.0 + m[0, 0] - m[1, 1] - m[2, 2]) ** 0.5 * 2.0
        w = (m[2, 1] - m[1, 2]) / s
        x = 0.25 * s
        y = (m[0, 1] + m[1, 0]) / s
        z = (m[0, 2] + m[2, 0]) / s
    elif m[1, 1] > m[2, 2]:
        s = (1.0 + m[1, 1] - m[0, 0] - m[2, 2]) ** 0.5 * 2.0
        w = (m[0, 2] - m[2, 0]) / s
        x = (m[0, 1] + m[1, 0]) / s
        y = 0.25 * s
        z = (m[1, 2] + m[2, 1]) / s
    else:
        s = (1.0 + m[2, 2] - m[0, 0] - m[1, 1]) ** 0.5 * 2.0
        w = (m[1, 0] - m[0, 1]) / s
        x = (m[0, 2] + m[2, 0]) / s
        y = (m[1, 2] + m[2, 1]) / s
        z = 0.25 * s
    q = np.array([w, x, y, z], dtype=np.float32)
    return _quat_normalize(q)


def quat_mul_wxyz(q1: np.ndarray, q2: np.ndarray) -> np.ndarray:
    """Multiply two quaternions [w, x, y, z]."""
    w1, x1, y1, z1 = float(q1[0]), float(q1[1]), float(q1[2]), float(q1[3])
    w2, x2, y2, z2 = float(q2[0]), float(q2[1]), float(q2[2]), float(q2[3])
    out = np.array([
        w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2,
        w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
        w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2,
        w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2,
    ], dtype=np.float32)
    return _quat_normalize(out)


def resolve_animations_dir() -> Path | None:
    """Locate bundled or repository ``assets/bagusmax/animations`` directory."""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(Path(sys._MEIPASS) / "assets" / "bagusmax" / "animations")
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).parent / "assets" / "bagusmax" / "animations")
    try:
        from openbagus.core.env import get_repo_root
        candidates.append(get_repo_root() / "assets" / "bagusmax" / "animations")
    except Exception:
        pass
    candidates.append(Path(__file__).resolve().parents[2] / "assets" / "bagusmax" / "animations")
    candidates.append(Path(r"E:\Projects\Tools Windows\OpenBagus\assets\bagusmax\animations"))
    candidates.append(Path.cwd() / "assets" / "bagusmax" / "animations")

    for p in candidates:
        if p.is_dir():
            return p
    return None


@dataclass
class AnimationClip:
    name: str
    fps: float
    loop: bool
    duration: float
    bpm: int | None
    joints: list[str]
    hips_deltas: np.ndarray   # (F, 3) float32
    rotations: np.ndarray     # (F, J, 4) float32 [w, x, y, z]

    def sample(self, time_s: float) -> tuple[np.ndarray, np.ndarray]:
        """Return interpolated ``(hips_delta (3,), rotations (J, 4))`` at ``time_s``."""
        n_frames = len(self.hips_deltas)
        if n_frames == 0:
            return np.zeros(3, dtype=np.float32), np.tile(np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32), (32, 1))
        if n_frames == 1 or self.duration <= 1e-6:
            return self.hips_deltas[0].copy(), self.rotations[0].copy()

        if self.loop:
            t = float(time_s) % self.duration
        else:
            t = max(0.0, min(self.duration, float(time_s)))

        f_pos = t * self.fps
        f0 = int(min(n_frames - 1, max(0, np.floor(f_pos))))
        f1 = (f0 + 1) % n_frames if self.loop else min(n_frames - 1, f0 + 1)
        alpha = float(max(0.0, min(1.0, f_pos - f0)))
        if f0 == f1 or alpha <= 1e-6:
            return self.hips_deltas[f0].copy(), self.rotations[f0].copy()

        hips = ((1.0 - alpha) * self.hips_deltas[f0] + alpha * self.hips_deltas[f1]).astype(np.float32)
        rots = quat_slerp_batch(self.rotations[f0], self.rotations[f1], alpha)
        return hips, rots


def blend_poses(
    pose_a: tuple[np.ndarray, np.ndarray],
    pose_b: tuple[np.ndarray, np.ndarray],
    alpha: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Smoothly blend two ``(hips_delta, rotations_32)`` poses via linear + SLERP."""
    a = float(max(0.0, min(1.0, alpha)))
    hips = ((1.0 - a) * pose_a[0] + a * pose_b[0]).astype(np.float32)
    rots = quat_slerp_batch(pose_a[1], pose_b[1], a)
    return hips, rots


def identity_pose(n_joints: int = 32) -> tuple[np.ndarray, np.ndarray]:
    q = np.zeros((n_joints, 4), dtype=np.float32)
    q[:, 0] = 1.0
    return np.zeros(3, dtype=np.float32), q


class AnimationClipLibrary:
    """Lazy-cached library of Blender-authored JSON skeletal clips."""

    _instance: AnimationClipLibrary | None = None

    def __init__(self, anim_dir: Path | None = None) -> None:
        self.anim_dir = anim_dir if anim_dir is not None else resolve_animations_dir()
        self._clips: dict[str, AnimationClip] = {}
        self._load_all()

    @classmethod
    def get_instance(cls) -> AnimationClipLibrary:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def _load_all(self) -> None:
        if self.anim_dir is None or not self.anim_dir.is_dir():
            logger.warning("Animations directory not found; clips unavailable.")
            return
        for jf in sorted(self.anim_dir.glob("*.json")):
            try:
                raw = json.loads(jf.read_text(encoding="utf-8"))
                frames = raw.get("frames", [])
                if not frames:
                    continue
                hips = np.array([f["hips_delta"] for f in frames], dtype=np.float32)
                rots = _quat_normalize(np.array([f["rotations"] for f in frames], dtype=np.float32))
                clip = AnimationClip(
                    name=str(raw.get("name", jf.stem)),
                    fps=float(raw.get("fps", 30.0)),
                    loop=bool(raw.get("loop", True)),
                    duration=float(raw.get("duration", 0.0)),
                    bpm=raw.get("bpm"),
                    joints=list(raw.get("joints", [])),
                    hips_deltas=hips,
                    rotations=rots,
                )
                self._clips[clip.name] = clip
            except Exception as exc:
                logger.warning("Failed to load animation clip %s: %s", jf, exc)

    def has_clip(self, name: str) -> bool:
        return name in self._clips

    def list_clips(self) -> list[str]:
        return sorted(self._clips.keys())

    def get_clip(self, name: str) -> AnimationClip | None:
        return self._clips.get(name)

    def sample_clip(self, name: str, time_s: float) -> tuple[np.ndarray, np.ndarray] | None:
        clip = self._clips.get(name)
        if clip is None:
            return None
        return clip.sample(time_s)
