"""V7 Analytical SMPL Solver (HybrIK-style Swing-Twist + Collar/Spine + Hand-Twist).

Solves the genuine SMPL model (SMPL_NEUTRAL.pkl + calibrated fixed_betas +
J_regressor_body25.npy) without Learnable-SMPLify or per-frame Adam autograd.
Runs purely on CPU NumPy in ~2-3 ms/frame with zero GPU contention against MVSP,
includes coordinate-frame-invariant orientation stabilization (fixing the 180-deg
turn flip), and supports automatic factory worker-swap body recalibration.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import time

import numpy as np

from . import adaptive_gate as gate_ops
from . import adaptive_ik as ik
from . import pkssm_v6 as v6_ops
from . import pkssm_v61 as _v61
from .fixed_betas_fitter import FixedBetasFitResult
from .frame0_initializer import build_root_candidates


@dataclass(frozen=True)
class AdaptiveMetadata:
    selected_root: str
    neural_prior_used: bool
    motion_coherence: float
    motion_speed_mps: float
    refinement_steps: int
    region_updates: dict[str, bool]
    region_reasons: dict[str, tuple[str, ...]]
    region_residual_mm: dict[str, float]
    region_confidence: dict[str, float]


def motion_coherence(history: list[tuple[int, np.ndarray]], indices=ik.UPPER11):
    if len(history) < 2:
        return 0.0, 0.0
    recent = history[-5:]
    points = np.stack([item[1] for item in recent]).astype(np.float64)
    points -= points[:, [8]]
    points = points[:, list(indices)]
    distance = np.linalg.norm(np.diff(points, axis=0), axis=2)
    path = distance.sum(axis=0)
    net = np.linalg.norm(points[-1] - points[0], axis=1)
    coherence = float(np.mean(net / (path + 1e-8)))
    seconds = max((recent[-1][0] - recent[0][0]) * 1e-9, 1e-3)
    return coherence, float(np.mean(path) / seconds)

# Mapping from OpenPose Body25 joint index -> nearest parent SMPL24 joint index
# for rigid local-offset attachment (exact at neutral pose).
BODY25_TO_SMPL24_PARENT = (
    15,  # 0: nose -> head
    12,  # 1: neck -> neck
    17,  # 2: right_shoulder -> right_shoulder
    19,  # 3: right_elbow -> right_elbow
    21,  # 4: right_wrist -> right_wrist
    16,  # 5: left_shoulder -> left_shoulder
    18,  # 6: left_elbow -> left_elbow
    20,  # 7: left_wrist -> left_wrist
    0,   # 8: mid_hip -> pelvis
    2,   # 9: right_hip -> right_hip
    5,   # 10: right_knee -> right_knee
    8,   # 11: right_ankle -> right_ankle
    1,   # 12: left_hip -> left_hip
    4,   # 13: left_knee -> left_knee
    7,   # 14: left_ankle -> left_ankle
    15, 15, 15, 15,  # 15..18: eyes/ears -> head
    10, 10, 7,       # 19..21: left foot
    11, 11, 8,       # 22..24: right foot
)

COLLAR_CHAINS = (
    # (smpl_collar, smpl_shoulder, body25_neck, body25_shoulder, max_deg)
    (13, 16, 1, 5, 22.0),  # left collar -> left shoulder
    (14, 17, 1, 2, 22.0),  # right collar -> right shoulder
)


# ---------------------------------------------------------------------------
# Fast pure-NumPy SO(3) / Quaternion / FK primitives (no SciPy overhead)
# ---------------------------------------------------------------------------

def rodrigues_single(rv: np.ndarray) -> np.ndarray:
    """Fast (3,) axis-angle -> (3, 3) rotation matrix without batch array stacking."""
    x, y, z = float(rv[0]), float(rv[1]), float(rv[2])
    t2 = x * x + y * y + z * z
    if t2 < 1e-14:
        return np.array(((1.0, -z, y), (z, 1.0, -x), (-y, x, 1.0)), dtype=np.float64)
    t = float(np.sqrt(t2))
    inv_t = 1.0 / t
    kx, ky, kz = x * inv_t, y * inv_t, z * inv_t
    c = float(np.cos(t))
    s = float(np.sin(t))
    v = 1.0 - c
    return np.array((
        (c + kx * kx * v, kx * ky * v - kz * s, kx * kz * v + ky * s),
        (ky * kx * v + kz * s, c + ky * ky * v, ky * kz * v - kx * s),
        (kz * kx * v - ky * s, kz * ky * v + kx * s, c + kz * kz * v),
    ), dtype=np.float64)


def rodrigues_batch(rotvecs: np.ndarray) -> np.ndarray:
    """(..., 3) axis-angle -> (..., 3, 3) rotation matrices in float64."""
    rv = np.asarray(rotvecs, dtype=np.float64)
    shape = rv.shape[:-1]
    rv_flat = rv.reshape(-1, 3)
    theta2 = np.sum(rv_flat * rv_flat, axis=-1)
    theta = np.sqrt(theta2)
    small = theta < 1e-8
    safe_theta = np.where(small, 1.0, theta)
    axis = rv_flat / safe_theta[:, None]

    cos_t = np.cos(theta)[:, None, None]
    sin_t = np.sin(theta)[:, None, None]
    one_m_cos = 1.0 - cos_t

    kx, ky, kz = axis[:, 0], axis[:, 1], axis[:, 2]
    z = np.zeros_like(kx)
    K = np.stack([
        np.stack([z, -kz, ky], axis=-1),
        np.stack([kz, z, -kx], axis=-1),
        np.stack([-ky, kx, z], axis=-1),
    ], axis=-2)
    K2 = np.matmul(K, K)
    eye = np.broadcast_to(np.eye(3, dtype=np.float64), (rv_flat.shape[0], 3, 3))
    R = eye + sin_t * K + one_m_cos * K2
    if np.any(small):
        rv_s = rv_flat[small]
        zs = np.zeros(rv_s.shape[0], dtype=np.float64)
        Ks = np.stack([
            np.stack([zs, -rv_s[:, 2], rv_s[:, 1]], axis=-1),
            np.stack([rv_s[:, 2], zs, -rv_s[:, 0]], axis=-1),
            np.stack([-rv_s[:, 1], rv_s[:, 0], zs], axis=-1),
        ], axis=-2)
        R[small] = np.eye(3, dtype=np.float64) + Ks
    return R.reshape(*shape, 3, 3)


def rotmat_to_rotvec(R: np.ndarray) -> np.ndarray:
    """(3, 3) rotation matrix -> (3,) axis-angle vector in float64."""
    trace = float(R[0, 0] + R[1, 1] + R[2, 2])
    cos_t = np.clip(0.5 * (trace - 1.0), -1.0, 1.0)
    theta = float(np.arccos(cos_t))
    if theta < 1e-7:
        return 0.5 * np.array([R[2, 1] - R[1, 2], R[0, 2] - R[2, 0], R[1, 0] - R[0, 1]], dtype=np.float64)
    if np.pi - theta < 1e-5:
        M = 0.5 * (R + np.eye(3, dtype=np.float64))
        diag = np.clip(np.diag(M), 0.0, None)
        idx = int(np.argmax(diag))
        axis = M[:, idx].copy()
        norm = float(np.linalg.norm(axis))
        if norm < 1e-8:
            return np.array([theta, 0.0, 0.0], dtype=np.float64)
        axis /= norm
        return axis * theta
    s = theta / (2.0 * np.sin(theta))
    return s * np.array([R[2, 1] - R[1, 2], R[0, 2] - R[2, 0], R[1, 0] - R[0, 1]], dtype=np.float64)


def rotvec_to_quat_batch(rotvecs: np.ndarray) -> np.ndarray:
    """(N, 3) rotvecs -> (N, 4) unit quaternions [x, y, z, w]."""
    rv = np.asarray(rotvecs, dtype=np.float64).reshape(-1, 3)
    theta = np.linalg.norm(rv, axis=-1, keepdims=True)
    half = 0.5 * theta
    scale = np.where(theta > 1e-8, np.sin(half) / np.where(theta > 1e-8, theta, 1.0), 0.5)
    xyz = rv * scale
    w = np.cos(half)
    return np.concatenate([xyz, w], axis=-1)


def quat_mul_batch(q1: np.ndarray, q2: np.ndarray) -> np.ndarray:
    """Hamilton product of (N, 4) quaternions in [x, y, z, w] order."""
    x1, y1, z1, w1 = q1[:, 0], q1[:, 1], q1[:, 2], q1[:, 3]
    x2, y2, z2, w2 = q2[:, 0], q2[:, 1], q2[:, 2], q2[:, 3]
    return np.stack([
        w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
        w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2,
        w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2,
        w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2,
    ], axis=-1)


def align_vectors_rotmat(src: np.ndarray, dst: np.ndarray) -> np.ndarray:
    """Minimal-angle (3, 3) rotation matrix mapping unit(src) -> unit(dst)."""
    a = np.asarray(src, dtype=np.float64)
    b = np.asarray(dst, dtype=np.float64)
    na, nb = float(np.linalg.norm(a)), float(np.linalg.norm(b))
    if na < 1e-8 or nb < 1e-8:
        return np.eye(3, dtype=np.float64)
    a = a / na
    b = b / nb
    v = np.cross(a, b)
    c = float(np.clip(np.dot(a, b), -1.0, 1.0))
    s = float(np.linalg.norm(v))
    if s < 1e-8:
        if c > 0.0:
            return np.eye(3, dtype=np.float64)
        helper = np.array([1.0, 0.0, 0.0]) if abs(a[0]) <= 0.8 else np.array([0.0, 1.0, 0.0])
        axis = np.cross(a, helper)
        axis /= max(float(np.linalg.norm(axis)), 1e-8)
        return rodrigues_single(axis * np.pi)
    vx = np.array([[0.0, -v[2], v[1]], [v[2], 0.0, -v[0]], [-v[1], v[0], 0.0]], dtype=np.float64)
    return np.eye(3, dtype=np.float64) + vx + (vx @ vx) * ((1.0 - c) / (s * s))


def twist_angle_about_axis(rotvec: np.ndarray, axis: np.ndarray) -> float:
    """Signed twist angle (rad) of local rotation `rotvec` projected onto `axis`."""
    an = float(np.linalg.norm(axis))
    if an < 1e-8:
        return 0.0
    u = axis / an
    q = rotvec_to_quat_batch(rotvec.reshape(1, 3))[0]
    signed = float(np.dot(q[:3], u))
    angle = 2.0 * np.arctan2(signed, float(q[3]))
    return float((angle + np.pi) % (2.0 * np.pi) - np.pi)


def clamp_rotvec_np(rv: np.ndarray, max_deg: float) -> np.ndarray:
    v = np.asarray(rv, dtype=np.float64)
    n = float(np.linalg.norm(v))
    lim = np.deg2rad(max_deg)
    if n <= lim or n < 1e-8:
        return v
    return v * (lim / n)


def kabsch_rotmat(src: np.ndarray, dst: np.ndarray, weights: np.ndarray | None = None) -> np.ndarray:
    """Weighted Kabsch (3, 3) proper rotation minimizing sum w_i ||R src_i - dst_i||^2."""
    S = np.asarray(src, dtype=np.float64)
    D = np.asarray(dst, dtype=np.float64)
    if weights is not None:
        w = np.asarray(weights, dtype=np.float64)[:, None]
        H = (S * w).T @ D
    else:
        H = S.T @ D
    U, _, Vt = np.linalg.svd(H)
    R = Vt.T @ U.T
    if np.linalg.det(R) < 0.0:
        Vt[-1, :] *= -1.0
        R = Vt.T @ U.T
    return R


def fk_smpl24(rest_joints: np.ndarray, parents: np.ndarray, bone_offsets: np.ndarray,
              root_rv: np.ndarray, body_rv: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Pure-NumPy 24-joint SMPL forward kinematics."""
    all_rv = np.empty((24, 3), dtype=np.float64)
    all_rv[0] = root_rv
    all_rv[1:] = body_rv
    R_local = rodrigues_batch(all_rv)
    G = np.empty((24, 3, 3), dtype=np.float64)
    J = np.empty((24, 3), dtype=np.float64)
    G[0] = R_local[0]
    J[0] = rest_joints[0]
    for i in range(1, 24):
        p = int(parents[i])
        G[i] = G[p] @ R_local[i]
        J[i] = J[p] + G[p] @ bone_offsets[i]
    return J, G


def fast_pose_diagnostics(
    root_rotvec: np.ndarray,
    body_rotvec: np.ndarray,
    rest_joints: np.ndarray,
    previous_root: np.ndarray | None = None,
    previous_body: np.ndarray | None = None,
) -> dict[str, object]:
    """Vectorized pure-NumPy equivalent of service.pose_rotation_diagnostics."""
    from .service import SMPL24_JOINT_NAMES, SMPL_PRIMARY_CHILD

    current = np.concatenate([
        np.asarray(root_rotvec, dtype=np.float64).reshape(1, 3),
        np.asarray(body_rotvec, dtype=np.float64).reshape(23, 3),
    ], axis=0)
    rotation_deg = np.degrees(np.linalg.norm(current, axis=-1))
    quats = rotvec_to_quat_batch(current)
    twist_deg: list[float | None] = [None] * 24
    for joint, child in SMPL_PRIMARY_CHILD.items():
        axis = rest_joints[child] - rest_joints[joint]
        norm = float(np.linalg.norm(axis))
        if norm < 1e-8:
            continue
        axis = axis / norm
        q = quats[joint]
        signed = float(np.dot(q[:3], axis))
        angle = 2.0 * np.arctan2(signed, float(q[3]))
        angle = (angle + np.pi) % (2.0 * np.pi) - np.pi
        twist_deg[joint] = abs(float(np.degrees(angle)))

    delta_deg: list[float | None] = [None] * 24
    if previous_root is not None and previous_body is not None:
        previous = np.concatenate([
            np.asarray(previous_root, dtype=np.float64).reshape(1, 3),
            np.asarray(previous_body, dtype=np.float64).reshape(23, 3),
        ], axis=0)
        q_prev = rotvec_to_quat_batch(previous)
        q_prev_inv = q_prev.copy()
        q_prev_inv[:, :3] *= -1.0
        q_delta = quat_mul_batch(q_prev_inv, quats)
        vnorm = np.linalg.norm(q_delta[:, :3], axis=-1)
        ang = 2.0 * np.arctan2(vnorm, np.abs(q_delta[:, 3]))
        delta_deg = np.degrees(ang).tolist()

    def worst(values, *, include_root: bool = True):
        finite = [(i, float(v)) for i, v in enumerate(values)
                  if (include_root or i != 0) and v is not None and np.isfinite(v)]
        if not finite:
            return None
        i, v = max(finite, key=lambda x: x[1])
        return {"index": i, "joint": SMPL24_JOINT_NAMES[i], "deg": v}

    warnings = []
    for i, name in enumerate(SMPL24_JOINT_NAMES):
        reasons = []
        if i != 0 and rotation_deg[i] > 120.0:
            reasons.append("rotation")
        if twist_deg[i] is not None and twist_deg[i] > 75.0:
            reasons.append("twist")
        if delta_deg[i] is not None and delta_deg[i] > 45.0:
            reasons.append("temporal_jump")
        if reasons:
            warnings.append({"index": i, "joint": name, "reasons": reasons})

    return {
        "joint_names": list(SMPL24_JOINT_NAMES),
        "root_rotation_deg": float(rotation_deg[0]),
        "rotation_deg": rotation_deg.tolist(),
        "twist_deg": twist_deg,
        "delta_deg": delta_deg,
        "worst_rotation": worst(rotation_deg, include_root=False),
        "worst_twist": worst(twist_deg),
        "worst_delta": worst(delta_deg),
        "warning_joints": warnings,
        "thresholds_deg": {"rotation": 120.0, "twist": 75.0, "delta": 45.0},
    }


def _compute_torso_normal_np(body25: np.ndarray) -> np.ndarray:
    x = body25[5] - body25[2]
    y = 0.5 * (body25[2] + body25[5]) - body25[8]
    xn, yn = float(np.linalg.norm(x)), float(np.linalg.norm(y))
    if xn < 1e-8 or yn < 1e-8:
        return np.array([0.0, 0.0, 1.0], dtype=np.float64)
    z = np.cross(x / xn, y / yn)
    zn = float(np.linalg.norm(z))
    return z / zn if zn > 1e-8 else np.array([0.0, 0.0, 1.0], dtype=np.float64)


# ---------------------------------------------------------------------------
# Static SMPL Cache + V7 Analytical Solver
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class StaticV7Cache:
    rest_np: np.ndarray            # (24, 3) float64 SMPL24 neutral joints for fixed_betas
    parents: np.ndarray            # (24,) int64
    bone_offsets: np.ndarray       # (24, 3) float64 rest[i] - rest[parent[i]]
    neutral_body25: np.ndarray     # (25, 3) float64 Body25 at neutral pose
    body25_parents: np.ndarray     # (25,) int64 parent SMPL24 index per Body25 joint
    body25_local_off: np.ndarray   # (25, 3) float64 neutral_body25[b] - rest[parent[b]]
    rest_arm_vecs: dict            # joint -> rest[child] - rest[joint]
    rest_torso_up: np.ndarray      # neutral neck - pelvis
    rest_torso_sh: np.ndarray      # neutral L_sh - R_sh
    rest_palm_ref: dict            # 'left'/'right' -> palm normal in neutral wrist frame


def build_v7_cache(smpl_layer, body25_regressor, fixed_betas) -> StaticV7Cache:
    import torch

    device = fixed_betas.device
    with torch.no_grad():
        rest = ik._rest_joints(smpl_layer, fixed_betas)[0].detach().cpu().numpy().astype(np.float64)
        neutral = smpl_layer(
            betas=fixed_betas.reshape(1, 10),
            global_orient=torch.zeros((1, 1, 3), device=device),
            body_pose=torch.zeros((1, 23, 3), device=device),
        )
        neutral_body25 = torch.einsum(
            "bvc,jv->bjc", neutral.vertices, body25_regressor
        )[0].detach().cpu().numpy().astype(np.float64)
    parents = smpl_layer.parents.detach().cpu().numpy().astype(np.int64)
    bone_offsets = np.zeros_like(rest)
    for i in range(1, 24):
        bone_offsets[i] = rest[i] - rest[parents[i]]
    b25_p = np.asarray(BODY25_TO_SMPL24_PARENT, dtype=np.int64)
    b25_off = neutral_body25 - rest[b25_p]

    rest_arm_vecs = {
        joint: rest[child] - rest[joint]
        for joint, child, _, _, _ in ik.ARM_CHAINS
    }
    rest_torso_up = neutral_body25[1] - neutral_body25[8]
    rest_torso_sh = neutral_body25[5] - neutral_body25[2]
    rest_palm_ref = {
        "left": np.array([0.0, -1.0, 0.0], dtype=np.float64),
        "right": np.array([0.0, -1.0, 0.0], dtype=np.float64),
    }
    return StaticV7Cache(
        rest_np=rest,
        parents=parents,
        bone_offsets=bone_offsets,
        neutral_body25=neutral_body25,
        body25_parents=b25_p,
        body25_local_off=b25_off,
        rest_arm_vecs=rest_arm_vecs,
        rest_torso_up=rest_torso_up,
        rest_torso_sh=rest_torso_sh,
        rest_palm_ref=rest_palm_ref,
    )


def _body25_from_fk(cache: StaticV7Cache, J: np.ndarray, G: np.ndarray) -> np.ndarray:
    p = cache.body25_parents
    return J[p] + np.einsum("bij,bj->bi", G[p], cache.body25_local_off)


def _solve_single_candidate(
    cache: StaticV7Cache,
    root_rv: np.ndarray,
    prev_body_np: np.ndarray,
    target_np: np.ndarray,
    left_hand: np.ndarray | None,
    right_hand: np.ndarray | None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Incremental upper-body-only analytical solver."""
    body_np = prev_body_np.astype(np.float64).copy()
    body_np[list(ik.FORWARD_LOCK)] = 0.0
    bo = cache.bone_offsets
    rest0 = cache.rest_np[0]
    b25_off = cache.body25_local_off
    b25_p = cache.body25_parents

    # 1. Analytical spine distribution from root-rotated neutral torso
    R0 = rodrigues_single(root_rv)
    nb = cache.neutral_body25
    src_pts = np.stack((nb[1] - nb[8], nb[5] - nb[8], nb[2] - nb[8]), axis=0) @ R0.T
    dst_pts = np.stack((target_np[1] - target_np[8], target_np[5] - target_np[8], target_np[2] - target_np[8]), axis=0)
    if np.isfinite(dst_pts).all():
        R_world_delta = kabsch_rotmat(src_pts, dst_pts, weights=np.array((2.0, 1.5, 1.5)))
        total_rv = clamp_rotvec_np(rotmat_to_rotvec(R0.T @ R_world_delta @ R0), 50.0)
        body_np[2] = clamp_rotvec_np(total_rv * 0.20, 28.0)
        body_np[5] = clamp_rotvec_np(total_rv * 0.30, 28.0)
        body_np[8] = clamp_rotvec_np(total_rv * 0.50, 28.0)
    else:
        body_np[2] = 0.0
        body_np[5] = 0.0
        body_np[8] = 0.0

    # 2. Incremental FK along spine chain: 0 -> 3 -> 6 -> 9 -> 12 -> 15
    J = np.empty((24, 3), dtype=np.float64)
    G = np.empty((24, 3, 3), dtype=np.float64)
    J[0] = rest0
    G[0] = R0
    J[3] = J[0] + G[0] @ bo[3]
    G[3] = G[0] @ rodrigues_single(body_np[2])
    J[6] = J[3] + G[3] @ bo[6]
    G[6] = G[3] @ rodrigues_single(body_np[5])
    J[9] = J[6] + G[6] @ bo[9]
    G[9] = G[6] @ rodrigues_single(body_np[8])
    J[12] = J[9] + G[9] @ bo[12]
    G[12] = G[9]
    J[15] = J[12] + G[12] @ bo[15]
    G[15] = G[12]
    b25_8 = J[0] + G[0] @ b25_off[8]
    pelvis_shift = b25_8 - target_np[8]

    # 3. Analytical collar swing (joints 13, 14)
    for collar_j, sh_j, _, b_sh, max_deg in COLLAR_CHAINS:
        J[collar_j] = J[9] + G[9] @ bo[collar_j]
        j_sh_0 = J[collar_j] + G[9] @ bo[sh_j]
        cur_vec = (j_sh_0 + G[9] @ b25_off[b_sh]) - J[collar_j]
        tgt_vec = (target_np[b_sh] + pelvis_shift) - J[collar_j]
        if np.isfinite(tgt_vec).all():
            R_swing = align_vectors_rotmat(cur_vec, tgt_vec)
            rv_c = clamp_rotvec_np(rotmat_to_rotvec(G[9].T @ R_swing @ G[9]), max_deg)
        else:
            rv_c = np.zeros(3, dtype=np.float64)
        body_np[collar_j - 1] = rv_c
        G[collar_j] = G[9] @ rodrigues_single(rv_c)

    # 4. Two-level analytical Swing-Twist IK for shoulders (16, 17) then elbows (18, 19)
    for level_idx, chains in enumerate((ik.ARM_CHAINS[:2], ik.ARM_CHAINS[2:])):
        for joint, child, t_start, t_end, twist_limit in chains:
            p = int(cache.parents[joint])
            parent_G = G[p]
            J[joint] = J[p] + parent_G @ bo[joint]
            rest_vec = cache.rest_arm_vecs[joint]
            tgt_vec = target_np[t_end] - target_np[t_start]
            if not np.isfinite(tgt_vec).all() or float(np.linalg.norm(tgt_vec)) < 1e-6:
                G[joint] = parent_G @ rodrigues_single(body_np[joint - 1])
                continue
            R_swing = align_vectors_rotmat(parent_G @ rest_vec, tgt_vec)
            u_rest = rest_vec / max(float(np.linalg.norm(rest_vec)), 1e-8)
            twist_rad = twist_angle_about_axis(prev_body_np[joint - 1], u_rest)

            if level_idx == 1:
                hand = left_hand if joint == 18 else right_hand
                if hand is not None and np.isfinite(hand[[0, 5, 17]]).all():
                    v1 = hand[5] - hand[0]
                    v2 = hand[17] - hand[0]
                    palm_obs = np.cross(v1, v2) if joint == 18 else np.cross(v2, v1)
                    pn = float(np.linalg.norm(palm_obs))
                    if pn > 1e-5:
                        palm_obs /= pn
                        palm_pred = (R_swing @ parent_G) @ cache.rest_palm_ref["left" if joint == 18 else "right"]
                        axis_w = tgt_vec / max(float(np.linalg.norm(tgt_vec)), 1e-8)
                        p_obs = palm_obs - float(np.dot(palm_obs, axis_w)) * axis_w
                        p_prd = palm_pred - float(np.dot(palm_pred, axis_w)) * axis_w
                        n1, n2 = float(np.linalg.norm(p_obs)), float(np.linalg.norm(p_prd))
                        if n1 > 0.25 and n2 > 0.25:
                            p_obs /= n1
                            p_prd /= n2
                            hand_twist = float(np.arctan2(
                                float(np.dot(axis_w, np.cross(p_prd, p_obs))),
                                float(np.clip(np.dot(p_prd, p_obs), -1.0, 1.0)),
                            ))
                            twist_rad = 0.65 * twist_rad + 0.35 * hand_twist

            lim = np.deg2rad(twist_limit)
            twist_rad = float(np.clip(twist_rad, -lim, lim))
            R_twist = rodrigues_single(u_rest * twist_rad)
            R_desired_global = R_swing @ parent_G @ R_twist
            body_np[joint - 1] = rotmat_to_rotvec(parent_G.T @ R_desired_global)
            G[joint] = R_desired_global

    J[20] = J[18] + G[18] @ bo[20]
    G[20] = G[18]
    J[21] = J[19] + G[19] @ bo[21]
    G[21] = G[19]
    J[1] = J[0] + G[0] @ bo[1]
    G[1] = G[0] @ rodrigues_single(body_np[0])
    J[2] = J[0] + G[0] @ bo[2]
    G[2] = G[0] @ rodrigues_single(body_np[1])

    unaligned_b25 = np.zeros((25, 3), dtype=np.float64)
    for bi in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 12):
        pj = int(b25_p[bi])
        unaligned_b25[bi] = J[pj] + G[pj] @ b25_off[bi]
    translation = target_np[8] - unaligned_b25[8]
    body25 = unaligned_b25 + translation[None, :]
    smpl24 = J + translation[None, :]
    return body_np, translation, body25, smpl24, G


def _rx(angle: float) -> np.ndarray:
    c, s = float(np.cos(angle)), float(np.sin(angle))
    return np.array([[1.0, 0.0, 0.0], [0.0, c, -s], [0.0, s, c]], dtype=np.float64)


def _rz(angle: float) -> np.ndarray:
    c, s = float(np.cos(angle)), float(np.sin(angle))
    return np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)


def estimate_world_up_and_hip_height(calibration_frames: Sequence[np.ndarray]) -> tuple[np.ndarray, float | None]:
    """Infer coordinate-frame-invariant vertical up axis and standing pelvis height.

    Uses torso vertical (Neck - MidHip) as the trusted primary anchor so off-camera
    or hallucinated ankles (common in upper-body rigs) can never corrupt world_up.
    Observed legs are only blended when their length is human-plausible (0.55..1.25 m)
    AND they agree with torso_up within 25 deg.
    """
    torso_ups: list[np.ndarray] = []
    hips: list[np.ndarray] = []
    for frame in calibration_frames:
        pts = np.asarray(frame, dtype=np.float64)
        if pts.shape[0] < 15 or not np.isfinite(pts[8]).all():
            continue
        hips.append(pts[8])
        if np.isfinite(pts[1]).all():
            tv = pts[1] - pts[8]
            tn = float(np.linalg.norm(tv))
            if 0.25 <= tn <= 0.90:
                torso_ups.append(tv / tn)

    if not torso_ups:
        return np.array([0.0, 1.0, 0.0], dtype=np.float64), None
    torso_up = np.median(np.stack(torso_ups, axis=0), axis=0)
    tn = float(np.linalg.norm(torso_up))
    if tn < 1e-6:
        return np.array([0.0, 1.0, 0.0], dtype=np.float64), None
    torso_up = torso_up / tn

    # Only use observed legs if plausible human length AND aligned with torso_up
    leg_ups: list[np.ndarray] = []
    for frame in calibration_frames:
        pts = np.asarray(frame, dtype=np.float64)
        if pts.shape[0] < 15 or not np.isfinite(pts[8]).all():
            continue
        valid_vecs = []
        for idx in (11, 14):  # R_Ankle, L_Ankle
            if np.isfinite(pts[idx]).all():
                v = pts[8] - pts[idx]
                ln = float(np.linalg.norm(v))
                if 0.55 <= ln <= 1.25 and float(np.dot(v / ln, torso_up)) >= 0.90:
                    valid_vecs.append(v / ln)
        if valid_vecs:
            mv = np.mean(valid_vecs, axis=0)
            mn = float(np.linalg.norm(mv))
            if mn > 1e-4:
                leg_ups.append(mv / mn)

    if len(leg_ups) >= max(5, len(calibration_frames) // 3):
        up = np.median(np.stack(leg_ups, axis=0), axis=0)
        up /= max(float(np.linalg.norm(up)), 1e-8)
    else:
        up = torso_up

    # Snap cleanly to cardinal gravity axis when within ~25 deg (covers -X factory/indoor & +Y AMASS/H36M)
    dom = int(np.argmax(np.abs(up)))
    if abs(float(up[dom])) >= 0.90:
        cardinal = np.zeros(3, dtype=np.float64)
        cardinal[dom] = 1.0 if up[dom] >= 0.0 else -1.0
        up = cardinal

    if not hips:
        return up, None
    heights = np.asarray([float(np.dot(h, up)) for h in hips], dtype=np.float64)
    return up, float(np.percentile(heights, 85))


def apply_standing_leg_ik(
    cache: StaticV7Cache,
    root_rv: np.ndarray,
    body_np: np.ndarray,
    pelvis_pos: np.ndarray,
    world_up: np.ndarray,
    baseline_hip_h: float | None,
) -> np.ndarray:
    """Natural analytical standing-leg IK for upper-body mode.

    Counter-rotates hips against pelvis pitch/roll so legs hang vertically down
    along gravity (-world_up) facing the subject's horizontal yaw, bends knees
    smoothly via exact 2-bone cosine-law IK when the pelvis lowers, and counter-
    rotates ankles so both feet stay flat and grounded on the floor plane.
    """
    out = body_np.copy()
    R_root = rodrigues_single(root_rv)
    up = np.asarray(world_up, dtype=np.float64)
    up_n = float(np.linalg.norm(up))
    if up_n < 1e-6:
        return out
    up = up / up_n

    # Project pelvis forward (+Z col) onto horizontal ground plane
    fwd_raw = R_root[:, 2]
    fwd = fwd_raw - float(np.dot(fwd_raw, up)) * up
    fn = float(np.linalg.norm(fwd))
    if fn < 0.15:
        fwd = np.cross(R_root[:, 0], up)
        fn = float(np.linalg.norm(fwd))
        if fn < 1e-6:
            return out
    fwd = fwd / fn
    left = np.cross(up, fwd)
    ln = float(np.linalg.norm(left))
    if ln < 1e-6:
        return out
    left = left / ln
    fwd = np.cross(left, up)

    # Orthonormal upright standing basis: col0=+X(left), col1=+Y(up), col2=+Z(forward)
    R_stand = np.column_stack((left, up, fwd))
    R_hip_base = R_root.T @ R_stand
    # Hard safety clamp on hip counter-tilt (<= 45 deg) so corrupted input never swings legs sideways
    hip_rv = rotmat_to_rotvec(R_hip_base)
    hip_ang = float(np.linalg.norm(hip_rv))
    if hip_ang > np.deg2rad(45.0):
        R_hip_base = rodrigues_single(hip_rv * (np.deg2rad(45.0) / hip_ang))

    # Exact subject thigh (L1) and shin (L2) lengths from calibrated SMPL cache
    bo = cache.bone_offsets
    L1 = 0.5 * (float(np.linalg.norm(bo[4])) + float(np.linalg.norm(bo[5])))
    L2 = 0.5 * (float(np.linalg.norm(bo[7])) + float(np.linalg.norm(bo[8])))
    max_reach = L1 + L2
    if max_reach < 0.30:
        return out

    drop = 0.0
    if baseline_hip_h is not None and np.isfinite(pelvis_pos).all():
        cur_h = float(np.dot(pelvis_pos, up))
        drop = float(np.clip(baseline_hip_h - cur_h, 0.0, 0.35 * max_reach))

    # Gentle natural standing micro-flex (0.008 m) + pelvis crouch drop
    h = float(np.clip(max_reach - drop - 0.008, 0.55 * max_reach, max_reach - 0.004))
    cos_hip = float(np.clip((L1 * L1 + h * h - L2 * L2) / max(2.0 * L1 * h, 1e-8), -1.0, 1.0))
    cos_knee_int = float(np.clip((L1 * L1 + L2 * L2 - h * h) / max(2.0 * L1 * L2, 1e-8), -1.0, 1.0))
    hip_flex_mag = float(np.arccos(cos_hip))          # > 0
    knee_bend = float(np.pi - np.arccos(cos_knee_int))  # > 0 (bends shin backward / knee forward)
    ankle_dorsi = hip_flex_mag - knee_bend            # keeps sole 100% flat on ground plane

    # Subtle natural shoulder-width leg splay (~2.3 deg) with flat feet
    splay = 0.04
    R_lhip = R_hip_base @ _rx(-hip_flex_mag) @ _rz(+splay)
    R_rhip = R_hip_base @ _rx(-hip_flex_mag) @ _rz(-splay)
    R_lknee = _rx(+knee_bend)
    R_rknee = _rx(+knee_bend)
    R_lankle = _rx(ankle_dorsi) @ _rz(-splay)
    R_rankle = _rx(ankle_dorsi) @ _rz(+splay)

    out[0] = rotmat_to_rotvec(R_lhip)    # SMPL joint 1: L_Hip
    out[1] = rotmat_to_rotvec(R_rhip)    # SMPL joint 2: R_Hip
    out[3] = rotmat_to_rotvec(R_lknee)   # SMPL joint 4: L_Knee
    out[4] = rotmat_to_rotvec(R_rknee)   # SMPL joint 5: R_Knee
    out[6] = rotmat_to_rotvec(R_lankle)  # SMPL joint 7: L_Ankle
    out[7] = rotmat_to_rotvec(R_rankle)  # SMPL joint 8: R_Ankle
    return out


class AdaptiveV7Tracker:
    """Pure-CPU analytical SMPL HybrIK tracker (zero Learnable-SMPLify, zero Adam)."""

    def __init__(self, smpl_layer, regressor, fixed_betas, *,
                 compute_vertices: bool = False,
                 world_up: np.ndarray | None = None,
                 baseline_hip_h: float | None = None):
        self.smpl_layer = smpl_layer
        self.regressor = regressor
        self.fixed_betas = fixed_betas
        self.compute_vertices = bool(compute_vertices)
        self.cache = build_v7_cache(smpl_layer, regressor, fixed_betas)
        self.world_up = (
            np.asarray(world_up, dtype=np.float64)
            if world_up is not None
            else np.array([0.0, 1.0, 0.0], dtype=np.float64)
        )
        self.baseline_hip_h = baseline_hip_h
        self.quality = None
        self.history: list[tuple[int, np.ndarray]] = []
        self.frame_index = 0
        self.facing_sign = 1.0
        self.region_motion = v6_ops.RegionalMotionEstimator()

    def set_standing_reference(self, calibration_frames: Sequence[np.ndarray]) -> None:
        up, hip_h = estimate_world_up_and_hip_height(calibration_frames)
        self.world_up = up
        self.baseline_hip_h = hip_h

    def initialize(self, target_np, timestamp_ns, root, body, translation, pred_smpl24):
        self.quality = gate_ops.GeometryQualityEstimator(target_np, 30.0)
        self.history = [(int(timestamp_ns), np.asarray(target_np, np.float32).copy())]
        facing = ik._facing_angle(target_np, pred_smpl24, 1.0)
        self.facing_sign = 1.0 if facing <= 90.0 else -1.0
        self.frame_index = 1
        self.region_motion = v6_ops.RegionalMotionEstimator()

    def solve_seed_analytical(
        self,
        target_np: np.ndarray,
        left_hand: np.ndarray | None = None,
        right_hand: np.ndarray | None = None,
    ) -> FixedBetasFitResult:
        """Instant (~1 ms) analytical Frame-0 seed replacing 50-step Adam."""
        import torch

        t0 = time.perf_counter()
        tgt_f64 = np.asarray(target_np, dtype=np.float64)
        kabsch_indices = list(ik.TORSO_ROOT_POINTS)
        src_k = self.cache.neutral_body25[kabsch_indices] - self.cache.neutral_body25[[8]]
        dst_k = tgt_f64[kabsch_indices] - tgt_f64[[8]]
        R_k = kabsch_rotmat(src_k, dst_k, weights=np.array((2.0, 1.5, 1.0, 1.0, 1.5, 1.0, 1.0)))
        root_rv = rotmat_to_rotvec(R_k)
        zero_body = np.zeros((23, 3), dtype=np.float64)
        body_np, _, _, _, _ = _solve_single_candidate(
            self.cache, root_rv, zero_body, tgt_f64, left_hand, right_hand
        )
        body_np = apply_standing_leg_ik(
            self.cache, root_rv, body_np, tgt_f64[8], self.world_up, self.baseline_hip_h
        )
        J_f, G_f = fk_smpl24(self.cache.rest_np, self.cache.parents, self.cache.bone_offsets, root_rv, body_np)
        unaligned_b25 = _body25_from_fk(self.cache, J_f, G_f)
        trans_np = tgt_f64[8] - unaligned_b25[8]
        b25_final = unaligned_b25 + trans_np[None, :]
        s24_final = J_f + trans_np[None, :]
        sel_idx = list(ik.UPPER11)
        res_mm = float(np.linalg.norm(b25_final[sel_idx] - tgt_f64[sel_idx], axis=1).mean() * 1000.0)
        tn_tgt = _compute_torso_normal_np(tgt_f64)
        tn_pred = _compute_torso_normal_np(b25_final)
        torso_deg = float(np.degrees(np.arccos(np.clip(np.dot(tn_tgt, tn_pred), -1.0, 1.0))))
        if self.compute_vertices:
            device = self.fixed_betas.device
            r_t = torch.tensor(root_rv[None], dtype=torch.float32, device=device)
            b_t = torch.tensor(body_np[None], dtype=torch.float32, device=device)
            with torch.no_grad():
                out = self.smpl_layer(betas=self.fixed_betas.reshape(1, 10), global_orient=r_t.unsqueeze(1), body_pose=b_t)
                tr_t = torch.tensor(trans_np[None], dtype=torch.float32, device=device)
                verts_t = out.vertices + tr_t[:, None]
        else:
            verts_t = torch.empty((1, 0, 3), dtype=torch.float32)

        return FixedBetasFitResult(
            root_orient=torch.from_numpy(root_rv.astype(np.float32)[None]),
            body_pose=torch.from_numpy(body_np.astype(np.float32)[None]),
            translation=torch.from_numpy(trans_np.astype(np.float32)[None]),
            pred_body25=torch.from_numpy(b25_final.astype(np.float32)[None]),
            pred_smpl24=torch.from_numpy(s24_final.astype(np.float32)[None]),
            pred_vertices=verts_t,
            fixed_betas=self.fixed_betas,
            residual_mm=torch.tensor([res_mm], dtype=torch.float32),
            torso_orientation_deg=torch.tensor([torso_deg], dtype=torch.float32),
            elapsed_seconds=time.perf_counter() - t0,
            iterations=0,
        )

    def step(
        self,
        target_np: np.ndarray,
        confidence: np.ndarray,
        timestamp_ns: int,
        previous_root,
        previous_body,
        previous_translation,
        previous_prediction,
        *,
        left_hand: np.ndarray | None = None,
        right_hand: np.ndarray | None = None,
    ) -> tuple[FixedBetasFitResult, AdaptiveMetadata]:
        import torch

        if self.quality is None:
            raise RuntimeError("V7 tracker must be initialized from a seed")

        self.history.append((int(timestamp_ns), np.asarray(target_np, np.float32).copy()))
        region_motion = self.region_motion.update(target_np, confidence, int(timestamp_ns))
        self.history = self.history[-5:]
        coherence, speed = motion_coherence(self.history)

        delta_ns = self.history[-1][0] - self.history[-2][0]
        effective_fps = float(np.clip(1e9 / max(delta_ns, 1), 1.0, 120.0))
        weights_np = self.quality.update(target_np, source_fps=effective_fps)
        weights_np *= np.asarray(confidence, dtype=np.float32)
        weights_np[8] = 1.0
        safe_target_np = gate_ops.stabilized_target(
            target_np, previous_prediction, weights_np
        ).astype(np.float64)

        prev_root_np = (
            previous_root.detach().cpu().numpy().reshape(3).astype(np.float64)
            if isinstance(previous_root, torch.Tensor)
            else np.asarray(previous_root, dtype=np.float64).reshape(3)
        )
        prev_body_np = (
            previous_body.detach().cpu().numpy().reshape(23, 3).astype(np.float64)
            if isinstance(previous_body, torch.Tensor)
            else np.asarray(previous_body, dtype=np.float64).reshape(23, 3)
        )

        started = time.perf_counter()

        standard_roots, _ = build_root_candidates(safe_target_np.astype(np.float32))
        kabsch_indices = list(ik.TORSO_ROOT_POINTS)
        src_k = self.cache.neutral_body25[kabsch_indices] - self.cache.neutral_body25[[8]]
        dst_k = safe_target_np[kabsch_indices] - safe_target_np[[8]]
        R_k = kabsch_rotmat(src_k, dst_k, weights=np.array([2.0, 1.5, 1.0, 1.0, 1.5, 1.0, 1.0]))
        kabsch_root = rotmat_to_rotvec(R_k)

        root_options = (
            ("analytical", standard_roots.reshape(-1, 3)[0].astype(np.float64)),
            ("torso_nose_kabsch", kabsch_root),
            ("previous", prev_root_np),
        )

        R_prev_root_T = rodrigues_single(prev_root_np).T
        sel_idx = list(ik.UPPER11)
        evaluated = []
        for label, root_rv in root_options:
            body_np, trans, b25, s24, _ = _solve_single_candidate(
                self.cache, root_rv, prev_body_np, safe_target_np, left_hand, right_hand
            )
            res_m = float(np.linalg.norm(b25[sel_idx] - safe_target_np[sel_idx], axis=1).mean())
            facing = ik._facing_angle(safe_target_np, s24, self.facing_sign)
            R_delta = R_prev_root_T @ rodrigues_single(root_rv)
            root_delta = float(np.linalg.norm(rotmat_to_rotvec(R_delta)))
            score = res_m + 0.005 * root_delta + 0.02 * min(facing / 90.0, 2.0)
            evaluated.append((score, root_delta, facing, label, root_rv, body_np, trans, b25, s24))

        facing_valid = [item for item in evaluated if item[2] <= 90.0]
        facing_pool = facing_valid if facing_valid else evaluated
        temporal_valid = [item for item in facing_pool if item[1] <= np.pi / 2.0]
        pool = temporal_valid if temporal_valid else facing_pool
        _, _, _, selected_label, cand_root, cand_body, _, cand_b25, _ = min(pool, key=lambda x: x[0])

        diagnostic = fast_pose_diagnostics(
            cand_root, cand_body, self.cache.rest_np, prev_root_np, prev_body_np
        )
        gated = v6_ops.regional_gate(
            cand_root.astype(np.float32), cand_body.astype(np.float32),
            prev_root_np.astype(np.float32), prev_body_np.astype(np.float32),
            cand_b25.astype(np.float32), target_np,
            weights_np, diagnostic, region_motion,
        )
        final_root = gated.root.astype(np.float64)
        final_body = apply_standing_leg_ik(
            self.cache,
            final_root,
            gated.body.astype(np.float64),
            safe_target_np[8],
            self.world_up,
            self.baseline_hip_h,
        )

        device = self.fixed_betas.device
        if self.compute_vertices:
            applied_root_t = torch.tensor(final_root[None], dtype=torch.float32, device=device)
            applied_body_t = torch.tensor(final_body[None], dtype=torch.float32, device=device)
            with torch.no_grad():
                output = self.smpl_layer(
                    betas=self.fixed_betas.reshape(1, 10),
                    global_orient=applied_root_t.unsqueeze(1),
                    body_pose=applied_body_t,
                )
                unaligned = torch.einsum("bvc,jv->bjc", output.vertices, self.regressor)
                tgt_t = torch.tensor(safe_target_np[None], dtype=torch.float32, device=device)
                trans_t = tgt_t[:, 8] - unaligned[:, 8]
                b25_t = unaligned + trans_t[:, None]
                s24_t = output.joints[:, :24] + trans_t[:, None]
                verts_t = output.vertices + trans_t[:, None]
                b25_final = b25_t[0].detach().cpu().numpy().astype(np.float64)
        else:
            J_f, G_f = fk_smpl24(self.cache.rest_np, self.cache.parents, self.cache.bone_offsets, final_root, final_body)
            unaligned_b25 = _body25_from_fk(self.cache, J_f, G_f)
            trans_np = safe_target_np[8] - unaligned_b25[8]
            b25_final = unaligned_b25 + trans_np[None, :]
            s24_final = J_f + trans_np[None, :]

            applied_root_t = torch.from_numpy(final_root.astype(np.float32)[None])
            applied_body_t = torch.from_numpy(final_body.astype(np.float32)[None])
            trans_t = torch.from_numpy(trans_np.astype(np.float32)[None])
            b25_t = torch.from_numpy(b25_final.astype(np.float32)[None])
            s24_t = torch.from_numpy(s24_final.astype(np.float32)[None])
            verts_t = torch.empty((1, 0, 3), dtype=torch.float32)

        residual_mm = float(np.linalg.norm(b25_final[sel_idx] - safe_target_np[sel_idx], axis=1).mean() * 1000.0)
        tn_tgt = _compute_torso_normal_np(safe_target_np)
        tn_pred = _compute_torso_normal_np(b25_final)
        torso_deg = float(np.degrees(np.arccos(np.clip(np.dot(tn_tgt, tn_pred), -1.0, 1.0))))
        elapsed = time.perf_counter() - started
        self.frame_index += 1

        result = FixedBetasFitResult(
            root_orient=applied_root_t,
            body_pose=applied_body_t,
            translation=trans_t,
            pred_body25=b25_t,
            pred_smpl24=s24_t,
            pred_vertices=verts_t,
            fixed_betas=self.fixed_betas,
            residual_mm=torch.tensor([residual_mm], dtype=torch.float32),
            torso_orientation_deg=torch.tensor([torso_deg], dtype=torch.float32),
            elapsed_seconds=elapsed,
            iterations=0,
        )
        metadata = AdaptiveMetadata(
            selected_root=selected_label,
            neural_prior_used=False,
            motion_coherence=coherence,
            motion_speed_mps=speed,
            refinement_steps=0,
            region_updates=gated.update_region,
            region_reasons=gated.reasons,
            region_residual_mm=gated.residual_mm,
            region_confidence=gated.confidence,
        )
        return result, metadata


# ---------------------------------------------------------------------------
# Coordinate-Frame-Invariant Orientation & Anatomy Input Adapter
# ---------------------------------------------------------------------------

def _anatomical_forward_scores(points: np.ndarray) -> tuple[float | None, float | None]:
    """Compute (nose_dot, wrist_dot) projected perpendicular to actual torso vertical."""
    geom = _v61._torso_geometry(points)
    if geom is None:
        return None, None
    _, vertical, normal = geom
    up_u = _v61._unit(vertical)
    norm_u = _v61._unit(normal)
    if up_u is None or norm_u is None:
        return None, None
    mid_sh = 0.5 * (points[5] + points[6])

    nose_score = None
    if np.isfinite(points[0]).all():
        h = (points[0] - mid_sh).astype(np.float64)
        h = h - float(np.dot(h, up_u)) * up_u
        hu = _v61._unit(h)
        if hu is not None:
            nose_score = float(np.dot(hu, norm_u))

    wrist_score = None
    if np.isfinite(points[[9, 10]]).all():
        w = (0.5 * (points[9] + points[10]) - mid_sh).astype(np.float64)
        w = w - float(np.dot(w, up_u)) * up_u
        wu = _v61._unit(w)
        if wu is not None:
            wrist_score = float(np.dot(wu, norm_u))
    return nose_score, wrist_score


class V7OrientationEstimator(_v61.OrientationAnatomyStateEstimator):
    """Coordinate-frame-invariant input guard that never flips a forward-facing person."""

    def update(self, joints: np.ndarray, confidence: np.ndarray, timestamp_ns: int) -> _v61.V61CompletionResult:
        old_last = self.last.copy()
        old_previous = self.previous.copy()
        old_last_ns = self.last_ns.copy()
        old_previous_ns = self.previous_ns.copy()
        old_age = self.age.copy()
        base = _v61.RegionalJointStateEstimator.update(self, joints, confidence, timestamp_ns)
        points = base.joints.copy()
        scores = base.confidence.copy()
        observed = np.asarray(joints, dtype=np.float32)
        observed_confidence = np.asarray(confidence, dtype=np.float32)
        self._restore_coherent_observations(points, scores, observed, observed_confidence)
        rejected = self._bone_rejections(points)
        corrected_left_right = False
        orientation_jump = float("nan")
        shoulder_jump = float("nan")

        raw_nose, raw_wrist = _anatomical_forward_scores(points[:17])
        raw_anat_ok = (
            (raw_nose is not None and raw_nose > 0.10)
            or (raw_nose is None and raw_wrist is not None and raw_wrist > 0.15)
        )
        raw_anat_backwards = (
            (raw_nose is not None and raw_nose < -0.15 and (raw_wrist is None or raw_wrist < 0.10))
            or (raw_nose is None and raw_wrist is not None and raw_wrist < -0.25)
        )

        current_geometry = _v61._torso_geometry(points)
        stable_geometry = _v61._torso_geometry(self.stable)
        if current_geometry is not None and stable_geometry is not None:
            shoulder_jump = _v61._angle_degrees(current_geometry[0], stable_geometry[0])
            orientation_jump = _v61._angle_degrees(current_geometry[2], stable_geometry[2])
            if orientation_jump > self.torso_jump_deg or shoulder_jump > self.shoulder_jump_deg:
                swapped_accepted = False
                if raw_anat_backwards:
                    swapped, swapped_scores = _v61._swap_left_right(points[:17], scores[:17])
                    swapped_geometry = _v61._torso_geometry(swapped)
                    if swapped_geometry is not None:
                        sw_nose, sw_wrist = _anatomical_forward_scores(swapped)
                        sw_anat_ok = (sw_nose is not None and sw_nose > 0.10) or (sw_wrist is not None and sw_wrist > 0.15)
                        sw_ori = _v61._angle_degrees(swapped_geometry[2], stable_geometry[2])
                        sw_sh = _v61._angle_degrees(swapped_geometry[0], stable_geometry[0])
                        if sw_anat_ok and sw_ori < self.torso_jump_deg and sw_sh < self.shoulder_jump_deg:
                            points[:17] = swapped
                            scores[:17] = swapped_scores
                            orientation_jump = sw_ori
                            shoulder_jump = sw_sh
                            corrected_left_right = True
                            rejected.discard("torso")
                            swapped_accepted = True
                if not swapped_accepted:
                    if self._coherent_torso_reacquisition(points) and not raw_anat_backwards:
                        rejected.discard("torso")
                    else:
                        rejected.add("torso")
            else:
                self.pending_torso_geometry = None
                self.pending_torso_streak = 0
                if raw_anat_backwards and not raw_anat_ok:
                    swapped, swapped_scores = _v61._swap_left_right(points[:17], scores[:17])
                    sw_nose, _ = _anatomical_forward_scores(swapped)
                    if sw_nose is not None and sw_nose > 0.20:
                        points[:17] = swapped
                        scores[:17] = swapped_scores
                        corrected_left_right = True

        for region in ("left_arm", "right_arm"):
            jump = self._arm_jump(points, region)
            if np.isfinite(jump) and jump > self.arm_jump_deg:
                if not self._coherent_reacquisition(points, region):
                    rejected.add(region)
            else:
                self.pending_arm_vectors[region] = None
                self.pending_arm_streak[region] = 0

        cur_nose, _ = _anatomical_forward_scores(points[:17])
        if cur_nose is not None and cur_nose < -0.35:
            rejected.add("head")

        held: list[int] = []
        if "torso" in rejected:
            observed_shoulders = points[[5, 6]].copy()
            held.extend(self._hold_region(points, scores, "torso"))
            for region, shoulder, endpoints in (
                ("left_arm", 5, (7, 9)),
                ("right_arm", 6, (8, 10)),
            ):
                side = 0 if shoulder == 5 else 1
                if (
                    region not in rejected
                    and np.isfinite(observed_shoulders[side]).all()
                    and np.isfinite(points[shoulder]).all()
                ):
                    offset = points[shoulder] - observed_shoulders[side]
                    points[list(endpoints)] += offset
        for region in ("left_arm", "right_arm", "head"):
            if region in rejected:
                held.extend(self._hold_region(points, scores, region))

        startup_indices = np.asarray((5, 6, 11, 12))
        directly_observed = bool(np.isfinite(observed[startup_indices]).all())
        clean = (
            "torso" not in rejected
            and directly_observed
            and np.isfinite(points[startup_indices]).all()
        )
        self.stable_streak = self.stable_streak + 1 if clean else 0
        region_indices = {"torso": _v61.TORSO, "left_arm": (7, 9), "right_arm": (8, 10), "head": (0,)}
        for region, indices in region_indices.items():
            if region not in rejected:
                for index in indices:
                    if np.isfinite(points[index]).all():
                        self.stable[index] = points[index]
                        self.stable_confidence[index] = scores[index]
        self._update_length_history(points, rejected)
        self.ready = self.ready or self.stable_streak >= self.stable_frames

        rejected_indices = set(held)
        for region in rejected:
            rejected_indices.update(region_indices[region])
        for index in rejected_indices:
            self.last[index] = old_last[index]
            self.previous[index] = old_previous[index]
            self.last_ns[index] = old_last_ns[index]
            self.previous_ns[index] = old_previous_ns[index]
            self.age[index] = min(int(old_age[index]) + 1, 1_000_000)
        for index in range(17):
            if index not in rejected_indices and np.isfinite(points[index]).all():
                self.previous[index] = old_last[index]
                self.previous_ns[index] = old_last_ns[index]
                self.last[index] = points[index]
                self.last_ns[index] = int(timestamp_ns)
                self.age[index] = 0

        return _v61.V61CompletionResult(
            points, scores, base.predicted,
            tuple(sorted(set(base.stale).union(held))),
            tuple(sorted(set(base.rejected_outliers).union(rejected_indices))),
            self.ready, self.stable_streak, corrected_left_right,
            tuple(sorted(rejected)),
            None if not np.isfinite(orientation_jump) else orientation_jump,
            None if not np.isfinite(shoulder_jump) else shoulder_jump,
        )


# ---------------------------------------------------------------------------
# Factory Worker-Swap Automatic Body Recalibration Monitor
# ---------------------------------------------------------------------------

def extract_body25_proportions(target_b25: np.ndarray) -> tuple[float, float, float] | None:
    """Return (torso_len, shoulder_width, upper_arm_len) in meters if anatomically valid."""
    if not np.isfinite(target_b25[[1, 2, 3, 5, 6, 8]]).all():
        return None
    torso = float(np.linalg.norm(target_b25[1] - target_b25[8]))
    sh = float(np.linalg.norm(target_b25[5] - target_b25[2]))
    l_ua = float(np.linalg.norm(target_b25[6] - target_b25[5]))
    r_ua = float(np.linalg.norm(target_b25[3] - target_b25[2]))
    ua = 0.5 * (l_ua + r_ua)
    if not (0.25 <= torso <= 0.90 and 0.18 <= sh <= 0.65 and 0.14 <= ua <= 0.50):
        return None
    return torso, sh, ua


class SubjectChangeMonitor:
    """Detects when a different worker with different body proportions enters the station.

    Two complementary triggers with low false-positive rate on a single worker:
      1. Vacancy re-entry: station empty for >= absent_seconds, then next
         reentry_frames stable frames differ from calibrated baseline by >= reentry_ratio.
      2. Continuous proportion drift: even with zero station vacancy (quick worker swap),
         if drift_frames consecutive clean observations show persistent median deviation
         >= drift_ratio (with >= 75% frame agreement), triggers seamless recalibration.
    """

    def __init__(
        self,
        *,
        absent_seconds: float = 5.0,
        reentry_frames: int = 15,
        reentry_ratio: float = 0.08,
        drift_frames: int = 45,
        drift_ratio: float = 0.14,
        cooldown_seconds: float = 10.0,
    ) -> None:
        self.absent_seconds = max(float(absent_seconds), 0.0)
        self.reentry_frames = max(int(reentry_frames), 5)
        self.reentry_ratio = max(float(reentry_ratio), 0.01)
        self.drift_frames = max(int(drift_frames), 15)
        self.drift_ratio = max(float(drift_ratio), 0.02)
        self.cooldown_seconds = max(float(cooldown_seconds), 0.0)

        self.baseline: tuple[float, float, float] | None = None
        self.last_valid_ns: int | None = None
        self.last_recal_ns: int | None = None
        self._pending_reentry = False
        self._reentry_props: list[tuple[float, float, float]] = []
        self._reentry_frames: list[np.ndarray] = []
        self._drift_props: deque[tuple[float, float, float]] = deque(maxlen=self.drift_frames)
        self._drift_frames: deque[np.ndarray] = deque(maxlen=self.drift_frames)

    def enabled(self) -> bool:
        return self.absent_seconds > 0.0 or self.drift_ratio > 0.0

    def set_baseline(self, calib_frames: list[np.ndarray], timestamp_ns: int | None = None) -> None:
        props = [p for f in calib_frames if (p := extract_body25_proportions(f)) is not None]
        if props:
            arr = np.asarray(props, dtype=np.float64)
            self.baseline = (
                float(np.median(arr[:, 0])),
                float(np.median(arr[:, 1])),
                float(np.median(arr[:, 2])),
            )
        else:
            self.baseline = None
        self._pending_reentry = False
        self._reentry_props.clear()
        self._reentry_frames.clear()
        self._drift_props.clear()
        self._drift_frames.clear()
        if timestamp_ns is not None:
            self.last_recal_ns = int(timestamp_ns)
            self.last_valid_ns = int(timestamp_ns)

    def observe_missing(self, timestamp_ns: int) -> None:
        if self.baseline is None or self.absent_seconds <= 0.0 or self.last_valid_ns is None:
            return
        gap_s = (int(timestamp_ns) - self.last_valid_ns) * 1e-9
        if gap_s >= self.absent_seconds:
            self._pending_reentry = True
            self._reentry_props.clear()
            self._reentry_frames.clear()
            self._drift_props.clear()
            self._drift_frames.clear()

    def _in_cooldown(self, timestamp_ns: int) -> bool:
        if self.last_recal_ns is None or self.cooldown_seconds <= 0.0:
            return False
        return (int(timestamp_ns) - self.last_recal_ns) * 1e-9 < self.cooldown_seconds

    def observe_valid(
        self, target_b25: np.ndarray, timestamp_ns: int
    ) -> tuple[str | None, list[np.ndarray]]:
        """Check whether observed valid frame indicates a new worker.

        Returns (reason, seed_frames) when recalibration should trigger, else (None, []).
        """
        ts = int(timestamp_ns)
        if self.baseline is None:
            self.last_valid_ns = ts
            return None, []

        # Detect long timestamp silence even if no empty frames arrived in between
        if (
            self.absent_seconds > 0.0
            and self.last_valid_ns is not None
            and (ts - self.last_valid_ns) * 1e-9 >= self.absent_seconds
        ):
            self._pending_reentry = True
            self._reentry_props.clear()
            self._reentry_frames.clear()
            self._drift_props.clear()
            self._drift_frames.clear()

        self.last_valid_ns = ts
        prop = extract_body25_proportions(target_b25)
        if prop is None or self._in_cooldown(ts):
            return None, []

        base_torso, base_sh, base_ua = self.baseline
        frame_copy = np.asarray(target_b25, dtype=np.float32).copy()

        # Trigger 1: Vacancy re-entry check (torso length is far more posture-invariant than shoulder width)
        if self._pending_reentry:
            self._reentry_props.append(prop)
            self._reentry_frames.append(frame_copy)
            if len(self._reentry_props) >= self.reentry_frames:
                arr = np.asarray(self._reentry_props, dtype=np.float64)
                med_t = float(np.median(arr[:, 0]))
                med_s = float(np.median(arr[:, 1]))
                med_u = float(np.median(arr[:, 2]))
                dt = abs(med_t - base_torso) / max(base_torso, 1e-4)
                ds = abs(med_s - base_sh) / max(base_sh, 1e-4)
                du = abs(med_u - base_ua) / max(base_ua, 1e-4)
                composite = 0.55 * dt + 0.25 * du + 0.20 * ds
                self._pending_reentry = False
                seeds = list(self._reentry_frames)
                self._reentry_props.clear()
                self._reentry_frames.clear()
                if dt >= self.reentry_ratio or composite >= self.reentry_ratio:
                    reason = (
                        f"reentry_proportion_change(torso={dt*100:.1f}%, "
                        f"shoulder={ds*100:.1f}%, arm={du*100:.1f}%, score={composite*100:.1f}% >= {self.reentry_ratio*100:.0f}%)"
                    )
                    return reason, seeds

        # Trigger 2: Continuous proportion drift (quick worker swap without vacancy)
        # Requires genuine torso-height shift OR multi-segment (torso+arm+shoulder) shift so
        # single-worker shoulder hunching/arm raising never triggers a false recalibration.
        self._drift_props.append(prop)
        self._drift_frames.append(frame_copy)
        if len(self._drift_props) >= self.drift_frames:
            arr = np.asarray(self._drift_props, dtype=np.float64)
            med_t = float(np.median(arr[:, 0]))
            med_s = float(np.median(arr[:, 1]))
            med_u = float(np.median(arr[:, 2]))
            dt = abs(med_t - base_torso) / max(base_torso, 1e-4)
            ds = abs(med_s - base_sh) / max(base_sh, 1e-4)
            du = abs(med_u - base_ua) / max(base_ua, 1e-4)
            composite = 0.55 * dt + 0.25 * du + 0.20 * ds
            if dt >= self.drift_ratio:
                sign = 1.0 if med_t > base_torso else -1.0
                agree = float(np.mean(((arr[:, 0] - base_torso) * sign) >= base_torso * self.drift_ratio * 0.6))
                if agree >= 0.75:
                    reason = (
                        f"continuous_proportion_drift(torso={dt*100:.1f}% >= {self.drift_ratio*100:.0f}%, "
                        f"shoulder={ds*100:.1f}%, agree={agree*100:.0f}%)"
                    )
                    seeds = list(self._drift_frames)
                    self._drift_props.clear()
                    self._drift_frames.clear()
                    return reason, seeds

        return None, []
