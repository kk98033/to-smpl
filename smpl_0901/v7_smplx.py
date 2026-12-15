"""Fast, proportion-calibrated SMPL-X preview and zero-GIL async multiprocessing writer.

Fixes two major issues in legacy smplx_preview.py:
  1. Speed: Replaces 30x full 55-joint SciPy `_global_rotations` calls with
     incremental pure-NumPy chain FK (~2x faster full CPU forward, ~20x faster hand IK).
  2. Body-size / inward-arm shrinkage: Calibrates genuine 10-dim SMPL-X `betas`
     from observed upper-body proportions (shoulder width, MidHip-to-MidShoulder
     torso height, arm lengths, hip width) in ~35 ms, anchors at exact MidHip
     (0.5*(J[1]+J[2])), and aligns SMPL-X shoulders/elbows to observed arm directions.
  3. Zero-GIL multiprocessing preview worker (`AsyncMeshPreviewProcess`) so 5 Hz
     1+ MiB JSON disk writes never block or jitter the 30 FPS solver process.
"""
from __future__ import annotations

import json
import multiprocessing as mp
import os
from pathlib import Path
import queue
import struct
import sys
import time

import numpy as np

from .adaptive_v7 import (
    align_vectors_rotmat,
    clamp_rotvec_np,
    kabsch_rotmat,
    rodrigues_single,
    rotmat_to_rotvec,
    twist_angle_about_axis,
)
from .smplx_preview import (
    HAND21_CHAINS,
    PALM_FINGERS,
    SMPLX_HAND_CHAINS,
    WRIST_JOINT,
    SmplXPreviewResult,
)


def _limit_delta_np(prev_rv: np.ndarray, cur_rv: np.ndarray, limit_deg: float) -> np.ndarray:
    R_old = rodrigues_single(prev_rv)
    R_new = rodrigues_single(cur_rv)
    delta_rv = rotmat_to_rotvec(R_old.T @ R_new)
    n = float(np.linalg.norm(delta_rv))
    lim = np.deg2rad(limit_deg)
    if n <= lim or n < 1e-8:
        return cur_rv.astype(np.float32)
    clamped = delta_rv * (lim / n)
    return rotmat_to_rotvec(R_old @ rodrigues_single(clamped)).astype(np.float32)


def _fast_solve_hand_pose(
    side: str,
    hand21: np.ndarray,
    confidence: np.ndarray,
    rest_joints: np.ndarray,
    parents: np.ndarray,
    G_body: np.ndarray,
    local_pose: np.ndarray,
    previous_hand: np.ndarray,
    min_confidence: float = 0.05,
    max_step_deg: float = 45.0,
) -> tuple[np.ndarray, bool]:
    """Incremental pure-NumPy wrist + 5-finger IK (zero SciPy, zero redundant FK)."""
    pts = np.asarray(hand21, dtype=np.float64)
    conf = np.asarray(confidence, dtype=np.float64).reshape(-1)
    if pts.shape != (21, 3) or conf.shape != (21,) or not np.isfinite(pts[0]).all() or conf[0] < min_confidence:
        return previous_hand.copy(), False

    wrist = WRIST_JOINT[side]
    wrist_parent = int(parents[wrist])
    R_wparent = G_body[wrist_parent]

    src_palm, dst_palm = [], []
    for fname in PALM_FINGERS:
        h_idx = HAND21_CHAINS[fname][0]
        s_idx = SMPLX_HAND_CHAINS[side][fname][0]
        if np.isfinite(pts[h_idx]).all() and conf[h_idx] >= min_confidence:
            v_obs = pts[h_idx] - pts[0]
            v_rest = rest_joints[s_idx] - rest_joints[wrist]
            if float(np.linalg.norm(v_obs)) > 1e-4 and float(np.linalg.norm(v_rest)) > 1e-4:
                src_palm.append(R_wparent @ v_rest)
                dst_palm.append(v_obs)

    if len(src_palm) >= 2:
        R_world_w = kabsch_rotmat(np.stack(src_palm, axis=0), np.stack(dst_palm, axis=0))
        R_local_w = R_wparent.T @ R_world_w @ R_wparent
        rv_w = clamp_rotvec_np(rotmat_to_rotvec(R_local_w), 75.0)
        local_pose[wrist] = rv_w.astype(np.float32)
        G_wrist = R_wparent @ rodrigues_single(rv_w)
    else:
        G_wrist = G_body[wrist]

    hand_start = 25 if side == "left" else 40
    hand_pose = previous_hand.astype(np.float64).copy()
    any_valid = len(src_palm) >= 2

    for fname, h_chain in HAND21_CHAINS.items():
        s_chain = SMPLX_HAND_CHAINS[side][fname]
        G_parent = G_wrist
        for k in range(3):
            sj = s_chain[k]
            s_child = s_chain[k + 1]
            hj = h_chain[k]
            h_child = h_chain[k + 1]
            slot = sj - hand_start
            if (
                np.isfinite(pts[[hj, h_child]]).all()
                and conf[hj] >= min_confidence
                and conf[h_child] >= min_confidence
            ):
                tgt_vec = pts[h_child] - pts[hj]
                rest_vec = rest_joints[s_child] - rest_joints[sj]
                if float(np.linalg.norm(tgt_vec)) > 1e-4 and float(np.linalg.norm(rest_vec)) > 1e-4:
                    cur_vec = G_parent @ rest_vec
                    R_swing = align_vectors_rotmat(cur_vec, tgt_vec)
                    R_local = G_parent.T @ R_swing @ G_parent
                    rv = clamp_rotvec_np(rotmat_to_rotvec(R_local), 95.0)
                    rv = _limit_delta_np(hand_pose[slot], rv, max_step_deg).astype(np.float64)
                    hand_pose[slot] = rv
                    local_pose[sj] = rv.astype(np.float32)
                    G_parent = G_parent @ rodrigues_single(rv)
                    any_valid = True
                    continue
            local_pose[sj] = hand_pose[slot].astype(np.float32)
            G_parent = G_parent @ rodrigues_single(hand_pose[slot])

    return hand_pose.astype(np.float32), any_valid


class V7SmplXPreview:
    """Proportion-calibrated, fast SMPL-X preview with incremental Hand21 IK."""

    def __init__(self, model_file: Path, device, *, surface_retarget: str = "uniform_torso") -> None:
        import smplx
        import torch

        self.torch = torch
        self.device = device
        self.surface_retarget = str(surface_retarget)
        self.model = smplx.create(
            str(model_file.parent.parent), model_type="smplx", gender="neutral",
            ext=model_file.suffix.lstrip("."), use_pca=False,
            flat_hand_mean=True, num_betas=10, num_expression_coeffs=10,
        ).to(device)
        self.model.eval()
        self.parents = self.model.parents.detach().cpu().numpy().astype(np.int64)
        self.faces = np.asarray(self.model.faces, dtype=np.int32)
        self.calibrated_betas = torch.zeros((1, 10), dtype=torch.float32, device=device)
        self.target_upper_scale = 1.0
        self.rest_joints = self._compute_rest_joints(self.calibrated_betas)
        self.previous_left = np.zeros((15, 3), dtype=np.float32)
        self.previous_right = np.zeros((15, 3), dtype=np.float32)

    def _compute_rest_joints(self, betas_t) -> np.ndarray:
        with self.torch.no_grad():
            neutral = self.model(betas=betas_t.reshape(1, 10), return_verts=True)
        return neutral.joints[0].detach().cpu().numpy().astype(np.float64)

    def calibrate_from_body25(self, body25_frames: list[np.ndarray]) -> np.ndarray:
        """Fit genuine 10-dim SMPL-X betas + upper-body scale from observed Body25 frames (~35 ms)."""
        torch = self.torch

        def med_len(a: int, b: int) -> float | None:
            vals = [
                float(np.linalg.norm(f[a] - f[b]))
                for f in body25_frames
                if np.isfinite(f[[a, b]]).all()
            ]
            return float(np.median(vals)) if vals else None

        obs = {
            "sh": med_len(5, 2),
            "torso": med_len(1, 8),
            "hip": med_len(12, 9),
            "l_ua": med_len(5, 6),
            "r_ua": med_len(2, 3),
            "l_fa": med_len(6, 7),
            "r_fa": med_len(3, 4),
        }
        with torch.no_grad():
            J_reg = self.model.J_regressor[:22]
            v_tmpl = self.model.v_template
            s_dirs = self.model.shapedirs[:, :, :10]
            J0 = torch.matmul(J_reg, v_tmpl)
            J_dirs = torch.einsum("jv,vcd->jcd", J_reg, s_dirs)

        def seg_len(J_t, key: str):
            if key == "torso":
                return torch.linalg.vector_norm(0.5 * (J_t[16] + J_t[17]) - 0.5 * (J_t[1] + J_t[2]))
            idx_map = {
                "sh": (16, 17), "hip": (1, 2),
                "l_ua": (16, 18), "r_ua": (17, 19),
                "l_fa": (18, 20), "r_fa": (19, 21),
            }
            a, b = idx_map[key]
            return torch.linalg.vector_norm(J_t[a] - J_t[b])

        weights = {"sh": 4.5, "torso": 3.5, "hip": 1.2, "l_ua": 1.2, "r_ua": 1.2, "l_fa": 0.8, "r_fa": 0.8}
        active = [(k, weights[k], obs[k]) for k in weights if obs[k] is not None and obs[k] > 0.08]
        if active:
            betas_param = torch.zeros((10,), dtype=torch.float32, device=self.device, requires_grad=True)
            opt = torch.optim.Adam([betas_param], lr=0.18)
            for _ in range(40):
                opt.zero_grad()
                J = J0 + torch.einsum("jcd,d->jc", J_dirs, betas_param)
                loss = 0.0025 * torch.sum(betas_param * betas_param)
                for k, w, tgt_len in active:
                    pred_len = seg_len(J, k)
                    loss = loss + w * (pred_len - tgt_len) ** 2
                loss.backward()
                opt.step()
                with torch.no_grad():
                    betas_param.clamp_(-3.0, 3.0)
            self.calibrated_betas = betas_param.detach().reshape(1, 10)
            self.rest_joints = self._compute_rest_joints(self.calibrated_betas)

            rj = self.rest_joints
            cur_sh = float(np.linalg.norm(rj[16] - rj[17]))
            cur_torso = float(np.linalg.norm(0.5 * (rj[16] + rj[17]) - 0.5 * (rj[1] + rj[2])))
            scale_terms = []
            if obs["sh"] is not None and cur_sh > 1e-4:
                scale_terms.append(obs["sh"] / cur_sh)
            if obs["torso"] is not None and cur_torso > 1e-4:
                scale_terms.append(obs["torso"] / cur_torso)
            if scale_terms:
                self.target_upper_scale = float(np.clip(np.mean(scale_terms), 0.90, 1.25))

        return self.calibrated_betas.detach().cpu().numpy().reshape(10)

    def _align_arms_to_target(self, local: np.ndarray, target_b25: np.ndarray) -> np.ndarray:
        G = np.empty((22, 3, 3), dtype=np.float64)
        G[0] = rodrigues_single(local[0])
        for j in range(1, 22):
            p = int(self.parents[j])
            G[j] = G[p] @ rodrigues_single(local[j])

        arm_levels = (
            ((16, 18, 5, 6), (17, 19, 2, 3)),
            ((18, 20, 6, 7), (19, 21, 3, 4)),
        )
        for chains in arm_levels:
            for j, child, b_s, b_e in chains:
                if not np.isfinite(target_b25[[b_s, b_e]]).all():
                    continue
                tgt_vec = (target_b25[b_e] - target_b25[b_s]).astype(np.float64)
                if float(np.linalg.norm(tgt_vec)) < 1e-5:
                    continue
                p = int(self.parents[j])
                parent_G = G[p]
                rest_vec = self.rest_joints[child] - self.rest_joints[j]
                R_swing = align_vectors_rotmat(parent_G @ rest_vec, tgt_vec)
                u_rest = rest_vec / max(float(np.linalg.norm(rest_vec)), 1e-8)
                twist_rad = twist_angle_about_axis(local[j].astype(np.float64), u_rest)
                R_des_global = R_swing @ parent_G @ rodrigues_single(u_rest * twist_rad)
                local[j] = rotmat_to_rotvec(parent_G.T @ R_des_global).astype(np.float32)
                G[j] = R_des_global
            for j in (18, 19, 20, 21):
                p = int(self.parents[j])
                G[j] = G[p] @ rodrigues_single(local[j])
        return G

    def forward(
        self,
        root: np.ndarray,
        smpl_body: np.ndarray,
        betas,
        target_smpl24: np.ndarray,
        left_hand21: np.ndarray,
        left_confidence: np.ndarray,
        right_hand21: np.ndarray,
        right_confidence: np.ndarray,
        *,
        target_body25: np.ndarray | None = None,
    ) -> SmplXPreviewResult:
        body = np.asarray(smpl_body, dtype=np.float32).reshape(23, 3)[:21].copy()
        local = np.zeros((55, 3), dtype=np.float32)
        local[0] = np.asarray(root, dtype=np.float32).reshape(3)
        local[1:22] = body
        local[13] *= 0.25
        local[14] *= 0.25

        if target_body25 is not None:
            G_body = self._align_arms_to_target(local, target_body25)
        else:
            G_body = np.empty((22, 3, 3), dtype=np.float64)
            G_body[0] = rodrigues_single(local[0])
            for j in range(1, 22):
                p = int(self.parents[j])
                G_body[j] = G_body[p] @ rodrigues_single(local[j])

        left_pose, left_valid = _fast_solve_hand_pose(
            "left", left_hand21, left_confidence, self.rest_joints,
            self.parents, G_body, local, self.previous_left,
        )
        right_pose, right_valid = _fast_solve_hand_pose(
            "right", right_hand21, right_confidence, self.rest_joints,
            self.parents, G_body, local, self.previous_right,
        )
        if left_valid:
            self.previous_left = left_pose.copy()
        else:
            left_pose = self.previous_left.copy()
        if right_valid:
            self.previous_right = right_pose.copy()
        else:
            right_pose = self.previous_right.copy()

        body_out = local[1:22]
        tensor = self.torch.as_tensor
        with self.torch.no_grad():
            output = self.model(
                betas=self.calibrated_betas,
                global_orient=tensor(local[0:1], device=self.device),
                body_pose=tensor(body_out.reshape(1, 63), device=self.device),
                left_hand_pose=tensor(left_pose.reshape(1, 45), device=self.device),
                right_hand_pose=tensor(right_pose.reshape(1, 45), device=self.device),
                return_verts=True,
            )
            mid_hip = 0.5 * (output.joints[:, 1:2] + output.joints[:, 2:3])
            scale = 1.0 if self.surface_retarget == "none" else self.target_upper_scale
            vertices = (output.vertices - mid_hip) * scale
            joints = (output.joints - mid_hip) * scale

        return SmplXPreviewResult(
            vertices, joints, body_out, left_pose, right_pose, left_valid, right_valid
        )


# ---------------------------------------------------------------------------
# Zero-GIL Multiprocessing Background Preview Writer
# ---------------------------------------------------------------------------

def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(payload)
    for _ in range(15):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            time.sleep(0.004)
    try:
        path.write_bytes(payload)
    except PermissionError:
        pass
    finally:
        tmp.unlink(missing_ok=True)


def _atomic_write_json(path: Path, data: dict) -> None:
    payload = json.dumps(data, separators=(",", ":")).encode("utf-8")
    _atomic_write_bytes(path, payload)


SMX_BINARY_MAGIC = b"SMX1"


def encode_smplx_binary(meta: dict, vertices: np.ndarray) -> bytes:
    """Pack SMPL-X metadata + raw little-endian float32[V,3] vertices (~126 KB)."""
    verts = np.ascontiguousarray(vertices, dtype="<f4")
    meta_out = dict(meta)
    meta_out["vertex_count"] = int(verts.shape[0])
    meta_bytes = json.dumps(meta_out, separators=(",", ":"), allow_nan=False).encode("utf-8")
    pad = (-len(meta_bytes)) & 3
    header = struct.pack("<4sI", SMX_BINARY_MAGIC, len(meta_bytes))
    return header + meta_bytes + (b"\x00" * pad) + verts.tobytes()


def _mesh_worker_main(cfg: dict, in_q: mp.Queue) -> None:
    import ctypes
    import inspect
    import signal

    # Guarantee 0 MiB GPU VRAM in this pure-CPU worker even when parent sees CUDA
    os.environ["CUDA_VISIBLE_DEVICES"] = ""

    # On Linux, ask the kernel to SIGTERM this child immediately if parent dies
    if sys.platform.startswith("linux"):
        try:
            libc = ctypes.CDLL("libc.so.6")
            libc.prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG = 1
        except Exception:
            pass

    parent_pid = cfg.get("parent_pid")
    if parent_pid is not None and os.getppid() != parent_pid:
        return

    if not hasattr(inspect, "getargspec"):
        inspect.getargspec = inspect.getfullargspec
    for _n, _v in {
        "bool": bool, "int": int, "float": float, "complex": complex,
        "object": object, "unicode": str, "str": str,
    }.items():
        if _n not in np.__dict__:
            setattr(np, _n, _v)

    for p in cfg["sys_paths"]:
        if p not in sys.path:
            sys.path.insert(0, p)

    import torch
    torch.set_num_threads(1)
    from smpl_0901.model import load_smpl_body25
    from smpl_0901.v7_smplx import V7SmplXPreview

    cpu = torch.device("cpu")
    smpl_mesh_path = Path(cfg["smpl_mesh_path"]) if cfg["smpl_mesh_path"] else None
    smplx_mesh_path = Path(cfg["smplx_mesh_path"]) if cfg["smplx_mesh_path"] else None
    smpl_dir = Path(cfg["smpl_dir"])
    smplx_model = Path(cfg["smplx_model"]) if cfg["smplx_model"] else None
    min_interval = 1.0 / max(float(cfg["max_hz"]), 0.5)

    smpl_faces_list = cfg["smpl_faces"].tolist() if cfg["smpl_faces"] is not None else None
    smpl_fj_list = cfg["smpl_face_joints"].tolist() if cfg["smpl_face_joints"] is not None else None
    smpl_vidx = cfg["smpl_vidx"]
    smplx_faces_list = cfg["smplx_faces"].tolist() if cfg["smplx_faces"] is not None else None
    smplx_fj_list = cfg["smplx_face_joints"].tolist() if cfg["smplx_face_joints"] is not None else None
    smplx_vidx = cfg["smplx_vidx"]

    smpl_cpu, _ = load_smpl_body25(smpl_dir, cpu) if smpl_mesh_path else (None, None)
    smplx_cpu = (
        V7SmplXPreview(smplx_model, cpu, surface_retarget=cfg["surface_retarget"])
        if (smplx_mesh_path and smplx_model and smplx_model.exists())
        else None
    )

    smplx_topo_path = (
        smplx_mesh_path.with_name(smplx_mesh_path.stem + ".topo.json")
        if smplx_mesh_path is not None
        else None
    )
    smplx_bin_path = (
        smplx_mesh_path.with_suffix(".bin")
        if smplx_mesh_path is not None
        else None
    )
    smplx_topo_id = (
        f"{cfg['smplx_topology']}:{len(smplx_vidx)}:{len(smplx_faces_list)}"
        if (smplx_faces_list is not None and smplx_vidx is not None)
        else None
    )
    if (
        smplx_topo_path is not None
        and smplx_faces_list is not None
        and smplx_fj_list is not None
    ):
        _atomic_write_json(
            smplx_topo_path,
            {
                "schema": "smpl-0901.smplx-topology/v1",
                "topo_id": smplx_topo_id,
                "vertex_count": int(len(smplx_vidx)),
                "face_count": int(len(smplx_faces_list)),
                "surface_retarget": cfg["surface_retarget"],
                "mesh_topology": cfg["smplx_topology"],
                "faces": smplx_faces_list,
                "face_joint": smplx_fj_list,
            },
        )

    last_ts = 0.0
    last_smpl_json_ts = 0.0
    last_smplx_json_ts = 0.0
    while True:
        if parent_pid is not None and os.getppid() != parent_pid:
            break
        try:
            msg = in_q.get(timeout=0.1)
        except queue.Empty:
            continue
        if msg is None:
            break

        if msg.get("kind") == "frame":
            latest = msg
            while True:
                try:
                    nxt = in_q.get_nowait()
                except queue.Empty:
                    break
                if nxt is None:
                    return
                if nxt.get("kind") == "calibrate":
                    if smplx_cpu is not None:
                        smplx_cpu.calibrate_from_body25(nxt["frames"])
                else:
                    latest = nxt
            msg = latest

        if msg.get("kind") == "calibrate":
            if smplx_cpu is not None:
                smplx_cpu.calibrate_from_body25(msg["frames"])
            continue

        now = time.perf_counter()
        if now - last_ts < min_interval:
            continue

        try:
            betas_cpu = torch.tensor(msg["betas"][None], dtype=torch.float32, device=cpu)
            root_cpu = torch.tensor(msg["root"][None], dtype=torch.float32, device=cpu)
            body_cpu = torch.tensor(msg["body"][None], dtype=torch.float32, device=cpu)
            trans = msg["translation"]

            if (
                smpl_cpu is not None
                and smpl_mesh_path is not None
                and smpl_faces_list is not None
                and (now - last_smpl_json_ts >= 0.5)
            ):
                with torch.no_grad():
                    out = smpl_cpu(
                        betas=betas_cpu,
                        global_orient=root_cpu.unsqueeze(1),
                        body_pose=body_cpu,
                    )
                    verts = out.vertices[0].numpy() + trans[None, :]
                pv = verts[smpl_vidx]
                rec = {
                    "schema": "smpl-0901.mesh-preview/v1",
                    "frame": msg["frame"],
                    "timestamp_ns": msg["timestamp_ns"],
                    "accepted": msg["accepted"],
                    "units": "m",
                    "coordinate_frame": "smpl_axes_pelvis_relative",
                    "fit_profile": cfg["fit_profile"],
                    "source_vertex_count": int(verts.shape[0]),
                    "vertices": np.round(pv, 4).tolist(),
                    "faces": smpl_faces_list,
                    "face_joint": smpl_fj_list,
                }
                _atomic_write_json(smpl_mesh_path, rec)
                last_smpl_json_ts = now

            if smplx_cpu is not None and smplx_mesh_path is not None and smplx_faces_list is not None:
                smplx = smplx_cpu.forward(
                    msg["root"],
                    msg["body"],
                    betas_cpu,
                    msg["pred_smpl24"],
                    msg["left_hand"],
                    msg["left_conf"],
                    msg["right_hand"],
                    msg["right_conf"],
                    target_body25=msg.get("target_body25"),
                )
                pvx = smplx.vertices[0].numpy()[smplx_vidx]
                retargeted_22 = np.round(smplx.joints[0, :22].numpy(), 4).tolist()
                meta_x = {
                    "schema": "smpl-0901.smplx-frame/v1",
                    "topo_id": smplx_topo_id,
                    "frame": msg["frame"],
                    "timestamp_ns": msg["timestamp_ns"],
                    "accepted": msg["accepted"],
                    "units": "m",
                    "coordinate_frame": "smpl_axes_pelvis_relative",
                    "fit_profile": cfg["fit_profile"],
                    "source_vertex_count": int(smplx.vertices.shape[1]),
                    "left_hand_valid": smplx.left_valid,
                    "right_hand_valid": smplx.right_valid,
                    "surface_retarget": cfg["surface_retarget"],
                    "mesh_topology": cfg["smplx_topology"],
                    "retargeted_smpl22": retargeted_22,
                }
                if smplx_bin_path is not None:
                    _atomic_write_bytes(smplx_bin_path, encode_smplx_binary(meta_x, pvx))
                if last_smplx_json_ts == 0.0 or (now - last_smplx_json_ts >= 1.5):
                    recx = {
                        "schema": "smpl-0901.smplx-preview/v1",
                        "frame": msg["frame"],
                        "timestamp_ns": msg["timestamp_ns"],
                        "accepted": msg["accepted"],
                        "units": "m",
                        "coordinate_frame": "smpl_axes_pelvis_relative",
                        "fit_profile": cfg["fit_profile"],
                        "source_vertex_count": int(smplx.vertices.shape[1]),
                        "left_hand_valid": smplx.left_valid,
                        "right_hand_valid": smplx.right_valid,
                        "surface_retarget": cfg["surface_retarget"],
                        "mesh_topology": cfg["smplx_topology"],
                        "retargeted_smpl22": retargeted_22,
                        "vertices": np.round(pvx, 4).tolist(),
                        "faces": smplx_faces_list,
                        "face_joint": smplx_fj_list,
                    }
                    _atomic_write_json(smplx_mesh_path, recx)
                    last_smplx_json_ts = now

            last_ts = time.perf_counter()
        except Exception as exc:
            print(f"[v7-mp-mesh] warning: {exc}", file=sys.stderr, flush=True)


class AsyncMeshPreviewProcess:
    """Zero-GIL multiprocessing background preview writer for SMPL/SMPL-X."""

    def __init__(self, **cfg) -> None:
        cfg["parent_pid"] = os.getpid()
        ctx = mp.get_context("spawn")
        self._q = ctx.Queue(maxsize=4)
        self._proc = ctx.Process(target=_mesh_worker_main, args=(cfg, self._q), daemon=True)
        self._proc.start()

    def calibrate(self, frames: list[np.ndarray]) -> None:
        try:
            self._q.put_nowait({"kind": "calibrate", "frames": [f.copy() for f in frames]})
        except queue.Full:
            pass

    def submit(self, payload: dict) -> None:
        payload["kind"] = "frame"
        try:
            self._q.put_nowait(payload)
        except queue.Full:
            try:
                self._q.get_nowait()
            except queue.Empty:
                pass
            try:
                self._q.put_nowait(payload)
            except queue.Full:
                pass

    def close(self) -> None:
        try:
            self._q.put_nowait(None)
        except Exception:
            pass
        self._proc.join(timeout=3.0)
        if self._proc.is_alive():
            self._proc.terminate()
            self._proc.join(timeout=2.0)
