# Archived Legacy Solvers (V5 / V6 / V6.1 Learnable-SMPLify)

These modules were superseded by `smpl_0901/adaptive_v7.py` and `smpl_0901/v7_smplx.py` (V7.1):

- `learnable_prior.py`: Neural prior wrapper around `archive/Learnable-SMPLify/src` (`best_ckpt.pth.tar`).
- `adaptive_batched_ik.py`: GPU batched SMPL LBS Joint IK used by V5/V6.
- `adaptive_tracker.py`: Legacy V5 (`adaptive-fast`) tracker.
- `adaptive_tracker_v6.py`: Legacy V6/V6.1 (`adaptive-v6`, `adaptive-v6.1`) tracker.

All production SMPL solving now uses `--solver-profile adaptive-v7` (pure-CPU analytical SMPL HybrIK, ~195 fits/s, 0 GPU contention, proportion-calibrated SMPL-X with zero-GIL async multiprocessing preview, coordinate-invariant orientation guard, and automatic worker-swap recalibration).
