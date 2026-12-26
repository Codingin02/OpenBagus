"""High-Performance glTF/GLB Model Loader for BAGUSMAX Codex Assets.

Loads Blender-authored production GLB assets:
  - Form FAST (WHITE): assets/bagusmax/runtime/bagusmax_white_anatomy_v4_1.glb
  - Form DEEP (ARMORED): assets/bagusmax/runtime/bagusmax_armored_v1_1.glb

Preserves full glTF 2.0 structure without mesh collapsing:
  - White V4.1: 11 meshes, 107,307 vertices, 208,032 triangles, 32 joints, 10 morph targets.
  - Armored V1.1: 130 meshes, 108,304 vertices, 200,782 triangles.
Supports sparse accessors, PBR material parameters, and pre-cached neutral geometry
for zero-latency 60 FPS real-time rendering.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
from pathlib import Path
import sys
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pygltflib

logger = logging.getLogger(__name__)

# Expected SHA-256 digests for authentic Codex Blender production exports
EXPECTED_WHITE_SHA256 = "9ec223bb6ecd563437ee17c2b7a20cdd74a9b10d7f98a74e0d1150bb66e9569b"
EXPECTED_ARMORED_SHA256 = "6e65c46e5d5d6256a1a67b497db395ce31a56749205860be0be397f2bb052afb"

WHITE_GLB_FILENAME = "bagusmax_white_anatomy_v4_1.glb"
ARMORED_GLB_FILENAME = "bagusmax_armored_v1_1.glb"


class CodexGLBLoadError(RuntimeError):
    """Raised when an authentic Codex GLB asset fails to locate, verify, or parse."""
    pass


def compute_file_sha256(filepath: str) -> str:
    """Compute lowercase hexadecimal SHA-256 digest of a file in streaming chunks."""
    sha = hashlib.sha256()
    with open(filepath, "rb") as f:
        while chunk := f.read(65536):
            sha.update(chunk)
    return sha.hexdigest().lower()


def resolve_glb_path(form: str) -> tuple[str, str, str]:
    """Resolve absolute path and expected SHA-256 for requested character form.
    
    Resolution search order:
      1. PyInstaller frozen _MEIPASS bundle
      2. PyInstaller frozen executable directory
      3. openbagus.core.env.get_repo_root()
      4. Repository root relative to this file
      5. Canonical workspace path: E:/Projects/Tools Windows/OpenBagus
      6. Current working directory
    
    Returns:
      (clean_form, absolute_path, expected_sha256)
    """
    clean = "white" if "white" in form.lower() else "armored"
    filename = WHITE_GLB_FILENAME if clean == "white" else ARMORED_GLB_FILENAME
    expected_hash = EXPECTED_WHITE_SHA256 if clean == "white" else EXPECTED_ARMORED_SHA256

    candidates: list[str] = []

    # 1. PyInstaller frozen temporary bundle
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(os.path.join(sys._MEIPASS, "assets", "bagusmax", "runtime", filename))

    # 2. PyInstaller frozen executable directory
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(sys.executable)
        candidates.append(os.path.join(exe_dir, "assets", "bagusmax", "runtime", filename))

    # 3. Core repo root resolver
    try:
        from openbagus.core.env import get_repo_root
        candidates.append(str(get_repo_root() / "assets" / "bagusmax" / "runtime" / filename))
    except Exception:
        pass

    # 4. Relative to model_loader.py (openbagus/companion -> repo root)
    rel_repo = Path(__file__).resolve().parents[2]
    candidates.append(str(rel_repo / "assets" / "bagusmax" / "runtime" / filename))

    # 5. Canonical project path
    candidates.append(os.path.abspath(os.path.join("E:/Projects/Tools Windows/OpenBagus", "assets", "bagusmax", "runtime", filename)))

    # 6. Current working directory
    candidates.append(os.path.abspath(os.path.join(os.getcwd(), "assets", "bagusmax", "runtime", filename)))

    for path in candidates:
        if os.path.isfile(path):
            return clean, os.path.abspath(path), expected_hash

    raise CodexGLBLoadError(
        f"CODEX_GLB_LOAD_FAILED: {filename} not found in any candidate path: {candidates}"
    )


def decode_accessor(glb: pygltflib.GLTF2, blob: bytes, acc_id: int | None) -> np.ndarray | None:
    """Decode a glTF accessor bufferView, handling sparse accessors for morph targets."""
    if acc_id is None:
        return None

    acc = glb.accessors[acc_id]
    dtype_map = {
        5126: np.float32,
        5123: np.uint16,
        5125: np.uint32,
        5121: np.uint8,
        5120: np.int8,
        5122: np.int16,
    }
    shape_map = {"VEC3": 3, "VEC2": 2, "SCALAR": 1, "VEC4": 4, "MAT4": (4, 4)}
    n_comp = shape_map.get(acc.type, 1)
    comp_size = n_comp if isinstance(n_comp, int) else (n_comp[0] * n_comp[1])
    dtype = dtype_map[acc.componentType]

    if acc.bufferView is not None:
        bv = glb.bufferViews[acc.bufferView]
        offset = (bv.byteOffset or 0) + (acc.byteOffset or 0)
        base = np.frombuffer(blob, dtype=dtype, offset=offset, count=acc.count * comp_size).copy()
        if isinstance(n_comp, int) and n_comp > 1:
            base = base.reshape((acc.count, n_comp))
        elif isinstance(n_comp, tuple):
            base = base.reshape((acc.count, n_comp[1], n_comp[0]))  # column-major
    else:
        shape = (acc.count, n_comp) if isinstance(n_comp, int) and n_comp > 1 else (acc.count,)
        base = np.zeros(shape, dtype=dtype)

    # Apply glTF sparse accessors (used by Blender for morph targets deltas)
    if acc.sparse is not None:
        sp = acc.sparse
        idx_bv = glb.bufferViews[sp.indices.bufferView]
        idx_offset = (idx_bv.byteOffset or 0) + (sp.indices.byteOffset or 0)
        idx_dtype = dtype_map[sp.indices.componentType]
        indices = np.frombuffer(blob, dtype=idx_dtype, offset=idx_offset, count=sp.count)

        val_bv = glb.bufferViews[sp.values.bufferView]
        val_offset = (val_bv.byteOffset or 0) + (sp.values.byteOffset or 0)
        values = np.frombuffer(blob, dtype=dtype, offset=val_offset, count=sp.count * comp_size)
        if isinstance(n_comp, int) and n_comp > 1:
            values = values.reshape((sp.count, n_comp))
        base[indices] = values

    return base


@dataclass
class PrimitiveData:
    mesh_name: str
    node_name: str
    positions: np.ndarray          # (N, 3) float32
    normals: np.ndarray            # (N, 3) float32
    colors: np.ndarray             # (N, 3) float32
    materials: np.ndarray          # (N, 2) float32 [metallic, roughness]
    indices: np.ndarray            # (M,) uint32
    joints: np.ndarray | None      # (N, 4) uint16 or None
    weights: np.ndarray | None     # (N, 4) float32 or None
    targets_pos: list[np.ndarray] = field(default_factory=list)  # list of (N, 3) float32
    targets_norm: list[np.ndarray] = field(default_factory=list) # list of (N, 3) float32
    is_eyes: np.ndarray | None = None  # (N,) bool
    world_matrix: np.ndarray = field(default_factory=lambda: np.eye(4, dtype=np.float32))
    rigid_joint_idx: int = 0


class BagusmaxModelAsset:
    """Loaded and verified authentic Codex Blender glTF asset."""

    def __init__(self, form: str) -> None:
        clean, glb_path, expected_hash = resolve_glb_path(form)
        self.form = clean
        self.glb_path = glb_path
        self.expected_hash = expected_hash
        self.actual_hash = compute_file_sha256(glb_path)

        if self.actual_hash != self.expected_hash:
            raise CodexGLBLoadError(
                f"CODEX_GLB_LOAD_FAILED: SHA256 checksum mismatch for {glb_path}!\n"
                f"  Actual:   {self.actual_hash}\n"
                f"  Expected: {self.expected_hash}"
            )

        self.primitives: list[PrimitiveData] = []
        self.total_vertices: int = 0
        self.total_triangles: int = 0
        self.mesh_names: list[str] = []
        self.joints_count: int = 0
        self.morph_targets_count: int = 0
        self.inv_bind_matrices: np.ndarray | None = None
        self.joint_node_indices: list[int] = []
        self.joint_names: list[str] = []
        self.joint_parent_indices: list[int] = []
        self.joint_index_by_name: dict[str, int] = {}
        self.joint_rest_positions: np.ndarray = np.zeros((0, 3), dtype=np.float32)

        # Pre-computed cached neutral buffers for 60 FPS zero-latency rendering
        self._neutral_vdata: np.ndarray | None = None
        self._skinned_vdata: np.ndarray | None = None
        self._neutral_idata: np.ndarray | None = None
        self._eye_vert_mask: np.ndarray | None = None
        self._head_vert_mask: np.ndarray | None = None
        self._neck_pivot: np.ndarray = np.array([0.0, 1.37, 0.0], dtype=np.float32)

        self._load()

    def _load(self) -> None:
        logger.info("Loading authentic Codex GLB asset: %s (form=%s)", self.glb_path, self.form)
        glb = pygltflib.GLTF2().load(self.glb_path)
        blob = glb.binary_blob()

        # 1. Decode materials
        materials_cache: list[tuple[np.ndarray, float, float]] = []
        for mat in glb.materials:
            pbr = mat.pbrMetallicRoughness
            base_col = (
                np.array(pbr.baseColorFactor[:3], dtype=np.float32)
                if pbr and pbr.baseColorFactor
                else np.array([0.9, 0.9, 0.9], dtype=np.float32)
            )
            metal = float(pbr.metallicFactor) if pbr and pbr.metallicFactor is not None else 0.0
            rough = float(pbr.roughnessFactor) if pbr and pbr.roughnessFactor is not None else 0.5
            materials_cache.append((base_col, metal, rough))

        # Build node parent map for skeleton hierarchy & rigid armor parenting
        node_parent_map: dict[int, int] = {}
        for idx_n, nd in enumerate(glb.nodes):
            for ch in (nd.children or []):
                node_parent_map[ch] = idx_n

        joint_node_to_idx: dict[int, int] = {}

        # 2. Decode skins
        if glb.skins:
            skin = glb.skins[0]
            self.joints_count = len(skin.joints)
            self.joint_node_indices = list(skin.joints)
            self.joint_names = [glb.nodes[j].name for j in skin.joints]
            self.joint_index_by_name = {nm: ji for ji, nm in enumerate(self.joint_names)}
            joint_node_to_idx = {ni: ji for ji, ni in enumerate(skin.joints)}
            self.joint_parent_indices = []
            for ni in skin.joints:
                p_ni = node_parent_map.get(ni)
                p_ji = -1
                while p_ni is not None:
                    if p_ni in joint_node_to_idx:
                        p_ji = joint_node_to_idx[p_ni]
                        break
                    p_ni = node_parent_map.get(p_ni)
                self.joint_parent_indices.append(p_ji)

            raw_inv = decode_accessor(glb, blob, skin.inverseBindMatrices)
            if raw_inv is not None:
                self.inv_bind_matrices = np.array([m.T for m in raw_inv], dtype=np.float32)
                rest_pts = []
                for m_inv in self.inv_bind_matrices:
                    try:
                        rest_pts.append(np.linalg.inv(m_inv)[:3, 3].astype(np.float32))
                    except Exception:
                        rest_pts.append(np.zeros(3, dtype=np.float32))
                self.joint_rest_positions = np.vstack(rest_pts).astype(np.float32)
                # Compute rest neck pivot if Neck joint exists in skeleton
                if "Neck" in self.joint_names:
                    neck_idx = self.joint_names.index("Neck")
                    self._neck_pivot = self.joint_rest_positions[neck_idx].copy()

        # Helper to compute local node transform
        def get_node_local_transform(node: pygltflib.Node) -> np.ndarray:
            T = np.eye(4, dtype=np.float32)
            if node.translation:
                T[:3, 3] = node.translation
            R = np.eye(4, dtype=np.float32)
            if node.rotation:
                qx, qy, qz, qw = node.rotation
                R[:3, :3] = np.array([
                    [1 - 2*qy*qy - 2*qz*qz, 2*qx*qy - 2*qz*qw, 2*qx*qz + 2*qy*qw],
                    [2*qx*qy + 2*qz*qw, 1 - 2*qx*qx - 2*qz*qz, 2*qy*qz - 2*qx*qw],
                    [2*qx*qz - 2*qy*qw, 2*qy*qz + 2*qx*qw, 1 - 2*qx*qx - 2*qy*qy]
                ], dtype=np.float32)
            S = np.eye(4, dtype=np.float32)
            if node.scale:
                S[0, 0], S[1, 1], S[2, 2] = node.scale
            return T @ R @ S

        # Traverse node hierarchy to accumulate world matrices for rigid nodes
        node_world_transforms: dict[int, np.ndarray] = {}

        def traverse_node(node_idx: int, parent_mat: np.ndarray) -> None:
            node = glb.nodes[node_idx]
            local_m = get_node_local_transform(node)
            world_m = parent_mat @ local_m
            node_world_transforms[node_idx] = world_m
            if node.children:
                for c in node.children:
                    traverse_node(c, world_m)

        scene = glb.scenes[glb.scene or 0]
        for root_n in scene.nodes:
            traverse_node(root_n, np.eye(4, dtype=np.float32))

        # 3. Decode all meshes and primitives without collapsing
        for node_idx, node in enumerate(glb.nodes):
            if node.mesh is None:
                continue
            mesh = glb.meshes[node.mesh]
            self.mesh_names.append(mesh.name)
            node_world = node_world_transforms.get(node_idx, np.eye(4, dtype=np.float32))

            for prim in mesh.primitives:
                pos = decode_accessor(glb, blob, prim.attributes.POSITION).astype(np.float32)
                norm = decode_accessor(glb, blob, prim.attributes.NORMAL).astype(np.float32)
                idx = decode_accessor(glb, blob, prim.indices).astype(np.uint32)

                # Materials & Vertex Colors
                mat_idx = prim.material if prim.material is not None else 0
                if 0 <= mat_idx < len(materials_cache):
                    base_col, metal, rough = materials_cache[mat_idx]
                else:
                    base_col, metal, rough = np.array([0.9, 0.9, 0.9], dtype=np.float32), 0.0, 0.5

                n_verts = len(pos)
                if prim.attributes.COLOR_0 is not None:
                    raw_c = decode_accessor(glb, blob, prim.attributes.COLOR_0)
                    vert_colors = raw_c[:, :3].astype(np.float32) if raw_c.ndim > 1 else np.tile(base_col, (n_verts, 1))
                else:
                    vert_colors = np.tile(base_col, (n_verts, 1)).astype(np.float32)

                mat_arr = np.tile(np.array([metal, rough], dtype=np.float32), (n_verts, 1))

                # Skinning
                joints = decode_accessor(glb, blob, prim.attributes.JOINTS_0) if prim.attributes.JOINTS_0 is not None else None
                weights = decode_accessor(glb, blob, prim.attributes.WEIGHTS_0) if prim.attributes.WEIGHTS_0 is not None else None
                if weights is not None:
                    w_sum = weights.sum(axis=1, keepdims=True)
                    w_sum[w_sum == 0] = 1.0
                    weights = weights / w_sum

                # Morph targets (deltas)
                t_pos_list = []
                t_norm_list = []
                if prim.targets:
                    self.morph_targets_count = max(self.morph_targets_count, len(prim.targets))
                    for t in prim.targets:
                        t_p_id = t["POSITION"] if isinstance(t, dict) else t.POSITION
                        t_n_id = t["NORMAL"] if isinstance(t, dict) else t.NORMAL
                        t_p = decode_accessor(glb, blob, t_p_id).astype(np.float32) if t_p_id is not None else np.zeros_like(pos)
                        t_n = decode_accessor(glb, blob, t_n_id).astype(np.float32) if t_n_id is not None else np.zeros_like(norm)
                        t_pos_list.append(t_p)
                        t_norm_list.append(t_n)

                # Eye vertices identification
                is_eye = (
                    ("eye" in node.name.lower() or "eye" in mesh.name.lower())
                    or (base_col[0] < 0.05 and base_col[1] < 0.05 and base_col[2] < 0.05 and pos[:, 1].mean() > 1.35)
                )
                eye_mask = np.full(n_verts, is_eye, dtype=bool)

                # Determine owning ancestor joint for rigid (unskinned) armor nodes
                rigid_ji = 0
                if weights is None and joint_node_to_idx:
                    cur_n: int | None = node_idx
                    while cur_n is not None:
                        if cur_n in joint_node_to_idx:
                            rigid_ji = joint_node_to_idx[cur_n]
                            break
                        cur_n = node_parent_map.get(cur_n)

                p_data = PrimitiveData(
                    mesh_name=mesh.name,
                    node_name=node.name,
                    positions=pos,
                    normals=norm,
                    colors=vert_colors,
                    materials=mat_arr,
                    indices=idx,
                    joints=joints,
                    weights=weights,
                    targets_pos=t_pos_list,
                    targets_norm=t_norm_list,
                    is_eyes=eye_mask,
                    world_matrix=node_world,
                    rigid_joint_idx=rigid_ji,
                )
                self.primitives.append(p_data)
                self.total_vertices += n_verts
                self.total_triangles += len(idx) // 3

        logger.info(
            "Codex GLB %s successfully loaded: %d verts, %d tris, %d meshes, %d joints, %d morphs",
            self.glb_path,
            self.total_vertices,
            self.total_triangles,
            len(self.mesh_names),
            self.joints_count,
            self.morph_targets_count,
        )

        self._build_neutral_buffers()

    def _build_neutral_buffers(self) -> None:
        """Construct concatenated neutral (11f) and GPU-skinned (21f) buffers at rest pose."""
        all_v = []
        all_skinned = []
        all_i = []
        all_eyes = []
        all_heads = []
        v_offset = 0

        for p in self.primitives:
            n_verts = len(p.positions)
            # For unskinned/rigid nodes, apply node world transform
            if p.weights is None:
                pos_h = np.hstack([p.positions, np.ones((n_verts, 1), dtype=np.float32)])
                pos = (pos_h @ p.world_matrix.T)[:, :3]
                norm = p.normals @ p.world_matrix[:3, :3].T
                norm_len = np.linalg.norm(norm, axis=1, keepdims=True)
                norm_len[norm_len == 0] = 1.0
                norm = norm / norm_len
                j_arr = np.zeros((n_verts, 4), dtype=np.float32)
                j_arr[:, 0] = float(p.rigid_joint_idx)
                w_arr = np.zeros((n_verts, 4), dtype=np.float32)
                w_arr[:, 0] = 1.0
            else:
                pos = p.positions.copy()
                norm = p.normals.copy()
                if p.joints is not None:
                    j_arr = p.joints[:, :4].astype(np.float32)
                    if j_arr.shape[1] < 4:
                        j_pad = np.zeros((n_verts, 4), dtype=np.float32)
                        j_pad[:, :j_arr.shape[1]] = j_arr
                        j_arr = j_pad
                else:
                    j_arr = np.zeros((n_verts, 4), dtype=np.float32)
                w_arr = p.weights[:, :4].astype(np.float32)
                w_sum = w_arr.sum(axis=1, keepdims=True)
                w_sum[w_sum == 0] = 1.0
                w_arr = w_arr / w_sum

            v_comb = np.hstack([pos, norm, p.colors, p.materials]).astype(np.float32)
            all_v.append(v_comb)
            all_i.append(p.indices + v_offset)

            # Eye vertices & side flags for expressive eye geometry shaping
            if p.is_eyes is not None:
                eye_bool = p.is_eyes
            else:
                eye_bool = np.zeros(n_verts, dtype=bool)
            all_eyes.append(eye_bool)

            part_flags = np.zeros((n_verts, 2), dtype=np.float32)
            if np.any(eye_bool):
                part_flags[eye_bool, 0] = 1.0
                part_flags[eye_bool & (pos[:, 0] > 0.015), 1] = -1.0   # Eye_L (+X)
                part_flags[eye_bool & (pos[:, 0] < -0.015), 1] = 1.0   # Eye_R (-X)

            v_skin = np.hstack([v_comb, j_arr, w_arr, part_flags]).astype(np.float32)
            all_skinned.append(v_skin)

            # Head vertices identification for restrained CPU head attention fallback
            name_lower = (p.node_name + " " + p.mesh_name).lower()
            if self.form == "white":
                is_head = p.mesh_name in ("White_Head", "Eye_ContourBridge", "Eye_L", "Eye_R")
            else:
                is_head = any(
                    k in name_lower
                    for k in (
                        "helmet",
                        "visor",
                        "chin",
                        "crown",
                        "ear_l",
                        "ear_r",
                        "fin_l",
                        "fin_r",
                        "gasket",
                        "face_frame",
                    )
                ) or (pos[:, 1].min() > 1.35 and p.weights is None and "arm" not in name_lower)

            head_mask = np.full(n_verts, is_head, dtype=bool)
            all_heads.append(head_mask)

            v_offset += n_verts

        self._neutral_vdata = np.vstack(all_v)
        self._skinned_vdata = np.ascontiguousarray(np.vstack(all_skinned), dtype=np.float32)
        self._neutral_idata = np.concatenate(all_i)
        self._eye_vert_mask = np.concatenate(all_eyes)
        self._head_vert_mask = np.concatenate(all_heads)


# Model cache for runtime reuse
_MODEL_CACHE: dict[str, BagusmaxModelAsset] = {}


def get_model_asset(form: str) -> BagusmaxModelAsset:
    """Retrieve or load cached authentic Bagusmax model asset."""
    clean = "white" if "white" in form.lower() else "armored"
    if clean not in _MODEL_CACHE:
        _MODEL_CACHE[clean] = BagusmaxModelAsset(clean)
    return _MODEL_CACHE[clean]


def get_asset_diagnostics(form: str = "white") -> dict[str, Any]:
    """Provide verified runtime diagnostics for the active Codex GLB asset."""
    asset = get_model_asset(form)
    return {
        "model_source": "CODEX_GLB",
        "form": asset.form.upper(),
        "asset_filename": os.path.basename(asset.glb_path),
        "resolved_asset": asset.glb_path,
        "asset_exists": True,
        "asset_sha256": asset.actual_hash,
        "expected_sha256": asset.expected_hash,
        "sha256_verified": (asset.actual_hash == asset.expected_hash),
        "renderer": "OPENGL",
        "procedural_fallback": "DISABLED",
        "total_vertices": asset.total_vertices,
        "total_triangles": asset.total_triangles,
        "mesh_count": len(asset.mesh_names),
        "mesh_names": asset.mesh_names,
        "joints_count": asset.joints_count,
        "morph_targets_count": asset.morph_targets_count,
    }


def _euler_rotation_matrix(rot_x: float, rot_y: float, rot_z: float) -> np.ndarray:
    """Build 3x3 Euler rotation matrix (YXZ order)."""
    cx, sx = math.cos(rot_x), math.sin(rot_x)
    cy, sy = math.cos(rot_y), math.sin(rot_y)
    cz, sz = math.cos(rot_z), math.sin(rot_z)

    Rx = np.array([[1.0, 0.0, 0.0], [0.0, cx, -sx], [0.0, sx, cx]], dtype=np.float32)
    Ry = np.array([[cy, 0.0, sy], [0.0, 1.0, 0.0], [-sy, 0.0, cy]], dtype=np.float32)
    Rz = np.array([[cz, -sz, 0.0], [sz, cz, 0.0], [0.0, 0.0, 1.0]], dtype=np.float32)
    return Ry @ Rx @ Rz


def _apply_foot_grounding(
    asset: BagusmaxModelAsset,
    mats: np.ndarray,
    gravity_offset_y: float = 0.0,
) -> float:
    """Shift all skin matrices vertically so the lowest foot sole rests on Y = 0.003 (+ gravity hop)."""
    l_idx = asset.joint_index_by_name.get("Foot_L", -1)
    r_idx = asset.joint_index_by_name.get("Foot_R", -1)
    if l_idx < 0 and r_idx < 0:
        return 0.0
    probes: list[tuple[int, np.ndarray]] = []
    if l_idx >= 0:
        probes.append((l_idx, np.array([0.171, 0.003, -0.04, 1.0], dtype=np.float32)))
        probes.append((l_idx, np.array([0.171, 0.003, 0.15, 1.0], dtype=np.float32)))
    if r_idx >= 0:
        probes.append((r_idx, np.array([-0.171, 0.003, -0.04, 1.0], dtype=np.float32)))
        probes.append((r_idx, np.array([-0.171, 0.003, 0.15, 1.0], dtype=np.float32)))
    min_y = min(float((mats[ji] @ pt)[1]) for ji, pt in probes)
    dy = (0.003 - min_y) + max(0.0, float(gravity_offset_y))
    if abs(dy) > 1e-6:
        mats[:, 1, 3] += dy
    return dy


def compute_dual_quats(skin_mats: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Convert rigid (32, 4, 4) skinning matrices into GLSL Dual Quaternions ``(qr, qd)``.

    Both output arrays have shape ``(32, 4)`` float32 in GLSL ``[x, y, z, w]`` layout.
    Eliminates Linear Blend Skinning candy-wrapper pinching & balloon deflation at
    shoulders and elbows across all angles.
    """
    from openbagus.companion.animation_clips import mat3_to_quat_wxyz
    n = len(skin_mats)
    qr = np.zeros((n, 4), dtype=np.float32)
    qd = np.zeros((n, 4), dtype=np.float32)
    qr[:, 3] = 1.0
    for i in range(n):
        m = skin_mats[i]
        # mat3_to_quat_wxyz returns [w, x, y, z] -> reorder to GLSL [x, y, z, w]
        qw, qx, qy, qz = mat3_to_quat_wxyz(m[:3, :3])
        qr[i] = (qx, qy, qz, qw)
        tx, ty, tz = float(m[0, 3]), float(m[1, 3]), float(m[2, 3])
        # Dual part: qd = 0.5 * (0, t) * qr
        qd[i, 0] = 0.5 * (tx * qw + ty * qz - tz * qy)
        qd[i, 1] = 0.5 * (-tx * qz + ty * qw + tz * qx)
        qd[i, 2] = 0.5 * (tx * qy - ty * qx + tz * qw)
        qd[i, 3] = 0.5 * (-tx * qx - ty * qy - tz * qz)
    return qr, qd


def get_joint_world_positions(form: str, skin_mats: np.ndarray | None = None) -> dict[str, np.ndarray]:
    """Return posed 3D model-space joint positions from ``skin_mats`` (or rest pose)."""
    asset = get_model_asset(form)
    out: dict[str, np.ndarray] = {}
    for ji, jname in enumerate(asset.joint_names):
        rest = asset.joint_rest_positions[ji]
        if skin_mats is not None and ji < len(skin_mats):
            ph = np.array([rest[0], rest[1], rest[2], 1.0], dtype=np.float32)
            out[jname] = (skin_mats[ji] @ ph)[:3].astype(np.float32)
        else:
            out[jname] = rest.copy()
    return out


def compute_skin_matrices(
    form: str,
    params: dict[str, float],
    clip_pose: tuple[np.ndarray, np.ndarray] | None = None,
    ik_overrides: dict[str, np.ndarray] | None = None,
    ground_feet: bool = True,
    gravity_offset_y: float = 0.0,
) -> np.ndarray:
    """Compute 32 forward-kinematics world-pivot skinning matrices (32, 4, 4) float32.

    Supports Blender-baked ``clip_pose=(hips_delta, quats_32)``, additive procedural
    joint/finger/leg rotations, real-time mouse ``ik_overrides``, and automatic foot
    grounding so feet never float or sink through the floor.
    Zero balloon chest scaling (breath_scale is permanently locked to 1.0).
    At rest pose (all params == 0, no clip, no IK), every matrix is exact identity.
    """
    asset = get_model_asset(form)
    n_joints = max(32, asset.joints_count)
    mats = np.repeat(np.eye(4, dtype=np.float32)[None, :, :], n_joints, axis=0)
    if asset.joints_count == 0 or len(asset.joint_rest_positions) == 0:
        return mats

    # Safety clamp for Armored pauldrons/wings so armor plates stay natural
    is_armored = (asset.form == "armored")
    arm_roll_cap = 1.65 if is_armored else 2.25
    arm_pitch_cap = 1.35 if is_armored else 1.85

    def _clamp(val: float, limit: float) -> float:
        return max(-limit, min(limit, float(val)))

    # Map additive procedural animation params -> per-joint Euler rotations & translation deltas
    rot_map: dict[str, tuple[float, float, float]] = {}
    trans_map: dict[str, tuple[float, float, float]] = {}

    def _add_rot(jname: str, rx: float = 0.0, ry: float = 0.0, rz: float = 0.0) -> None:
        if abs(rx) <= 1e-5 and abs(ry) <= 1e-5 and abs(rz) <= 1e-5:
            return
        prx, pry, prz = rot_map.get(jname, (0.0, 0.0, 0.0))
        rot_map[jname] = (prx + rx, pry + ry, prz + rz)

    hip_x = _clamp(params.get("hip_x", 0.0), 0.14)
    hip_y = _clamp(params.get("hip_y", 0.0), 0.14)
    hip_roll = _clamp(params.get("hip_roll", 0.0), 0.25)
    hip_yaw = _clamp(params.get("hip_yaw", 0.0), 0.45)
    if abs(hip_x) > 1e-4 or abs(hip_y) > 1e-4:
        trans_map["Hips"] = (hip_x, hip_y, 0.0)
    _add_rot("Hips", 0.0, hip_yaw, hip_roll)

    # Split torso bends cleanly between Spine and Chest
    t_lean_x = _clamp(params.get("torso_lean_x", 0.0), 0.55)
    t_lean_z = _clamp(params.get("torso_lean_z", 0.0), 0.35)
    t_twist_y = _clamp(params.get("torso_twist_y", 0.0), 0.50)
    _add_rot("Spine", t_lean_x * 0.45, t_twist_y * 0.45, t_lean_z * 0.45)
    _add_rot("Chest", t_lean_x * 0.55, t_twist_y * 0.55, t_lean_z * 0.55)

    h_nod = _clamp(params.get("head_nod", 0.0), 0.55)
    h_turn = _clamp(params.get("head_turn", 0.0), 0.85)
    h_tilt = _clamp(params.get("head_tilt", 0.0), 0.45)
    _add_rot("Neck", h_nod * 0.35, h_turn * 0.35, h_tilt * 0.35)
    _add_rot("Head", h_nod * 0.65, h_turn * 0.65, h_tilt * 0.65)

    l_sh = _clamp(params.get("l_shoulder_lift", 0.0), 0.30)
    r_sh = _clamp(params.get("r_shoulder_lift", 0.0), 0.30)
    l_ap = _clamp(params.get("l_arm_pitch", 0.0), arm_pitch_cap)
    l_ay = _clamp(params.get("l_arm_yaw", 0.0), 1.2)
    l_ar = _clamp(params.get("l_arm_roll", 0.0), arm_roll_cap)
    r_ap = _clamp(params.get("r_arm_pitch", 0.0), arm_pitch_cap)
    r_ay = _clamp(params.get("r_arm_yaw", 0.0), 1.2)
    r_ar = _clamp(params.get("r_arm_roll", 0.0), arm_roll_cap)

    if abs(l_sh) > 1e-4 or abs(l_ar) > 1e-4 or abs(l_ap) > 1e-4 or abs(l_ay) > 1e-4:
        _add_rot("Shoulder_L", l_ap * 0.22, l_ay * 0.22, l_sh + l_ar * 0.22)
        _add_rot("ShoulderVolume_L", l_ap * 0.35, l_ay * 0.35, l_ar * 0.35)
        _add_rot("UpperArm_L", l_ap * 0.78, l_ay * 0.78, l_ar * 0.78)

    if abs(r_sh) > 1e-4 or abs(r_ar) > 1e-4 or abs(r_ap) > 1e-4 or abs(r_ay) > 1e-4:
        _add_rot("Shoulder_R", r_ap * 0.22, r_ay * 0.22, -r_sh + r_ar * 0.22)
        _add_rot("ShoulderVolume_R", r_ap * 0.35, r_ay * 0.35, r_ar * 0.35)
        _add_rot("UpperArm_R", r_ap * 0.78, r_ay * 0.78, r_ar * 0.78)

    l_fp = _clamp(params.get("l_forearm_pitch", 0.0), 1.55)
    l_fr = _clamp(params.get("l_forearm_roll", 0.0), 1.20)
    if abs(l_fp) > 1e-4 or abs(l_fr) > 1e-4:
        _add_rot("ElbowVolume_L", l_fp * 0.45, 0.0, l_fr * 0.45)
        _add_rot("Forearm_L", l_fp, 0.0, l_fr)

    r_fp = _clamp(params.get("r_forearm_pitch", 0.0), 1.55)
    r_fr = _clamp(params.get("r_forearm_roll", 0.0), 1.20)
    if abs(r_fp) > 1e-4 or abs(r_fr) > 1e-4:
        _add_rot("ElbowVolume_R", r_fp * 0.45, 0.0, r_fr * 0.45)
        _add_rot("Forearm_R", r_fp, 0.0, r_fr)

    _add_rot("Hand_L", 0.0, 0.0, _clamp(params.get("l_hand_wave", 0.0), 0.70))
    _add_rot("Hand_R", 0.0, 0.0, _clamp(params.get("r_hand_wave", 0.0), 0.70))

    # Full 8-joint finger articulation (Left curl around -Z, Right curl around +Z)
    for side, sgn in (("l", -1.0), ("r", 1.0)):
        suf = side.upper()
        f_curl = _clamp(params.get(f"{side}_finger_curl", 0.0), 1.35)
        f_spread = _clamp(params.get(f"{side}_finger_spread", 0.0), 0.45)
        idx_c = _clamp(params.get(f"{side}_index_curl", f_curl), 1.35)
        thm_c = _clamp(params.get(f"{side}_thumb_curl", f_curl * 0.8), 1.15)
        _add_rot(f"Index_{suf}", f_spread * 0.90, 0.0, sgn * idx_c)
        _add_rot(f"Middle_{suf}", 0.0, 0.0, sgn * f_curl)
        _add_rot(f"Ring_{suf}", -f_spread * 0.90, 0.0, sgn * f_curl)
        _add_rot(f"Thumb_{suf}", f_spread * 0.85 + thm_c * 0.40, 0.0, sgn * thm_c * 0.65)

    # Legs & ankles (legacy l_knee_bend/r_knee_bend + explicit thigh/shin/foot params)
    l_knee = _clamp(params.get("l_knee_bend", 0.0), 0.55)
    r_knee = _clamp(params.get("r_knee_bend", 0.0), 0.55)
    if abs(l_knee) > 1e-4:
        _add_rot("Thigh_L", -l_knee * 0.55, 0.0, 0.0)
        _add_rot("Shin_L", l_knee * 0.85, 0.0, 0.0)
    if abs(r_knee) > 1e-4:
        _add_rot("Thigh_R", -r_knee * 0.55, 0.0, 0.0)
        _add_rot("Shin_R", r_knee * 0.85, 0.0, 0.0)

    for side in ("l", "r"):
        suf = side.upper()
        _add_rot(f"Thigh_{suf}", _clamp(params.get(f"{side}_thigh_pitch", 0.0), 1.2), 0.0, _clamp(params.get(f"{side}_thigh_roll", 0.0), 0.6))
        _add_rot(f"Shin_{suf}", _clamp(params.get(f"{side}_shin_pitch", 0.0), 1.4), 0.0, 0.0)
        _add_rot(f"Foot_{suf}", _clamp(params.get(f"{side}_foot_pitch", 0.0), 0.7), 0.0, 0.0)

    # Zero balloon chest inflation! breath_scale is intentionally ignored.
    if clip_pose is None and "clip_pose" in params:
        clip_pose = params.get("clip_pose")
    if ik_overrides is None and "ik_overrides" in params:
        ik_overrides = params.get("ik_overrides")
    if not rot_map and not trans_map and clip_pose is None and not ik_overrides and abs(gravity_offset_y) <= 1e-5:
        return mats

    clip_hips = clip_pose[0] if clip_pose is not None else None
    clip_rots = clip_pose[1] if clip_pose is not None else None

    from openbagus.companion.animation_clips import quat_wxyz_to_mat3

    computed: dict[int, np.ndarray] = {}

    def _compute_joint(ji: int) -> np.ndarray:
        if ji in computed:
            return computed[ji]
        p_ji = asset.joint_parent_indices[ji] if ji < len(asset.joint_parent_indices) else -1
        parent_m = _compute_joint(p_ji) if p_ji >= 0 else np.eye(4, dtype=np.float32)

        jname = asset.joint_names[ji]
        tx, ty, tz = trans_map.get(jname, (0.0, 0.0, 0.0))
        if clip_hips is not None and jname == "Hips":
            tx += float(clip_hips[0])
            ty += float(clip_hips[1])
            tz += float(clip_hips[2])

        # Build local rotation matrix (Clip SLERP rotation @ additive procedural delta)
        R_loc = np.eye(3, dtype=np.float32)
        has_rot = False
        if ik_overrides and jname in ik_overrides:
            # Override directly in world orientation relative to parent
            parent_R = parent_m[:3, :3]
            R_loc = parent_R.T @ ik_overrides[jname].astype(np.float32)
            has_rot = True
        else:
            if clip_rots is not None and ji < len(clip_rots):
                R_clip = quat_wxyz_to_mat3(clip_rots[ji])
                R_loc = R_clip
                has_rot = True
            rx, ry, rz = rot_map.get(jname, (0.0, 0.0, 0.0))
            if abs(rx) > 1e-5 or abs(ry) > 1e-5 or abs(rz) > 1e-5:
                R_loc = R_loc @ _euler_rotation_matrix(rx, ry, rz)
                has_rot = True

        has_trans = abs(tx) > 1e-5 or abs(ty) > 1e-5 or abs(tz) > 1e-5
        if not has_rot and not has_trans:
            m = parent_m
        else:
            pivot = asset.joint_rest_positions[ji]
            T_to = np.eye(4, dtype=np.float32)
            T_to[:3, 3] = pivot + np.array([tx, ty, tz], dtype=np.float32)
            T_from = np.eye(4, dtype=np.float32)
            T_from[:3, 3] = -pivot
            R = np.eye(4, dtype=np.float32)
            R[:3, :3] = R_loc
            m = parent_m @ (T_to @ R @ T_from)

        computed[ji] = m
        return m

    for ji in range(asset.joints_count):
        mats[ji] = _compute_joint(ji)

    if ground_feet:
        _apply_foot_grounding(asset, mats, gravity_offset_y=gravity_offset_y)
    elif abs(gravity_offset_y) > 1e-5:
        mats[:, 1, 3] += float(gravity_offset_y)

    return mats


def build_articulated_mesh(
    form: str,
    params: dict[str, float],
) -> tuple[np.ndarray, np.ndarray]:
    """Generate transformed vertex and index buffers for the active frame.

    Supports full 32-joint skeletal skinning (CPU vectorized fallback for tests/exports)
    and expressive eye shapes, while retaining the zero-copy neutral fast path.

    Output vertex layout (11 floats per vertex = 44 bytes):
      [0:3] in_position  (vec3)
      [3:6] in_normal    (vec3)
      [6:9] in_color     (vec3)
      [9:11] in_material (vec2: metallic, roughness)
    """
    asset = get_model_asset(form)

    head_nod = float(params.get("head_nod", 0.0))
    head_turn = float(params.get("head_turn", 0.0))
    head_tilt = float(params.get("head_tilt", 0.0))
    blink = max(0.0, min(1.0, float(params.get("blink", 0.0))))
    body_keys = (
        "hip_x", "hip_y", "hip_roll", "hip_yaw",
        "torso_lean_x", "torso_lean_z", "torso_twist_y",
        "l_shoulder_lift", "r_shoulder_lift",
        "l_arm_pitch", "l_arm_yaw", "l_arm_roll",
        "r_arm_pitch", "r_arm_yaw", "r_arm_roll",
        "l_forearm_pitch", "l_forearm_roll", "r_forearm_pitch", "r_forearm_roll",
        "l_hand_wave", "r_hand_wave", "l_knee_bend", "r_knee_bend",
    )
    has_body_motion = (
        any(abs(float(params.get(k, 0.0))) > 1e-4 for k in body_keys)
        or params.get("clip_pose") is not None
        or bool(params.get("ik_overrides"))
    )
    has_head_rot = abs(head_nod) > 1e-4 or abs(head_turn) > 1e-4 or abs(head_tilt) > 1e-4
    has_blink = blink > 1e-4 and asset._eye_vert_mask is not None and np.any(asset._eye_vert_mask)

    # Zero-latency fast path: neutral rest pose (zero copy, returns cached array)
    if not has_body_motion and not has_head_rot and not has_blink:
        return asset._neutral_vdata, asset._neutral_idata

    vdata = asset._neutral_vdata.copy()

    # Apply eye blink squash before skinning so eyes stay aligned with head
    if has_blink:
        eye_mask = asset._eye_vert_mask
        squash = 1.0 - (blink * 0.85)
        eye_center_y = 1.46
        vdata[eye_mask, 1] = (vdata[eye_mask, 1] - eye_center_y) * squash + eye_center_y

    if has_body_motion and asset._skinned_vdata is not None and asset.joints_count > 0:
        skin_mats = compute_skin_matrices(form, params)
        j_idx = asset._skinned_vdata[:, 11:15].astype(np.int32)
        w_val = asset._skinned_vdata[:, 15:19]
        pos = vdata[:, 0:3]
        norm = vdata[:, 3:6]
        out_pos = np.zeros_like(pos)
        out_norm = np.zeros_like(norm)
        for k in range(4):
            wk = w_val[:, k : k + 1]
            if not np.any(wk > 1e-6):
                continue
            jk = np.clip(j_idx[:, k], 0, len(skin_mats) - 1)
            mk = skin_mats[jk]
            out_pos += wk * (np.einsum("nij,nj->ni", mk[:, :3, :3], pos) + mk[:, :3, 3])
            out_norm += wk * np.einsum("nij,nj->ni", mk[:, :3, :3], norm)
        n_len = np.linalg.norm(out_norm, axis=1, keepdims=True)
        n_len[n_len == 0] = 1.0
        vdata[:, 0:3] = out_pos
        vdata[:, 3:6] = out_norm / n_len
    elif has_head_rot and asset._head_vert_mask is not None and np.any(asset._head_vert_mask):
        R_head = _euler_rotation_matrix(head_nod, head_turn, head_tilt)
        mask = asset._head_vert_mask
        p_head = vdata[mask, 0:3]
        vdata[mask, 0:3] = (p_head - asset._neck_pivot) @ R_head.T + asset._neck_pivot
        vdata[mask, 3:6] = vdata[mask, 3:6] @ R_head.T

    return vdata, asset._neutral_idata

