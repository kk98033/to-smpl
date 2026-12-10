"""Fixed Betas + Kinematically Constrained Soft Target Fitting.

This module implements Direction 3 of the 0818 meeting roadmap:
1. Estimate or calibrate a subject's 10-D SMPL shape (`betas`) from initial
   reliable frames and lock/freeze `betas` permanently.
2. Optimize per-frame 66-D rotations (`pose[0:66]`) with:
   - Fixed bone length constraints (via frozen `betas`).
   - Weighted Soft Joint Target loss (prioritizing endpoint accuracy on wrists and ankles).
   - Torso normal / orientation constraint (preventing front/back flips).
   - Pose prior and temporal smoothness regularization.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Sequence

import numpy as np
import torch
import torch.nn as nn
from scipy.spatial.transform import Rotation


@dataclass(frozen=True)
class FixedBetasFitResult:
    root_orient: torch.Tensor       # (B, 3)
    body_pose: torch.Tensor         # (B, 69) or (B, 23, 3)
    translation: torch.Tensor       # (B, 3)
    pred_body25: torch.Tensor       # (B, 25, 3)
    pred_smpl24: torch.Tensor       # (B, 24, 3), native SMPL kinematic joints
    pred_vertices: torch.Tensor      # (B, 6890, 3), fitted SMPL surface
    fixed_betas: torch.Tensor       # (10,) or (B, 10)
    residual_mm: torch.Tensor       # (B,) selected weighted MPJPE in mm
    torso_orientation_deg: torch.Tensor # (B,) torso error in deg
    elapsed_seconds: float
    iterations: int


def compute_torso_normal(joints_3d: torch.Tensor) -> torch.Tensor:
    """Compute normalized torso normal vector from 3D joints.

    Normal = normalize((left_shoulder - right_shoulder) x (neck/mid_shoulder - mid_hip)).
    Assumes standard Body25 indexing: R_Shoulder=2, L_Shoulder=5, MidHip/Pelvis=8 or (9,12)/2.
    """
    # joints_3d: (B, >=13, 3)
    r_shoulder = joints_3d[:, 2]
    l_shoulder = joints_3d[:, 5]
    if joints_3d.shape[1] > 8:
        mid_hip = joints_3d[:, 8]
    else:
        mid_hip = (joints_3d[:, 9] + joints_3d[:, 12]) * 0.5
    mid_shoulder = (r_shoulder + l_shoulder) * 0.5

    x_axis = l_shoulder - r_shoulder
    y_axis = mid_shoulder - mid_hip

    x_norm = torch.linalg.norm(x_axis, dim=-1, keepdim=True).clamp(min=1e-8)
    y_norm = torch.linalg.norm(y_axis, dim=-1, keepdim=True).clamp(min=1e-8)
    x_axis = x_axis / x_norm
    y_axis = y_axis / y_norm

    z_axis = torch.cross(x_axis, y_axis, dim=-1)
    z_norm = torch.linalg.norm(z_axis, dim=-1, keepdim=True).clamp(min=1e-8)
    return z_axis / z_norm


def estimate_fixed_betas(
    smpl_layer: nn.Module,
    body25_regressor: torch.Tensor,
    calibration_body25: torch.Tensor,
    init_root: torch.Tensor | None = None,
    *,
    iterations: int = 150,
    learning_rate: float = 0.03,
    joint_indices: Sequence[int] = tuple(range(15)),
    pose_prior_weight: float = 0.001,
    beta_prior_weight: float = 0.001,
    beta_limit: float = 3.0,
) -> torch.Tensor:
    """Estimate a single shared 10-D beta vector across calibration frames.

    Args:
        smpl_layer: SMPL model layer.
        body25_regressor: (25, V) vertex-to-joint regressor tensor.
        calibration_body25: (N, 25, 3) tensor of reliable calibration keypoints.
        init_root: (N, 3) initial root orientations. If None, uses analytical seed.
    Returns:
        fixed_betas: (10,) tensor of estimated subject body shape.
    """
    device = calibration_body25.device
    num_frames = calibration_body25.shape[0]
    if num_frames == 0:
        return torch.zeros(10, device=device)

    if init_root is None:
        from .frame0_initializer import analytical_root_seed
        root_np = analytical_root_seed(calibration_body25.detach().cpu().numpy())
        root = torch.tensor(root_np, dtype=torch.float32, device=device).requires_grad_(True)
    else:
        root = init_root.clone().detach().to(device).requires_grad_(True)

    body = torch.zeros((num_frames, 23 * 3), device=device, requires_grad=True)
    translation = torch.zeros((num_frames, 3), device=device, requires_grad=True)
    # A single shared beta vector across all calibration frames
    shared_betas = torch.zeros((1, 10), device=device, requires_grad=True)

    optimizer = torch.optim.Adam(
        [
            {"params": [shared_betas], "lr": learning_rate * 1.5},
            {"params": [root, body, translation], "lr": learning_rate},
        ]
    )
    selected = list(joint_indices)

    for _ in range(iterations):
        optimizer.zero_grad()
        betas_expanded = shared_betas.expand(num_frames, 10)
        smpl = smpl_layer(
            betas=betas_expanded,
            global_orient=root.unsqueeze(1),
            body_pose=body.view(num_frames, 23, 3),
        )
        pred = torch.einsum("bvc,jv->bjc", smpl.vertices, body25_regressor) + translation.unsqueeze(1)
        residual = pred[:, selected] - calibration_body25[:, selected]
        joint_loss = residual.square().sum(dim=-1).mean()
        pose_prior = body.square().mean()
        beta_prior = shared_betas.square().mean()
        loss = joint_loss + pose_prior_weight * pose_prior + beta_prior_weight * beta_prior
        loss.backward()
        optimizer.step()
        # Extreme shape coefficients usually mean that noisy/occluded joints
        # are being absorbed as body shape. Keep calibration in a useful range.
        if beta_limit > 0:
            with torch.no_grad():
                shared_betas.clamp_(-beta_limit, beta_limit)

    return shared_betas.squeeze(0).detach()


def estimate_fixed_betas_fast(
    smpl_layer: nn.Module,
    body25_regressor: torch.Tensor,
    calibration_body25: torch.Tensor,
    *,
    joint_indices: Sequence[int] = tuple(range(15)),
    beta_prior_weight: float = 0.001,
    beta_limit: float = 3.0,
) -> torch.Tensor:
    """Fast exact-basis 10-D SMPL beta calibration from observed bone lengths.

    Uses the exact linear SMPL rest-joint basis:
        J_rest(betas) = (J_reg @ v_template) + (J_reg @ shapedirs[:, :, :10]) @ betas
    Avoids running 150 iterations of 6,890-vertex LBS on 30 frames (~7 s on 1 CPU
    core), finishing in ~5-15 ms while staying inside the genuine SMPL shape space.
    """
    from scipy.optimize import least_squares

    device = calibration_body25.device
    if calibration_body25.shape[0] == 0:
        return torch.zeros(10, dtype=torch.float32, device=device)

    obs = calibration_body25.detach().cpu().numpy().astype(np.float64)
    selected = set(int(j) for j in joint_indices)

    # Exact Body25 rest-joint linear basis from SMPL_NEUTRAL.pkl + J_regressor_body25
    v_template = smpl_layer.v_template.detach().cpu().numpy().astype(np.float64)
    shapedirs = smpl_layer.shapedirs[:, :, :10].detach().cpu().numpy().astype(np.float64)
    reg = body25_regressor.detach().cpu().numpy().astype(np.float64)
    j0 = reg @ v_template                                    # (25, 3)
    dj = np.einsum("jv,vck->jck", reg, shapedirs)            # (25, 3, 10)

    # Candidate bone pairs (u, v, weight) in Body25 indexing
    candidate_bones = (
        (8, 1, 2.2),    # MidHip -> Neck (torso height)
        (1, 0, 0.8),    # Neck -> Nose (head height)
        (2, 5, 1.8),    # R_Shoulder -> L_Shoulder (shoulder breadth)
        (1, 2, 1.2),    # Neck -> R_Shoulder
        (1, 5, 1.2),    # Neck -> L_Shoulder
        (9, 2, 1.2),    # R_Hip -> R_Shoulder (right torso side)
        (12, 5, 1.2),   # L_Hip -> L_Shoulder (left torso side)
        (8, 2, 1.0),    # MidHip -> R_Shoulder (torso diagonal)
        (8, 5, 1.0),    # MidHip -> L_Shoulder (torso diagonal)
        (9, 12, 1.0),   # R_Hip -> L_Hip (pelvis width)
        (2, 3, 1.4),    # R_UpperArm
        (5, 6, 1.4),    # L_UpperArm
        (3, 4, 1.2),    # R_Forearm
        (6, 7, 1.2),    # L_Forearm
        (9, 10, 1.2),   # R_Thigh
        (12, 13, 1.2),  # L_Thigh
        (10, 11, 1.0),  # R_Shin
        (13, 14, 1.0),  # L_Shin
    )
    active_u: list[int] = []
    active_v: list[int] = []
    target_lens: list[float] = []
    sqrt_weights: list[float] = []
    for u, v, w in candidate_bones:
        if u not in selected or v not in selected:
            continue
        p_u = obs[:, u, :]
        p_v = obs[:, v, :]
        valid = np.isfinite(p_u).all(axis=1) & np.isfinite(p_v).all(axis=1)
        if not np.any(valid):
            continue
        dists = np.linalg.norm(p_u[valid] - p_v[valid], axis=1)
        dists = dists[(dists > 0.03) & (dists < 1.2)]
        if dists.size == 0:
            continue
        active_u.append(u)
        active_v.append(v)
        target_lens.append(float(np.median(dists)))
        sqrt_weights.append(float(np.sqrt(w)))

    if len(active_u) < 3:
        return torch.zeros(10, dtype=torch.float32, device=device)

    u_idx = np.asarray(active_u, dtype=np.int64)
    v_idx = np.asarray(active_v, dtype=np.int64)
    obs_len = np.asarray(target_lens, dtype=np.float64)
    sw = np.asarray(sqrt_weights, dtype=np.float64)
    # Precompute difference basis: (E, 3) and (E, 3, 10)
    d0 = j0[u_idx] - j0[v_idx]
    dd = dj[u_idx] - dj[v_idx]
    reg_s = float(np.sqrt(max(beta_prior_weight, 1e-6)))

    def residuals(b: np.ndarray) -> np.ndarray:
        seg = d0 + np.einsum("eck,k->ec", dd, b)
        pred_len = np.linalg.norm(seg, axis=1)
        return np.concatenate([(pred_len - obs_len) * sw, reg_s * b])

    lim = float(beta_limit) if beta_limit > 0 else 5.0
    res = least_squares(
        residuals,
        np.zeros(10, dtype=np.float64),
        bounds=(-lim, lim),
        max_nfev=60,
    )
    return torch.tensor(res.x.astype(np.float32), dtype=torch.float32, device=device)


def zero_pose_components_(body: torch.Tensor, pose_indices: Sequence[int]) -> None:
    """In-place lock selected SMPL body-pose joints to their forward/rest rotation."""
    with torch.no_grad():
        for pose_index in pose_indices:
            index = int(pose_index)
            if index < 0 or index >= 23:
                raise ValueError(f"body pose index must be within 0..22, got {index}")
            offset = index * 3
            body[:, offset:offset + 3].zero_()


def fit_fixed_betas_soft_target(
    smpl_layer: nn.Module,
    body25_regressor: torch.Tensor,
    target_body25: torch.Tensor,
    fixed_betas: torch.Tensor,
    init_root: torch.Tensor,
    *,
    init_body: torch.Tensor | None = None,
    init_translation: torch.Tensor | None = None,
    iterations: int = 100,
    learning_rate: float = 0.02,
    joint_indices: Sequence[int] = tuple(range(15)),
    endpoint_weight: float = 0.5,
    torso_normal_weight: float = 0.02,
    pose_prior_weight: float = 0.001,
    spine_stability_weight: float = 0.02,
    spine_pose_indices: Sequence[int] = (2, 5, 8),
    body_facing_weight: float = 0.0,
    temporal_smooth_weight: float = 0.01,
    prev_body_pose: torch.Tensor | None = None,
    use_huber: bool = False,
    huber_delta: float = 0.05,
    joint_weights: torch.Tensor | None = None,
    frozen_pose_indices: Sequence[int] = (),
    zero_pose_indices: Sequence[int] = (),
) -> FixedBetasFitResult:
    """Fit per-frame rotations with frozen betas and soft endpoint / torso constraints.

    Args:
        smpl_layer: SMPL model layer.
        body25_regressor: (25, V) vertex-to-joint regressor tensor.
        target_body25: (B, 25, 3) observation keypoints.
        fixed_betas: (10,) or (B, 10) frozen shape coefficients.
        init_root: (B, 3) initial root orientations.
    """
    device = target_body25.device
    batch_size = target_body25.shape[0]

    root = init_root.clone().detach().to(device).requires_grad_(True)
    if init_body is None:
        body = torch.zeros((batch_size, 23 * 3), device=device, requires_grad=True)
    else:
        body = init_body.clone().detach().to(device).requires_grad_(True)
    zero_pose_components_(body, zero_pose_indices)
    if init_translation is None:
        translation = torch.zeros((batch_size, 3), device=device, requires_grad=True)
    else:
        translation = init_translation.clone().detach().to(device).requires_grad_(True)

    if fixed_betas.ndim == 1:
        betas = fixed_betas.unsqueeze(0).expand(batch_size, 10).to(device).detach()
    else:
        betas = fixed_betas.to(device).detach()

    optimizer = torch.optim.Adam((root, body, translation), lr=learning_rate)
    selected = list(joint_indices)
    if joint_weights is None:
        selected_weights = torch.ones(
            (batch_size, len(selected)), dtype=target_body25.dtype, device=device
        )
    else:
        weights = joint_weights.to(device=device, dtype=target_body25.dtype)
        if weights.ndim == 1:
            weights = weights.unsqueeze(0).expand(batch_size, -1)
        if tuple(weights.shape) != (batch_size, target_body25.shape[1]):
            raise ValueError(
                "joint_weights must have shape (B, J) or (J,), got "
                f"{tuple(weights.shape)}"
            )
        selected_weights = weights[:, selected].clamp(0.0, 1.0)
    weight_denominator = selected_weights.sum().clamp(min=1.0)

    # Endpoint indices (in Body25: 4=R_Wrist, 7=L_Wrist, 11=R_Ankle, 14=L_Ankle)
    endpoints = [j for j in (4, 7, 11, 14) if j in selected]
    endpoint_positions = [selected.index(j) for j in endpoints]

    target_torso_normal = compute_torso_normal(target_body25).detach()

    if device.type == "cuda":
        torch.cuda.synchronize(device)
    start = time.perf_counter()

    for _ in range(iterations):
        optimizer.zero_grad()
        smpl = smpl_layer(
            betas=betas,
            global_orient=root.unsqueeze(1),
            body_pose=body.view(batch_size, 23, 3),
        )
        pred = torch.einsum("bvc,jv->bjc", smpl.vertices, body25_regressor) + translation.unsqueeze(1)

        diff = pred[:, selected] - target_body25[:, selected]
        if use_huber:
            dist = torch.linalg.norm(diff, dim=-1)
            per_joint_loss = torch.where(
                dist < huber_delta,
                0.5 * dist.square(),
                huber_delta * (dist - 0.5 * huber_delta),
            )
        else:
            per_joint_loss = diff.square().sum(dim=-1)
        joint_loss = (per_joint_loss * selected_weights).sum() / weight_denominator

        # Weighted endpoint loss (wrists and ankles)
        if endpoints and endpoint_weight > 0:
            end_diff = pred[:, endpoints] - target_body25[:, endpoints]
            endpoint_weights = selected_weights[:, endpoint_positions]
            endpoint_loss = (
                end_diff.square().sum(dim=-1) * endpoint_weights
            ).sum() / endpoint_weights.sum().clamp(min=1.0)
        else:
            endpoint_loss = torch.tensor(0.0, device=device)

        # Torso normal is shared by the target-orientation and body-facing losses.
        pred_torso_normal = compute_torso_normal(pred)
        if torso_normal_weight > 0:
            torso_loss = (1.0 - (pred_torso_normal * target_torso_normal).sum(dim=-1)).mean()
        else:
            torso_loss = torch.tensor(0.0, device=device)

        # Keep the SMPL feet/pelvis facing the observed upper body.  The input must first
        # be converted with a proper (determinant +1) axis rotation; a reflected skeleton
        # has incompatible handedness and cannot be fitted without twisting.  The target
        # direction is detached: allowing the fitted torso to supply this target lets
        # the cheaper solution rotate the spine 180 degrees while frozen legs stay put.
        if body_facing_weight > 0:
            feet_forward = (
                (smpl.joints[:, 10] - smpl.joints[:, 7])
                + (smpl.joints[:, 11] - smpl.joints[:, 8])
            ) * 0.5
            torso_horizontal = torch.stack(
                (target_torso_normal[:, 0], torch.zeros_like(target_torso_normal[:, 1]),
                 target_torso_normal[:, 2]), dim=-1
            )
            feet_horizontal = torch.stack(
                (feet_forward[:, 0], torch.zeros_like(feet_forward[:, 1]),
                 feet_forward[:, 2]), dim=-1
            )
            torso_horizontal = torso_horizontal / torch.linalg.norm(
                torso_horizontal, dim=-1, keepdim=True
            ).clamp(min=1e-8)
            feet_horizontal = feet_horizontal / torch.linalg.norm(
                feet_horizontal, dim=-1, keepdim=True
            ).clamp(min=1e-8)
            facing_loss = (
                1.0 - (torso_horizontal * feet_horizontal).sum(dim=-1)
            ).mean()
        else:
            facing_loss = torch.tensor(0.0, device=device)

        # Pose prior
        prior_loss = body.square().mean()

        # Position-only fitting cannot observe axial twist. Keep the three
        # spine joints near their SMPL rest rotations so twist cannot migrate
        # into a visually destructive but joint-position-equivalent solution.
        if spine_pose_indices and spine_stability_weight > 0:
            spine = body.view(batch_size, 23, 3)[:, list(spine_pose_indices)]
            spine_loss = spine.square().mean()
        else:
            spine_loss = torch.tensor(0.0, device=device)

        # Temporal smoothness loss
        if prev_body_pose is not None and temporal_smooth_weight > 0:
            prev = prev_body_pose.to(device).detach()
            temporal_loss = (body - prev).square().mean()
        else:
            temporal_loss = torch.tensor(0.0, device=device)

        loss = (
            joint_loss
            + endpoint_weight * endpoint_loss
            + torso_normal_weight * torso_loss
            + body_facing_weight * facing_loss
            + pose_prior_weight * prior_loss
            + spine_stability_weight * spine_loss
            + temporal_smooth_weight * temporal_loss
        )
        loss.backward()
        if frozen_pose_indices and body.grad is not None:
            for pose_index in frozen_pose_indices:
                offset = int(pose_index) * 3
                body.grad[:, offset:offset + 3] = 0.0
        optimizer.step()
        zero_pose_components_(body, zero_pose_indices)

    if device.type == "cuda":
        torch.cuda.synchronize(device)
    elapsed = time.perf_counter() - start

    with torch.no_grad():
        smpl = smpl_layer(
            betas=betas,
            global_orient=root.unsqueeze(1),
            body_pose=body.view(batch_size, 23, 3),
        )
        pred = torch.einsum("bvc,jv->bjc", smpl.vertices, body25_regressor) + translation.unsqueeze(1)
        pred_smpl24 = smpl.joints[:, :24] + translation.unsqueeze(1)
        pred_vertices = smpl.vertices + translation.unsqueeze(1)
        pred_torso_normal = compute_torso_normal(pred)

        # Weighted MPJPE for the active fit profile (mm)
        diff_mm = torch.linalg.norm(
            pred[:, selected] - target_body25[:, selected], dim=-1
        ) * 1000.0
        residual_mm = (diff_mm * selected_weights).sum(dim=-1) / (
            selected_weights.sum(dim=-1).clamp(min=1.0)
        )

        # Torso orientation error in degrees
        cos_sim = (pred_torso_normal * target_torso_normal).sum(dim=-1).clamp(-1.0, 1.0)
        torso_deg = torch.acos(cos_sim) * (180.0 / np.pi)

    return FixedBetasFitResult(
        root_orient=root.detach(),
        body_pose=body.detach(),
        translation=translation.detach(),
        pred_body25=pred.detach(),
        pred_smpl24=pred_smpl24.detach(),
        pred_vertices=pred_vertices.detach(),
        fixed_betas=betas.detach(),
        residual_mm=residual_mm.detach(),
        torso_orientation_deg=torso_deg.detach(),
        elapsed_seconds=elapsed,
        iterations=iterations,
    )
