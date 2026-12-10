"""Offline SMPL Bridge throughput measurement; no live inputs or Dashboard.

Run ``python -m smpl_0901.benchmark --help``. Model assets stay external.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import itertools
import json
from pathlib import Path
import random
import statistics
import sys
import time


def distribution(values):
    if not values:
        return {"n": 0, "mean": None, "p50": None, "p95": None, "max": None}
    ordered = sorted(values)
    rank = .95 * (len(ordered) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(ordered) - 1)
    return {"n": len(values), "mean": statistics.mean(values),
            "p50": statistics.median(values),
            "p95": ordered[lo] + (rank - lo) * (ordered[hi] - ordered[lo]),
            "max": max(values)}


def measure(records, bridge, parse, synchronize, *, warmup_accepted,
            pending, unsafe, clock=time.perf_counter):
    """Keep causal input order, count every outcome, fence CUDA around process()."""
    if warmup_accepted < 0:
        raise ValueError("warmup_accepted must be nonnegative")
    total, steady = Counter(), Counter()
    process_ms, accepted_process_ms, internal_fit_ms, parse_ms = [], [], [], []
    accepted = 0
    first_output = None
    started = clock()
    steady_start = started if warmup_accepted == 0 else None
    for index, record in enumerate(records):
        in_steady = steady_start is not None
        total["records"] += 1
        if in_steady:
            steady["records"] += 1
        stamp = clock()
        frame = parse(record, index)
        parsed_ms = (clock() - stamp) * 1000
        synchronize()
        stamp = clock()
        try:
            bridge.process(frame)
            outcome = "accepted"
        except pending:
            outcome = "pending_calibration_or_observation"
        except unsafe:
            outcome = "unsafe_or_held"
        finally:
            synchronize()
        elapsed_ms = (clock() - stamp) * 1000
        total[outcome] += 1
        if in_steady:
            steady[outcome] += 1
            process_ms.append(elapsed_ms)
            parse_ms.append(parsed_ms)
            if outcome == "accepted":
                accepted_process_ms.append(elapsed_ms)
                fit = getattr(bridge, "last_fit_record", None) or {}
                if isinstance(fit.get("fit_elapsed_ms"), (int, float)):
                    internal_fit_ms.append(fit["fit_elapsed_ms"])
        if outcome == "accepted":
            accepted += 1
            if first_output is None:
                first_output = clock() - started
            if accepted == warmup_accepted and steady_start is None:
                steady_start = clock()
    ended = clock()
    seconds = ended - steady_start if steady_start is not None else None
    enough = bool(seconds and steady["records"] and steady["accepted"])
    return {"all_records": dict(total), "steady_records": dict(steady),
            "warmup_accepted_requested": warmup_accepted,
            "input_processing_s": ended - started,
            "first_accepted_after_input_s": first_output,
            "steady_s": seconds,
            "measurement_available": enough,
            "offline_accepted_fits_per_s": steady["accepted"] / seconds if enough else None,
            "offline_processed_records_per_s": steady["records"] / seconds if enough else None,
            "synchronized_process_ms_all_steady_outcomes": distribution(process_ms),
            "synchronized_process_ms_accepted_only": distribution(accepted_process_ms),
            "internal_fit_elapsed_ms_accepted_only": distribution(internal_fit_ms),
            "parse_ms_steady": distribution(parse_ms)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="Saved pose3d.jsonl; original causal order")
    parser.add_argument("--report", type=Path, required=True, help="New JSON report; refuses overwrite")
    parser.add_argument("--smpl-dir", type=Path, required=True)
    parser.add_argument("--device", default="cuda", choices=("cuda", "cpu"))
    parser.add_argument("--solver-profile", default="adaptive-v6.1", choices=("adaptive-v6.1", "adaptive-v7"))
    parser.add_argument("--axis-map", default="x,-y,-z")
    parser.add_argument("--warmup-accepted", type=int, default=10)
    parser.add_argument("--max-records", type=int, default=0, help="0 means all records")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--with-mesh", action="store_true", help="Include SMPL and full SMPL-X preview generation, no file writes")
    parser.add_argument("--learnable-source", type=Path, default=Path(__file__).resolve().parents[1]/"archive/Learnable-SMPLify/src")
    args = parser.parse_args(argv)
    if args.report.exists():
        parser.error("report already exists; choose another filename")
    if args.warmup_accepted < 0 or args.max_records < 0:
        parser.error("warmup-accepted and max-records must be nonnegative")
    if not args.input.is_file():
        parser.error("input JSONL does not exist")
    required_assets = ("smpl/SMPL_NEUTRAL.pkl", "J_regressor_body25.npy")
    if args.solver_profile != "adaptive-v7":
        required_assets = (*required_assets, "best_ckpt.pth.tar")
    for name in required_assets:
        if not (args.smpl_dir/name).is_file():
            parser.error(f"missing model asset: {name}")
    if args.with_mesh and not (args.smpl_dir/"smplx/SMPLX_NEUTRAL.npz").is_file():
        parser.error("--with-mesh requires smplx/SMPLX_NEUTRAL.npz")
    import numpy as np
    import torch
    from . import service
    random.seed(args.seed)
    np.random.seed(args.seed)
    torch.manual_seed(args.seed)
    torch.set_num_threads(1)
    if args.device == "cuda" and not torch.cuda.is_available():
        parser.error("CUDA is unavailable")
    sync = (lambda: torch.cuda.synchronize()) if args.device == "cuda" else (lambda: None)
    options = ["smpl-benchmark", "--smpl-dir", str(args.smpl_dir), "--device", args.device,
               "--solver-profile", args.solver_profile, "--fit-profile", "upper-body",
               "--axis-map", args.axis_map, "--calibration-frames", "30",
               "--missing-joint-hold-frames", "3", "--iterations", "50",
               "--adaptive-seed-iterations", "50", "--learnable-source", str(args.learnable_source),
               "--learnable-checkpoint", str(args.smpl_dir/"best_ckpt.pth.tar"),
               "--max-fit-residual-mm", "100", "--max-twist-deg", "100",
               "--max-delta-deg", "90", "--max-facing-mismatch-deg", "90",
               "--unity-port", "0", "--raw-skeleton-port", "0"]
    if args.with_mesh:
        options += ["--mesh-preview-json", "benchmark-no-write.json", "--mesh-preview-faces", "2400",
                    "--smplx-preview-json", "benchmark-no-write-smplx.json", "--smplx-preview-faces", "20908",
                    "--smplx-model", str(args.smpl_dir/"smplx/SMPLX_NEUTRAL.npz")]
    previous_argv = sys.argv
    try:
        sys.argv = options
        bridge_args = service.parse_args()
    finally:
        sys.argv = previous_argv
    sync()
    started = time.perf_counter()
    bridge = service.Smpl0901Bridge(bridge_args)
    sync()
    initialization_s = time.perf_counter() - started
    try:
        records = service.iter_json_records("jsonl://" + str(args.input.resolve()))
        if args.max_records:
            records = itertools.islice(records, args.max_records)
        result = measure(records, bridge,
            lambda row, i: service.parse_joint_frame(row, units="auto", axis_map=args.axis_map, fallback_id=i),
            sync, warmup_accepted=args.warmup_accepted,
            pending=service.CalibrationPending, unsafe=service.UnsafeFit)
    finally:
        bridge.close()
    hasher = hashlib.sha256()
    with args.input.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
    digest = hasher.hexdigest()
    result.update(initialization_s=initialization_s, input_sha256=digest,
        profile=args.solver_profile, fit_profile="upper-body", axis_map=args.axis_map,
        seed=args.seed, with_mesh=args.with_mesh,
        device=args.device, gpu=torch.cuda.get_device_name(0) if args.device == "cuda" else None,
        python=sys.version, torch_version=torch.__version__, cuda_version=torch.version.cuda,
        numpy_version=np.__version__, core_source_sha256=hashlib.sha256(Path(service.__file__).read_bytes()).hexdigest(),
        scope="Offline Bridge-only, original input order, unlimited replay speed; excludes MVSP, sockets, Dashboard, JSON writes and pacing. Does not include system bridge_status wrapper. process() includes gating/calibration/packing and optional mesh; internal fit timer is narrower. GPU contention must be checked separately.")
    args.report.parent.mkdir(parents=True, exist_ok=True)
    with args.report.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
        stream.write("\n")
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0 if result["measurement_available"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
