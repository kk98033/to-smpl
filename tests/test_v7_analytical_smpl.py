"""Unit tests for V7 analytical SMPL solver, orientation guard, and worker-swap recalibration."""
from __future__ import annotations

import numpy as np
import pytest

from smpl_0901.adaptive_v7 import (
    SubjectChangeMonitor,
    V7OrientationEstimator,
    _anatomical_forward_scores,
    align_vectors_rotmat,
    fast_pose_diagnostics,
    rodrigues_batch,
    rodrigues_single,
    rotmat_to_rotvec,
)
from smpl_0901.service import pose_rotation_diagnostics


def _make_body25(torso_len: float = 0.50, sh_width: float = 0.34, ua_len: float = 0.27) -> np.ndarray:
    b = np.zeros((25, 3), dtype=np.float32)
    b[8] = [0.0, 0.0, 0.0]                        # mid_hip
    b[1] = [0.0, torso_len, 0.0]                  # neck
    b[0] = [0.0, torso_len + 0.12, 0.14]          # nose forward (+Z)
    b[5] = [0.5 * sh_width, torso_len, 0.0]       # L_sh
    b[2] = [-0.5 * sh_width, torso_len, 0.0]      # R_sh
    b[6] = [0.5 * sh_width + 0.03, torso_len - ua_len, 0.05]  # L_elb
    b[3] = [-0.5 * sh_width - 0.03, torso_len - ua_len, 0.05] # R_elb
    b[7] = [0.5 * sh_width + 0.04, torso_len - ua_len - 0.23, 0.15]
    b[4] = [-0.5 * sh_width - 0.04, torso_len - ua_len - 0.23, 0.15]
    b[12] = [0.10, 0.0, 0.0]
    b[9] = [-0.10, 0.0, 0.0]
    return b


def _make_factory59_rotated(R: np.ndarray, *, swap_lr: bool = False) -> np.ndarray:
    """Create a clean upright Factory-59 skeleton rotated into any world frame R."""
    pts = np.full((59, 3), np.nan, dtype=np.float32)
    base = {
        0: [0.0, 0.62, 0.16],   # nose
        5: [0.18, 0.50, 0.0],   # L_sh
        6: [-0.18, 0.50, 0.0],  # R_sh
        7: [0.22, 0.24, 0.06],  # L_elb
        8: [-0.22, 0.24, 0.06], # R_elb
        9: [0.20, 0.12, 0.26],  # L_wri (forward)
        10: [-0.20, 0.12, 0.26],# R_wri (forward)
        11: [0.10, 0.0, 0.0],   # L_hip
        12: [-0.10, 0.0, 0.0],  # R_hip
    }
    if swap_lr:
        for l_i, r_i in ((5, 6), (7, 8), (9, 10), (11, 12)):
            base[l_i], base[r_i] = base[r_i], base[l_i]
    for k, v in base.items():
        pts[k] = (R @ np.asarray(v, dtype=np.float64)).astype(np.float32)
    return pts


def test_rodrigues_and_diagnostics_match_scipy():
    rng = np.random.default_rng(7)
    rvs = rng.normal(0.0, 0.6, size=(24, 3))
    R_batch = rodrigues_batch(rvs)
    for i in range(24):
        R_s = rodrigues_single(rvs[i])
        np.testing.assert_allclose(R_s, R_batch[i], atol=1e-10)
        np.testing.assert_allclose(rotmat_to_rotvec(R_s), rvs[i], atol=1e-8)

    rest = rng.normal(0.0, 0.3, size=(24, 3))
    prev = rng.normal(0.0, 0.4, size=(24, 3))
    d_fast = fast_pose_diagnostics(rvs[0], rvs[1:], rest, prev[0], prev[1:])
    d_ref = pose_rotation_diagnostics(rvs[0], rvs[1:], rest, prev[0], prev[1:])
    np.testing.assert_allclose(d_fast["rotation_deg"], d_ref["rotation_deg"], atol=1e-5)
    np.testing.assert_allclose(d_fast["delta_deg"], d_ref["delta_deg"], atol=1e-4)


def test_align_vectors_rotmat_handles_antiparallel():
    R = align_vectors_rotmat(np.array([1.0, 0.0, 0.0]), np.array([-1.0, 0.0, 0.0]))
    np.testing.assert_allclose(R @ np.array([1.0, 0.0, 0.0]), np.array([-1.0, 0.0, 0.0]), atol=1e-7)
    assert np.isclose(np.linalg.det(R), 1.0, atol=1e-7)


def test_v7_orientation_estimator_allows_real_180_turn_in_non_yup_frame():
    # World frame where vertical is -X (like the factory station rig)
    R_world = np.array([
        [0.0, -1.0, 0.0],
        [0.0, 0.0, 1.0],
        [-1.0, 0.0, 0.0],
    ], dtype=np.float64)
    # 180-deg yaw around subject's upright axis (+Y in local frame)
    R_turn180 = np.diag([-1.0, 1.0, -1.0])

    est = V7OrientationEstimator(stable_frames=4)
    conf = np.ones(59, dtype=np.float32)
    ts = 1_000_000_000
    dt = int(1e9 / 30)

    # Establish initial forward-facing stance
    for i in range(8):
        res = est.update(_make_factory59_rotated(R_world), conf, ts + i * dt)
    assert res.ready
    dn, dw = _anatomical_forward_scores(res.joints[:17])
    assert dn is not None and dn > 0.7 and dw is not None and dw > 0.7

    # Worker genuinely turns 180 degrees -> must NOT be falsely L/R swapped backwards!
    for i in range(8, 16):
        res = est.update(_make_factory59_rotated(R_world @ R_turn180), conf, ts + i * dt)
        assert not res.corrected_left_right
    dn_after, dw_after = _anatomical_forward_scores(res.joints[:17])
    assert dn_after is not None and dn_after > 0.7
    assert dw_after is not None and dw_after > 0.7

    # Genuine corrupted single-frame L/R swap -> MUST be corrected back to forward!
    corrupted = _make_factory59_rotated(R_world @ R_turn180, swap_lr=True)
    res_fix = est.update(corrupted, conf, ts + 16 * dt)
    assert res_fix.corrected_left_right
    dn_fix, _ = _anatomical_forward_scores(res_fix.joints[:17])
    assert dn_fix is not None and dn_fix > 0.7


def test_subject_change_monitor_no_false_positive_on_same_worker():
    rng = np.random.default_rng(42)
    mon = SubjectChangeMonitor(absent_seconds=5.0, reentry_frames=15, reentry_ratio=0.08,
                               drift_frames=45, drift_ratio=0.12, cooldown_seconds=10.0)
    ts0 = 10_000_000_000
    dt = int(1e9 / 30)
    calib = [_make_body25(0.50, 0.34, 0.27) + rng.normal(0.0, 0.004, (25, 3)).astype(np.float32) for _ in range(30)]
    mon.set_baseline(calib, timestamp_ns=ts0)

    # 1. 120 noisy frames of same worker -> zero triggers
    for i in range(1, 121):
        f = _make_body25(0.50 + rng.normal(0, 0.01), 0.34 + rng.normal(0, 0.008), 0.27)
        reason, _ = mon.observe_valid(f, ts0 + i * dt)
        assert reason is None

    # 2. Shoulder-only hunching (+15% shoulder width jitter, 2% torso) -> zero false triggers
    t_h = ts0 + int(11e9)  # past cooldown
    for i in range(60):
        f = _make_body25(0.51, 0.39, 0.27)
        reason, _ = mon.observe_valid(f, t_h + i * dt)
        assert reason is None

    # 3. Same worker leaves for 7 seconds and returns -> zero triggers
    ts_return = t_h + 60 * dt + int(7e9)
    mon.observe_missing(ts_return - int(1e9))
    for i in range(30):
        f = _make_body25(0.505, 0.345, 0.27)
        reason, _ = mon.observe_valid(f, ts_return + i * dt)
        assert reason is None


def test_subject_change_monitor_reentry_and_continuous_swap():
    mon = SubjectChangeMonitor(absent_seconds=5.0, reentry_frames=15, reentry_ratio=0.08,
                               drift_frames=45, drift_ratio=0.12, cooldown_seconds=10.0)
    ts0 = 10_000_000_000
    dt = int(1e9 / 30)
    worker_a = [_make_body25(0.46, 0.31, 0.25) for _ in range(30)]
    mon.set_baseline(worker_a, timestamp_ns=ts0)

    # Scenario A: Worker A leaves for 6s, taller Worker B (+17% torso, +16% shoulder) steps in
    ts_b = ts0 + int(12e9)  # past 10s cooldown & 5s absence
    mon.observe_missing(ts_b - int(1e9))
    triggered = None
    seeds = []
    for i in range(20):
        reason, sf = mon.observe_valid(_make_body25(0.54, 0.36, 0.29), ts_b + i * dt)
        if reason is not None:
            triggered = reason
            seeds = sf
            break
    assert triggered is not None and "reentry_proportion_change" in triggered
    assert len(seeds) == 15

    # Re-baseline on Worker B
    mon.set_baseline([_make_body25(0.54, 0.36, 0.29) for _ in range(30)], timestamp_ns=ts_b + 20 * dt)

    # Scenario B: Quick swap back to shorter Worker A with ZERO station vacancy (continuous drift)
    # Keep Worker B continuously present through the 10s cooldown so there is 0s absence
    t_cur = ts_b + 20 * dt
    for _ in range(310):  # ~10.3s of continuous Worker B at 30 Hz
        t_cur += dt
        r_stay, _ = mon.observe_valid(_make_body25(0.54, 0.36, 0.29), t_cur)
        assert r_stay is None
    triggered_c = None
    seeds_c = []
    for i in range(50):
        t_cur += dt
        reason, sf = mon.observe_valid(_make_body25(0.45, 0.30, 0.24), t_cur)
        if reason is not None:
            triggered_c = reason
            seeds_c = sf
            break
    assert triggered_c is not None and "continuous_proportion_drift" in triggered_c
    assert len(seeds_c) == 45
