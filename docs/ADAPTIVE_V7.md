# Adaptive V7 Analytical SMPL Solver (`--solver-profile adaptive-v7`)

`adaptive-v7` is a pure-CPU analytical SMPL HybrIK solver that solves the genuine `SMPL_NEUTRAL.pkl` + calibrated 10-dim `fixed_betas` + `J_regressor_body25.npy` model and outputs standard Unity Protocol V2 (`SMV2`) packets **without** `Learnable-SMPLify` (`best_ckpt.pth.tar`) or per-frame Adam autograd.

## Key Capabilities

1. **Incremental Upper-Body Analytical HybrIK (`smpl_0901/adaptive_v7.py`)**:
   - Precomputes exact neutral `Body25`-to-`SMPL24` rigid local offsets (`StaticV7Cache`) from calibrated `fixed_betas`.
   - Analytical spine distribution (joints 3/6/9), collar swing (joints 13/14), 2-level arm Swing-Twist IK (joints 16–19) with Hand21 palm-plane forearm twist, vectorized pure-NumPy diagnostics, and instant (~1.1 ms) analytical Frame-0 seeding.
   - Runs purely on CPU (`--device cpu`, 0 MiB GPU VRAM, 0% GPU contention with MVSP) at ~195 fits/s offline (`p50 = 4.66 ms`, `p95 = 4.91 ms` on Intel i5-13600K across 9,000 real field records).
2. **Coordinate-Frame-Invariant Orientation Guard (`V7OrientationEstimator`)**:
   - Fixes two issues in `pkssm_v61.OrientationAnatomyStateEstimator`: hardcoded `y = 0` projection (which fails on non-Y-up factory rigs) and unchecked L/R swapping / permanent `>= 120°` deadlock during genuine worker turns.
   - Reduces backward-facing frames on the 9,000-record real factory stream from 59.4% to 2.8% (0% on the active station segment).
3. **Proportion-Calibrated Fast SMPL-X Preview & Zero-GIL Multiprocessing Writer (`smpl_0901/v7_smplx.py`)**:
   - Replaces 30× full 55-joint SciPy `_global_rotations` with incremental pure-NumPy hand IK (~2× faster CPU SMPL-X forward).
   - Calibrates genuine 10-dim SMPL-X `betas` from observed upper-body segment lengths (~35 ms), anchors at exact `MidHip = 0.5*(J[1]+J[2])`, and aligns SMPL-X arm directions directly to observed `Body25` targets (eliminating narrow-shoulder inward-arm shrinkage).
   - Enable `--async-mesh-hz 5.0` to offload SMPL/SMPL-X preview generation and JSON file writes to an independent CPU process with pre-cached static faces (0 GIL jitter on 30 Hz live UDP streams).
4. **Automatic Factory Worker-Swap Body Recalibration (`SubjectChangeMonitor`)**:
   - Automatically detects when a different worker with different body proportions enters the station and re-calibrates **both** SMPL `fixed_betas` and SMPL-X `calibrated_betas`:
     - **Vacancy re-entry** (`--recalibrate-after-absent-s 5.0`, `--recalibrate-reentry-ratio 0.08`): after `>= 5 s` empty station, checks the next 15 stable frames and triggers recalibration if torso height or composite proportion shifts `>= 8%`.
     - **Continuous quick swap** (`--recalibrate-drift-ratio 0.14`, `--recalibrate-drift-frames 45`): even with 0 s vacancy, triggers immediate recalibration if torso height persistently shifts `>= 14%` over 45 clean frames (verified 0 false positives across 9,000 single-worker factory frames).

## Usage Examples

```bash
# Live UDP bridge on pure CPU with zero-GIL 5 Hz SMPL-X preview and automatic worker-swap recalibration
python -m smpl_0901 \
  --input udp://127.0.0.1:9110 \
  --solver-profile adaptive-v7 \
  --device cpu \
  --fit-profile upper-body \
  --axis-map x,-y,-z \
  --smpl-dir ./models \
  --unity-host 127.0.0.1 --unity-port 9000 \
  --mesh-preview-json ./outputs/smpl_mesh.json \
  --smplx-preview-json ./outputs/smplx_mesh.json \
  --async-mesh-hz 5.0

# Offline standalone benchmark with adaptive-v7
python -m smpl_0901.benchmark \
  --input ./samples/field/pose3d.jsonl \
  --smpl-dir ./models \
  --solver-profile adaptive-v7 \
  --device cpu \
  --warmup-accepted 10 \
  --report ./outputs/field-v7-cpu.json
```
