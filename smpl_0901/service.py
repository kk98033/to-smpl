"""Live factory-59 joints -> 0901 SMPL -> Unity Protocol V2 bridge.

The input is one JSON object per datagram/line.  Accepted joint fields are:

* ``keypoints_3d`` or dt-pose v1 ``joints``: a [59, 3] array in factory order (body17, LH21, RH21)
* ``keypoint_3d``: a mapping keyed by COCO-WholeBody ids
  (0..16, 91..111, 112..132)

Sources may be JSONL, the legacy metadata+frames JSON, NPZ, stdin, Unix
datagrams, or UDP datagrams. This service deliberately sits after the
teammate's 3-D predictor. It does not receive the CUDA image IPC streams;
those belong to dt-pose's upstream transport/inference service.
"""

from __future__ import annotations

import argparse
import inspect
import json
import socket
import stat
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import numpy as np
from scipy.spatial.transform import Rotation

# Python 3.11+ removed inspect.getargspec, which chumpy 0.70 still imports.
if not hasattr(inspect, "getargspec"):
    inspect.getargspec = inspect.getfullargspec  # type: ignore[attr-defined]

# chumpy (used by the bundled SMPL code) still references removed numpy aliases.
for _name, _value in {
    "bool": bool, "int": int, "float": float, "complex": complex,
    "object": object, "unicode": str, "str": str,
}.items():
    if _name not in np.__dict__:
        setattr(np, _name, _value)

PACKAGE_DIR = Path(__file__).resolve().parent
RELEASE_ROOT = PACKAGE_DIR.parent

FACTORY_IDS = tuple(range(17)) + tuple(range(91, 133))

# Body25 0..14 covers nose, neck, arms, pelvis, hips, knees and ankles. In the
# factory footage the lower body is often occluded, so the upper-body profile
# keeps MidHip plus both hips (8, 9, 12), but excludes knees and ankles. Lower SMPL pose slots are frozen at their
# previous value instead of chasing hallucinated knees and ankles.
FIT_PROFILES = {
    "full": tuple(range(15)),
    "upper-body": tuple(range(10)) + (12,),
}
LOWER_BODY_SMPL_POSE_INDICES = (0, 1, 3, 4, 6, 7, 9, 10)
SPINE_BODY_POSE_INDICES = (2, 5, 8)  # SMPL joints 3, 6, 9
FORWARD_LOCK_BODY_POSE_INDICES = (11, 14, 19, 20)  # neck, head, left/right wrist


@dataclass(frozen=True)
class JointFrame:
    frame_id: int
    timestamp: float
    joints: np.ndarray  # [59,3], meters, SMPL axes
    confidence: np.ndarray  # [59]
    raw_joints: np.ndarray  # [59,3], original input unit and coordinate frame
    input_unit: str
    coordinate_frame: str
    ptp_epoch_ns: int
    ptp_exact: bool


class CausalBodyJointImputer:
    """Carry a missing Body17 observation forward for a short causal window.

    Imputed joints receive zero confidence, so adaptive-fast can keep a finite
    geometry tensor without treating stale coordinates as reliable evidence.
    Hand21 values are deliberately never imputed.
    """

    def __init__(self, max_hold_frames: int = 3) -> None:
        self.max_hold_frames = int(max_hold_frames)
        self.reset()

    def reset(self) -> None:
        self._last_body = np.full((17, 3), np.nan, dtype=np.float32)
        self._age = np.full(17, self.max_hold_frames + 1, dtype=np.int32)

    def fill(
        self, joints: np.ndarray, confidence: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray, tuple[int, ...]]:
        points = np.asarray(joints, dtype=np.float32)
        scores = np.asarray(confidence, dtype=np.float32).reshape(-1)
        if points.shape != (59, 3) or scores.shape != (59,):
            raise ValueError("causal imputer expects joints [59,3] and confidence [59]")
        output = points.copy()
        output_scores = scores.copy()
        self._age = np.minimum(self._age + 1, self.max_hold_frames + 1)
        observed = np.isfinite(points[:17]).all(axis=1)
        self._last_body[observed] = points[:17][observed]
        self._age[observed] = 0
        missing = ~observed
        fillable = (
            missing
            & np.isfinite(self._last_body).all(axis=1)
            & (self._age <= self.max_hold_frames)
        )
        output[:17][fillable] = self._last_body[fillable]
        output_scores[:17][fillable] = 0.0
        return output, output_scores, tuple(np.flatnonzero(fillable).tolist())


class CalibrationPending(RuntimeError):
    """Normal startup state while the fixed-beta window is being collected."""


class UnsafeFit(RuntimeError):
    """Candidate exceeded a safety threshold and must not advance accepted state."""

    def __init__(self, diagnostic: dict[str, object], packet: bytes | None = None) -> None:
        self.diagnostic = diagnostic
        self.packet = packet
        super().__init__(", ".join(diagnostic["reasons"]))


def parse_axis_map(spec: str) -> tuple[tuple[int, float], ...]:
    """Parse e.g. ``x,-y,z`` or ``y,z,x`` into a signed permutation."""
    axes = {"x": 0, "y": 1, "z": 2}
    tokens = [item.strip().lower() for item in spec.split(",")]
    if len(tokens) != 3:
        raise ValueError("axis map must contain three comma-separated axes")
    result: list[tuple[int, float]] = []
    used: set[int] = set()
    for token in tokens:
        sign = -1.0 if token.startswith("-") else 1.0
        name = token.lstrip("+-")
        if name not in axes or axes[name] in used:
            raise ValueError(f"axis map must be a signed x/y/z permutation, got {spec!r}")
        used.add(axes[name])
        result.append((axes[name], sign))
    return tuple(result)


def _ordered_joints(record: dict) -> np.ndarray:
    raw = record.get("keypoints_3d", record.get("points_3d", record.get("joints")))
    if raw is not None:
        if isinstance(raw, list):
            raw = [[float("nan")] * 3 if joint is None else joint for joint in raw]
        points = np.asarray(raw, dtype=np.float32)
        if points.shape == (133, 3):
            points = points[np.asarray(FACTORY_IDS)]
        if points.shape != (59, 3):
            raise ValueError(f"joint array must have shape [59,3] (or [133,3]), got {points.shape}")
        return points

    raw_map = record.get("keypoint_3d")
    if not isinstance(raw_map, dict):
        raise ValueError("missing keypoints_3d/points_3d/joints [59,3] or keypoint_3d mapping")
    missing = [joint_id for joint_id in FACTORY_IDS if str(joint_id) not in raw_map and joint_id not in raw_map]
    if missing:
        raise ValueError(f"keypoint_3d is missing COCO-WholeBody ids {missing[:8]}")
    return np.asarray(
        [raw_map.get(str(joint_id), raw_map.get(joint_id)) for joint_id in FACTORY_IDS],
        dtype=np.float32,
    )


def _confidence(record: dict) -> np.ndarray:
    values = np.ones(59, dtype=np.float32)
    reliable = record.get("reliable")
    if isinstance(reliable, dict):
        values = np.asarray(
            [float(bool(reliable.get(str(i), reliable.get(i, False)))) for i in FACTORY_IDS],
            dtype=np.float32,
        )
    elif reliable is not None:
        candidate = np.asarray(reliable, dtype=np.float32).reshape(-1)
        if candidate.size == 59:
            values = candidate
    # main_predict JSONL does not currently carry `reliable`, but it does carry
    # one reprojection residual per joint. Mirror its production 120 px gate.
    elif record.get("reprojection_errors_px", record.get("reproj_px")) is not None:
        errors = np.asarray(
            record.get("reprojection_errors_px", record.get("reproj_px")),
            dtype=np.float32,
        ).reshape(-1)
        if errors.size == 59:
            values = (np.isfinite(errors) & (errors <= 120.0)).astype(np.float32)
    return np.clip(values, 0.0, 1.0)


def parse_joint_frame(record: dict, *, units: str, axis_map: str, fallback_id: int) -> JointFrame:
    schema = record.get("schema")
    supported_schemas = (None, "factory_59pt_body_hands", "dt-pose.pose3d/v1")
    if schema not in supported_schemas:
        raise ValueError(
            f"unsupported schema {schema!r}; expected factory_59pt_body_hands "
            "or dt-pose.pose3d/v1"
        )
    if schema == "dt-pose.pose3d/v1":
        layout = record.get("layout")
        if layout != "factory59":
            raise ValueError(
                f"dt-pose.pose3d/v1 layout must be factory59, got {layout!r}"
            )
    points = _ordered_joints(record)
    raw_points = points.copy()
    confidence = _confidence(record)
    confidence[~np.isfinite(points).all(axis=1)] = 0.0
    if units == "auto":
        # factory_59pt_dlt_demo's JSONL/NPZ contract is calibration-world mm.
        # dt-pose.pose3d/v1 declares metres in `units`; legacy records declare
        # `_input_units` or retain their historical mm default.
        units = str(record.get("units", record.get("_input_units", "mm"))).lower()
    if units not in ("m", "mm"):
        raise ValueError(f"input units must be m or mm, got {units!r}")
    scale = 0.001 if units == "mm" else 1.0
    points = points * scale
    mapping = parse_axis_map(axis_map)
    points = np.stack([points[:, index] * sign for index, sign in mapping], axis=1)
    frame_id = int(record.get(
        "frame_id", record.get(
            "frame_index", record.get("frameId", record.get("frame", fallback_id))
        )
    ))
    raw_ptp = record.get("ptp_epoch_ns", record.get("timestamp_ns"))
    fallback_timestamp = (
        int(raw_ptp) / 1_000_000_000.0 if raw_ptp is not None else time.time()
    )
    timestamp = float(record.get(
        "timestamp", record.get("timestamp_s", fallback_timestamp)
    ))
    ptp_exact = raw_ptp is not None
    ptp_epoch_ns = (
        int(raw_ptp) if ptp_exact else int(round(timestamp * 1_000_000_000.0))
    )
    coordinate_frame = str(record.get("coordinate_frame", "unknown"))
    return JointFrame(
        frame_id, timestamp, points.astype(np.float32), confidence,
        raw_points.astype(np.float32), units, coordinate_frame, ptp_epoch_ns, ptp_exact,
    )


def body25_from_factory59(points: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Map COCO body17 to OpenPose Body25; return body and both Hand21 arrays."""
    source = np.asarray(points, dtype=np.float32)
    if source.shape != (59, 3):
        raise ValueError(f"expected [59,3], got {source.shape}")
    body = source[:17]
    output = np.zeros((25, 3), dtype=np.float32)
    output[0] = body[0]
    output[1] = (body[5] + body[6]) * 0.5
    output[2], output[3], output[4] = body[6], body[8], body[10]
    output[5], output[6], output[7] = body[5], body[7], body[9]
    output[8] = (body[11] + body[12]) * 0.5
    output[9], output[10], output[11] = body[12], body[14], body[16]
    output[12], output[13], output[14] = body[11], body[13], body[15]
    output[15:19] = body[0]
    output[19:22] = body[15]
    output[22:25] = body[16]
    return output, source[17:38].copy(), source[38:59].copy()


def body25_confidence_from_factory59(confidence: np.ndarray) -> np.ndarray:
    """Map factory COCO-17 confidence to the Body25 joints used by the fitter."""
    source = np.asarray(confidence, dtype=np.float32).reshape(-1)
    if source.shape != (59,):
        raise ValueError(f"expected confidence [59], got {source.shape}")
    body = source[:17]
    output = np.zeros(25, dtype=np.float32)
    output[0] = body[0]
    output[1] = min(body[5], body[6])
    output[2], output[3], output[4] = body[6], body[8], body[10]
    output[5], output[6], output[7] = body[5], body[7], body[9]
    output[8] = min(body[11], body[12])
    output[9], output[10], output[11] = body[12], body[14], body[16]
    output[12], output[13], output[14] = body[11], body[13], body[15]
    return np.clip(output, 0.0, 1.0)


def _json_points(points: np.ndarray) -> list[list[float] | None]:
    values = np.asarray(points, dtype=np.float32)
    return [row.tolist() if np.isfinite(row).all() else None for row in values]


SMPL24_JOINT_NAMES = (
    "pelvis", "left_hip", "right_hip", "spine1", "left_knee",
    "right_knee", "spine2", "left_ankle", "right_ankle", "spine3",
    "left_foot", "right_foot", "neck", "left_collar", "right_collar",
    "head", "left_shoulder", "right_shoulder", "left_elbow",
    "right_elbow", "left_wrist", "right_wrist", "left_hand", "right_hand",
)
BODY25_JOINT_NAMES = (
    "nose", "neck", "right_shoulder", "right_elbow", "right_wrist",
    "left_shoulder", "left_elbow", "left_wrist", "mid_hip", "right_hip",
    "right_knee", "right_ankle", "left_hip", "left_knee", "left_ankle",
    "right_eye", "left_eye", "right_ear", "left_ear", "left_big_toe",
    "left_small_toe", "left_heel", "right_big_toe", "right_small_toe",
    "right_heel",
)
SMPL_PRIMARY_CHILD = {
    1: 4, 2: 5, 3: 6, 4: 7, 5: 8, 6: 9, 7: 10, 8: 11,
    9: 12, 12: 15, 13: 16, 14: 17, 16: 18, 17: 19,
    18: 20, 19: 21, 20: 22, 21: 23,
}


def pose_rotation_diagnostics(
    root_rotvec: np.ndarray,
    body_rotvec: np.ndarray,
    rest_joints: np.ndarray,
    previous_root: np.ndarray | None = None,
    previous_body: np.ndarray | None = None,
) -> dict[str, object]:
    """Report local rotation magnitude, axial twist, and frame-to-frame jump."""
    current = np.concatenate(
        [np.asarray(root_rotvec, dtype=np.float64).reshape(1, 3),
         np.asarray(body_rotvec, dtype=np.float64).reshape(23, 3)]
    )
    rotation_deg = np.degrees(Rotation.from_rotvec(current).magnitude())
    twist_deg: list[float | None] = [None] * 24
    rest = np.asarray(rest_joints, dtype=np.float64)
    quaternions = Rotation.from_rotvec(current).as_quat()
    for joint, child in SMPL_PRIMARY_CHILD.items():
        axis = rest[child] - rest[joint]
        norm = np.linalg.norm(axis)
        if norm < 1e-8:
            continue
        axis /= norm
        quat = quaternions[joint]
        signed = float(np.dot(quat[:3], axis))
        angle = 2.0 * np.arctan2(signed, float(quat[3]))
        angle = (angle + np.pi) % (2.0 * np.pi) - np.pi
        twist_deg[joint] = abs(float(np.degrees(angle)))

    delta_deg: list[float | None] = [None] * 24
    if previous_root is not None and previous_body is not None:
        previous = np.concatenate(
            [np.asarray(previous_root, dtype=np.float64).reshape(1, 3),
             np.asarray(previous_body, dtype=np.float64).reshape(23, 3)]
        )
        delta = Rotation.from_rotvec(previous).inv() * Rotation.from_rotvec(current)
        delta_deg = np.degrees(delta.magnitude()).tolist()

    def worst(
        values: list[float | None] | np.ndarray, *, include_root: bool = True
    ) -> dict[str, object] | None:
        finite = [(index, float(value)) for index, value in enumerate(values)
                  if (include_root or index != 0)
                  and value is not None and np.isfinite(value)]
        if not finite:
            return None
        index, value = max(finite, key=lambda item: item[1])
        return {"index": index, "joint": SMPL24_JOINT_NAMES[index], "deg": value}

    warnings = []
    for index, name in enumerate(SMPL24_JOINT_NAMES):
        reasons = []
        if index != 0 and rotation_deg[index] > 120.0:
            reasons.append("rotation")
        if twist_deg[index] is not None and twist_deg[index] > 75.0:
            reasons.append("twist")
        if delta_deg[index] is not None and delta_deg[index] > 45.0:
            reasons.append("temporal_jump")
        if reasons:
            warnings.append({"index": index, "joint": name, "reasons": reasons})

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


def body_facing_mismatch_deg(body25: np.ndarray, smpl24: np.ndarray) -> float | None:
    """Horizontal angle between observed torso facing and SMPL feet.

    This assumes the input was converted using a proper (determinant +1) axis map.
    """
    body = np.asarray(body25, dtype=np.float64)
    joints = np.asarray(smpl24, dtype=np.float64)
    if body.shape != (25, 3) or joints.shape != (24, 3):
        raise ValueError("facing diagnostic expects Body25 [25,3] and SMPL24 [24,3]")
    torso = np.cross(body[5] - body[2], (body[2] + body[5]) * 0.5 - body[8])
    feet = ((joints[10] - joints[7]) + (joints[11] - joints[8])) * 0.5
    torso[1] = 0.0
    feet[1] = 0.0
    denominator = float(np.linalg.norm(torso) * np.linalg.norm(feet))
    if denominator < 1e-8:
        return None
    cosine = float(np.clip(np.dot(torso, feet) / denominator, -1.0, 1.0))
    return float(np.degrees(np.arccos(cosine)))


def unsafe_fit_reasons(
    residual_mm: float,
    pose_diagnostics: dict[str, object],
    *,
    max_residual_mm: float,
    max_twist_deg: float,
    max_delta_deg: float,
    facing_mismatch_deg: float | None = None,
    max_facing_mismatch_deg: float = 0.0,
) -> list[str]:
    """Return machine-readable reasons for holding a pathological candidate."""
    reasons: list[str] = []
    if max_residual_mm > 0 and residual_mm > max_residual_mm:
        reasons.append(f"fit_residual>{max_residual_mm:g}mm")
    worst_twist = pose_diagnostics.get("worst_twist")
    if (
        max_twist_deg > 0
        and isinstance(worst_twist, dict)
        and float(worst_twist["deg"]) > max_twist_deg
    ):
        reasons.append(f"twist>{max_twist_deg:g}deg")
    worst_delta = pose_diagnostics.get("worst_delta")
    if (
        max_delta_deg > 0
        and isinstance(worst_delta, dict)
        and float(worst_delta["deg"]) > max_delta_deg
    ):
        reasons.append(f"delta>{max_delta_deg:g}deg")
    if (
        max_facing_mismatch_deg > 0
        and facing_mismatch_deg is not None
        and facing_mismatch_deg > max_facing_mismatch_deg
    ):
        reasons.append(f"facing_mismatch>{max_facing_mismatch_deg:g}deg")
    return reasons


def compact_mesh_preview_topology(
    vertices: np.ndarray, faces: np.ndarray, max_faces: int
) -> tuple[np.ndarray, np.ndarray]:
    """Build a connected lightweight mesh with vertex-cluster decimation."""
    template = np.asarray(vertices, dtype=np.float32)
    source = np.asarray(faces, dtype=np.int32)
    if template.ndim != 2 or template.shape[1] != 3:
        raise ValueError(f"SMPL vertices must have shape [V,3], got {template.shape}")
    if source.ndim != 2 or source.shape[1] != 3:
        raise ValueError(f"SMPL faces must have shape [F,3], got {source.shape}")
    if max_faces <= 0:
        raise ValueError("mesh preview face count must be positive")
    if source.min() < 0 or source.max() >= len(template):
        raise ValueError("SMPL face index is outside the vertex array")

    # A budget at or above the source face count means "keep the licensed
    # model exactly". Besides avoiding needless work, this is important for
    # SMPL-X: spatial vertex clustering can merge the inner surfaces of two
    # nearby limbs even though they are unrelated in the source topology.
    if max_faces >= len(source):
        used_vertices = np.unique(source.reshape(-1)).astype(np.int32)
        reverse = np.full(len(template), -1, dtype=np.int32)
        reverse[used_vertices] = np.arange(len(used_vertices), dtype=np.int32)
        return used_vertices, reverse[source].astype(np.int32)

    lower = template.min(axis=0)
    extent = np.maximum(template.max(axis=0) - lower, 1e-6)
    best: tuple[np.ndarray, np.ndarray] | None = None
    best_count = -1
    for resolution in range(2, 65):
        cells = np.floor((template - lower) / extent * resolution).astype(np.int32)
        _, representative, inverse = np.unique(
            cells, axis=0, return_index=True, return_inverse=True
        )
        mapped = inverse[source]
        mapped = mapped[
            (mapped[:, 0] != mapped[:, 1])
            & (mapped[:, 1] != mapped[:, 2])
            & (mapped[:, 0] != mapped[:, 2])
        ]
        if not len(mapped):
            continue
        _, unique_rows = np.unique(np.sort(mapped, axis=1), axis=0, return_index=True)
        mapped = mapped[np.sort(unique_rows)]
        if len(mapped) <= max_faces and len(mapped) > best_count:
            used, compact = np.unique(mapped.reshape(-1), return_inverse=True)
            best = (
                representative[used].astype(np.int32),
                compact.reshape(-1, 3).astype(np.int32),
            )
            best_count = len(mapped)

    if best is None:
        raise ValueError("could not build a non-empty SMPL mesh preview")
    return best


def expand_vertex_region_to_faces(
    faces: np.ndarray,
    vertex_seed: np.ndarray,
    rings: int = 2,
) -> np.ndarray:
    """Return faces touching a vertex region plus adjacent topology rings."""
    source = np.asarray(faces, dtype=np.int32)
    selected_vertices = np.asarray(vertex_seed, dtype=bool).reshape(-1).copy()
    if source.ndim != 2 or source.shape[1] != 3:
        raise ValueError("faces must have shape [F,3]")
    if source.min() < 0 or source.max() >= len(selected_vertices):
        raise ValueError("face index is outside vertex_seed")
    if rings < 0:
        raise ValueError("rings must be non-negative")
    selected_faces = np.any(selected_vertices[source], axis=1)
    for _ in range(rings):
        selected_vertices[source[selected_faces].reshape(-1)] = True
        selected_faces |= np.any(selected_vertices[source], axis=1)
    return selected_faces


def compact_mesh_preview_preserving_faces(
    vertices: np.ndarray,
    faces: np.ndarray,
    max_faces: int,
    preserve_face: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Decimate the body while retaining selected small-detail faces exactly."""
    source = np.asarray(faces, dtype=np.int32)
    preserve = np.asarray(preserve_face, dtype=bool).reshape(-1)
    if len(preserve) != len(source):
        raise ValueError("preserve_face must contain one flag per source face")
    exact_faces = source[preserve]
    if len(exact_faces) >= max_faces:
        raise ValueError(
            f"max_faces={max_faces} cannot retain {len(exact_faces)} exact faces"
        )
    body_vertices, body_faces = compact_mesh_preview_topology(
        vertices, source[~preserve], max_faces - len(exact_faces)
    )
    body_original_faces = body_vertices[body_faces]
    used_vertices = np.unique(
        np.concatenate((body_vertices, exact_faces.reshape(-1)))
    ).astype(np.int32)
    reverse = np.full(len(vertices), -1, dtype=np.int32)
    reverse[used_vertices] = np.arange(len(used_vertices), dtype=np.int32)
    combined_faces = np.concatenate(
        (reverse[body_original_faces], reverse[exact_faces]), axis=0
    )
    return used_vertices, combined_faces.astype(np.int32)


def write_json_atomic(path: Path, record: dict[str, object]) -> None:
    """Replace a latest-only JSON snapshot without exposing partial writes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(record, allow_nan=False), encoding="utf-8")
    temporary.replace(path)


def iter_json_records(uri: str, *, max_datagram: int = 1 << 20) -> Iterator[dict]:
    """Yield records from sockets, stdin, main_predict JSON/JSONL, or NPZ."""
    if uri == "stdin://":
        for line in sys.stdin:
            if line.strip():
                yield json.loads(line)
        return
    if uri.startswith("jsonl://"):
        path = Path(uri[len("jsonl://"):])
        with path.open("r", encoding="utf-8") as stream:
            for line in stream:
                if line.strip():
                    yield json.loads(line)
        return
    if uri.startswith("json://"):
        path = Path(uri[len("json://"):])
        container = json.loads(path.read_text(encoding="utf-8"))
        metadata = container.get("metadata", {}) if isinstance(container, dict) else {}
        input_units = metadata.get("unit") if isinstance(metadata, dict) else None
        frames = container.get("frames", container) if isinstance(container, dict) else container
        if isinstance(frames, dict):
            ordered = sorted(frames.items(), key=lambda item: int(item[0]))
            records = []
            for frame_id, value in ordered:
                record = dict(value)
                record.setdefault("frame_id", int(frame_id))
                records.append(record)
        elif isinstance(frames, list):
            records = frames
        else:
            records = [container]
        for value in records:
            record = dict(value)
            if input_units:
                record["_input_units"] = input_units
            yield record
        return
    if uri.startswith("npz://"):
        path = Path(uri[len("npz://"):])
        with np.load(path, allow_pickle=False) as data:
            key = "keypoints_3d_smoothed" if "keypoints_3d_smoothed" in data else "keypoints_3d"
            points = np.asarray(data[key])
            reproj = np.asarray(data["reprojection_errors_px"]) if "reprojection_errors_px" in data else None
            view_counts = np.asarray(data["triangulation_view_counts"]) if "triangulation_view_counts" in data else None
            for index, joints in enumerate(points):
                record = {
                    "frame_index": index,
                    "schema": "factory_59pt_body_hands",
                    "keypoints_3d": joints.tolist(),
                }
                if reproj is not None:
                    record["reprojection_errors_px"] = reproj[index].tolist()
                if view_counts is not None:
                    record["reliable"] = (
                        np.isfinite(joints).all(axis=1)
                        & (view_counts[index] >= 2)
                        & (np.isfinite(reproj[index]) & (reproj[index] <= 120.0) if reproj is not None else True)
                    ).tolist()
                yield record
        return
    if uri.startswith("udp://"):
        host_port = uri[len("udp://"):]
        host, port_text = host_port.rsplit(":", 1)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind((host, int(port_text)))
            while True:
                payload, _ = receiver.recvfrom(max_datagram)
                # Fitting may be slower than the camera. Discard queued stale
                # poses and process the newest complete datagram available.
                receiver.setblocking(False)
                try:
                    while True:
                        payload, _ = receiver.recvfrom(max_datagram)
                except BlockingIOError:
                    pass
                finally:
                    receiver.setblocking(True)
                yield json.loads(payload.decode("utf-8"))
    elif uri.startswith("unix://"):
        path = Path(uri[len("unix://"):])
        if path.exists():
            mode = path.stat().st_mode
            if not stat.S_ISSOCK(mode):
                raise RuntimeError(f"refusing to replace non-socket path: {path}")
            path.unlink()
        path.parent.mkdir(parents=True, exist_ok=True)
        receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            receiver.bind(str(path))
            while True:
                payload = receiver.recv(max_datagram)
                receiver.setblocking(False)
                try:
                    while True:
                        payload = receiver.recv(max_datagram)
                except BlockingIOError:
                    pass
                finally:
                    receiver.setblocking(True)
                yield json.loads(payload.decode("utf-8"))
        finally:
            receiver.close()
            if path.exists() and stat.S_ISSOCK(path.stat().st_mode):
                path.unlink()
    else:
        raise ValueError(
            "input URI must start with unix://, udp://, json://, jsonl://, npz://, or be stdin://"
        )


def default_smpl_dir() -> Path:
    return RELEASE_ROOT / "models"


def default_learnable_source() -> Path:
    candidates = (
        RELEASE_ROOT / "archive" / "Learnable-SMPLify" / "src",
        Path("/opt/to-smpl/archive/Learnable-SMPLify/src"),
        Path.cwd() / "archive" / "Learnable-SMPLify" / "src",
    )
    return next((path for path in candidates if path.exists()), candidates[0])


class Smpl0901Bridge:
    def __init__(self, args: argparse.Namespace) -> None:
        import torch
        from .model import load_smpl_body25

        self.torch = torch
        self.args = args
        self.device = torch.device(args.device)
        self.smpl_layer, self.regressor = load_smpl_body25(args.smpl_dir, self.device)
        with torch.no_grad():
            self.rest_joints = (
                self.smpl_layer.J_regressor @ self.smpl_layer.v_template
            ).detach().cpu().numpy()
        self.fixed_betas = None
        self.calibration: list[np.ndarray] = []
        self.prev_root = None
        self.prev_body = None
        self.prev_translation = None
        self.previous_prediction = None
        self.adaptive_tracker = None
        self.last_adaptive_metadata = None
        self.pelvis_anchor = None
        self.last_input_ptp_ns = None
        self.consecutive_unsafe = 0
        self.joint_imputer = CausalBodyJointImputer(
            getattr(args, "missing_joint_hold_frames", 3)
        )
        self.v6_input_adapter = None
        self.last_v61_input_metadata = None
        if args.solver_profile == "adaptive-v6":
            from .pkssm_v6 import RegionalJointStateEstimator
            self.v6_input_adapter = RegionalJointStateEstimator()
        elif args.solver_profile == "adaptive-v6.1":
            from .pkssm_v61 import OrientationAnatomyStateEstimator
            self.v6_input_adapter = OrientationAnatomyStateEstimator()
        elif args.solver_profile == "adaptive-v7":
            from .adaptive_v7 import SubjectChangeMonitor, V7OrientationEstimator
            self.v6_input_adapter = V7OrientationEstimator()
            self.subject_monitor = SubjectChangeMonitor(
                absent_seconds=float(getattr(args, "recalibrate_after_absent_s", 5.0)),
                reentry_ratio=float(getattr(args, "recalibrate_reentry_ratio", 0.08)),
                drift_ratio=float(getattr(args, "recalibrate_drift_ratio", 0.14)),
                drift_frames=int(getattr(args, "recalibrate_drift_frames", 45)),
            )
        else:
            self.subject_monitor = None
        if not hasattr(self, "subject_monitor"):
            self.subject_monitor = None
        self._v7_seed_tracker = None
        self.recalibration_count = 0
        self.last_subject_change_reason: str | None = None
        self.async_mesh_worker = None
        self._mesh_faces_list = None
        self._mesh_face_joints_list = None
        self._smplx_faces_list = None
        self._smplx_face_joints_list = None
        self.neural_prior = None
        if args.solver_profile in ("adaptive-fast", "adaptive-v6", "adaptive-v6.1"):
            from .learnable_prior import LearnableSmplifyPrior
            self.neural_prior = LearnableSmplifyPrior(
                args.learnable_source, args.learnable_checkpoint,
                args.smpl_dir, self.device,
            )
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.packet_recorder = None
        if args.record_unity_packets is not None:
            from .unity_fake_sender import UnityPacketRecorder
            self.packet_recorder = UnityPacketRecorder(args.record_unity_packets)
        elif args.dashboard_recording_control is not None:
            from .unity_fake_sender import ControlledUnityPacketRecorder
            self.packet_recorder = ControlledUnityPacketRecorder(
                args.dashboard_recording_control
            )
        self.raw_destination = (
            args.raw_skeleton_host or args.unity_host, args.raw_skeleton_port
        ) if args.raw_skeleton_port else None
        self.last_fit_record: dict[str, object] | None = None
        self.last_mesh_record: dict[str, object] | None = None
        self.mesh_vertex_indices: np.ndarray | None = None
        self.mesh_vertex_indices_torch = None
        self.mesh_faces: np.ndarray | None = None
        self.mesh_face_joints: np.ndarray | None = None
        if args.mesh_preview_json is not None:
            vertex_indices, compact_faces = compact_mesh_preview_topology(
                self.smpl_layer.v_template.detach().cpu().numpy(),
                np.asarray(self.smpl_layer.faces),
                args.mesh_preview_faces,
            )
            self.mesh_vertex_indices = vertex_indices
            self.mesh_vertex_indices_torch = torch.tensor(
                vertex_indices, dtype=torch.long, device=self.device
            )
            self.mesh_faces = compact_faces
            compact_weights = (
                self.smpl_layer.lbs_weights[self.mesh_vertex_indices_torch]
                .detach().cpu().numpy()
            )
            self.mesh_face_joints = np.argmax(
                compact_weights[compact_faces].mean(axis=1), axis=1
            ).astype(np.int32)
            self._mesh_faces_list = self.mesh_faces.tolist()
            self._mesh_face_joints_list = self.mesh_face_joints.tolist()
        self.smplx_preview = None
        self.last_smplx_record: dict[str, object] | None = None
        self.smplx_vertex_indices_torch = None
        self.smplx_faces: np.ndarray | None = None
        self.smplx_face_joints: np.ndarray | None = None
        self.smplx_topology: str | None = None
        if args.smplx_preview_json is not None:
            if args.solver_profile == "adaptive-v7":
                from .v7_smplx import V7SmplXPreview
                self.smplx_preview = V7SmplXPreview(
                    args.smplx_model, self.device,
                    surface_retarget=args.smplx_surface_retarget,
                )
            else:
                from .smplx_preview import SmplXPreview
                self.smplx_preview = SmplXPreview(
                    args.smplx_model, self.device, beta_scale=args.smplx_beta_scale,
                    surface_retarget=args.smplx_surface_retarget,
                )
            full_weights = self.smplx_preview.model.lbs_weights.detach().cpu().numpy()
            full_faces = self.smplx_preview.faces
            hand_influence = (
                full_weights[:, 20:22].sum(axis=1)
                + full_weights[:, 25:55].sum(axis=1)
            )
            preserve_hands = expand_vertex_region_to_faces(
                full_faces, hand_influence > 0.01, rings=2
            )
            vertex_indices, compact_faces = compact_mesh_preview_preserving_faces(
                self.smplx_preview.model.v_template.detach().cpu().numpy(),
                full_faces,
                args.smplx_preview_faces,
                preserve_hands,
            )
            self.smplx_vertex_indices_torch = torch.tensor(
                vertex_indices, dtype=torch.long, device=self.device
            )
            self.smplx_faces = compact_faces
            self.smplx_topology = (
                "official_full_topology"
                if args.smplx_preview_faces >= len(full_faces)
                else "clustered_body_official_hands_two_wrist_rings"
            )
            compact_weights = (
                self.smplx_preview.model.lbs_weights[self.smplx_vertex_indices_torch]
                .detach().cpu().numpy()
            )
            self.smplx_face_joints = np.argmax(
                compact_weights[compact_faces].mean(axis=1), axis=1
            ).astype(np.int32)
            self._smplx_faces_list = self.smplx_faces.tolist()
            self._smplx_face_joints_list = self.smplx_face_joints.tolist()

        async_hz = float(getattr(args, "async_mesh_hz", 0.0))
        if (
            args.solver_profile == "adaptive-v7"
            and async_hz > 0.0
            and (args.mesh_preview_json is not None or args.smplx_preview_json is not None)
        ):
            from .v7_smplx import AsyncMeshPreviewProcess
            self.async_mesh_worker = AsyncMeshPreviewProcess(
                sys_paths=list(sys.path),
                smpl_dir=str(args.smpl_dir),
                smplx_model=str(args.smplx_model) if args.smplx_model else None,
                smpl_mesh_path=str(args.mesh_preview_json) if args.mesh_preview_json else None,
                smpl_faces=self.mesh_faces,
                smpl_face_joints=self.mesh_face_joints,
                smpl_vidx=self.mesh_vertex_indices,
                smplx_mesh_path=str(args.smplx_preview_json) if args.smplx_preview_json else None,
                smplx_faces=self.smplx_faces,
                smplx_face_joints=self.smplx_face_joints,
                smplx_vidx=(
                    self.smplx_vertex_indices_torch.detach().cpu().numpy()
                    if self.smplx_vertex_indices_torch is not None else None
                ),
                smplx_topology=self.smplx_topology or "",
                surface_retarget=str(args.smplx_surface_retarget),
                fit_profile=args.fit_profile,
                max_hz=async_hz,
            )
            # Detach sync generation so main 30 FPS solver never stalls
            self.mesh_faces = None
            self.mesh_vertex_indices_torch = None
            self.smplx_preview = None
            self.smplx_faces = None

    def close(self) -> None:
        if self.async_mesh_worker is not None:
            self.async_mesh_worker.close()
        if self.packet_recorder is not None:
            self.packet_recorder.close()
        self.sock.close()

    def _reset_temporal_fit(self, *, reset_anchor: bool, reason: str) -> None:
        """Drop causal solver state while retaining the calibrated body shape.

        PK-SSM can explicitly re-initialize after an occlusion and Fake Sender
        can rewind PTP at a loop boundary. Neither event should force the
        adaptive solver to keep comparing a new track with an unrelated old
        pose. Fixed betas survive because they describe the same subject.
        """
        self.prev_root = None
        self.prev_body = None
        self.prev_translation = None
        self.previous_prediction = None
        self.adaptive_tracker = None
        self.last_adaptive_metadata = None
        self.consecutive_unsafe = 0
        joint_imputer = getattr(self, "joint_imputer", None)
        if joint_imputer is not None:
            joint_imputer.reset()
        v6_input_adapter = getattr(self, "v6_input_adapter", None)
        if v6_input_adapter is not None:
            v6_input_adapter.reset()
        if reset_anchor:
            self.pelvis_anchor = None
        print(f"[bridge] temporal fit reset: {reason}", flush=True)

    def _observe_stream_timestamp(self, timestamp_ns: int) -> None:
        current = int(timestamp_ns)
        previous = self.last_input_ptp_ns
        if previous is not None and current <= previous:
            self._reset_temporal_fit(
                reset_anchor=True,
                reason=f"PTP rewind/non-monotonic timestamp {previous} -> {current}",
            )
        self.last_input_ptp_ns = current

    def _calibrate(self, timestamp_ns: int | None = None) -> None:
        from .fixed_betas_fitter import estimate_fixed_betas

        target = self.torch.tensor(np.stack(self.calibration), dtype=self.torch.float32, device=self.device)
        self.fixed_betas = estimate_fixed_betas(
            self.smpl_layer, self.regressor, target,
            iterations=self.args.calibration_iterations,
            joint_indices=FIT_PROFILES[self.args.fit_profile],
            beta_limit=self.args.beta_limit,
        )
        print(f"[bridge] calibration complete; fixed betas={self.fixed_betas.cpu().numpy().round(3).tolist()}")
        if self.args.solver_profile == "adaptive-v7":
            from .adaptive_v7 import AdaptiveV7Tracker
            self._v7_seed_tracker = AdaptiveV7Tracker(
                self.smpl_layer, self.regressor, self.fixed_betas,
                compute_vertices=bool(self.mesh_faces is not None),
            )
            if self.subject_monitor is not None:
                self.subject_monitor.set_baseline(self.calibration, timestamp_ns=timestamp_ns)
            if self.smplx_preview is not None and hasattr(self.smplx_preview, "calibrate_from_body25"):
                self.smplx_preview.calibrate_from_body25(self.calibration)
            if self.async_mesh_worker is not None:
                self.async_mesh_worker.calibrate(self.calibration)

    def _initialize_adaptive_tracker(
        self, target_np: np.ndarray, timestamp_ns: int, result, pred_smpl24: np.ndarray
    ) -> None:
        if (
            self.args.solver_profile not in ("adaptive-fast", "adaptive-v6", "adaptive-v6.1", "adaptive-v7")
            or self.adaptive_tracker is not None
        ):
            return
        if self.args.solver_profile == "adaptive-v7":
            if self._v7_seed_tracker is None:
                from .adaptive_v7 import AdaptiveV7Tracker
                self._v7_seed_tracker = AdaptiveV7Tracker(
                    self.smpl_layer, self.regressor, self.fixed_betas,
                    compute_vertices=bool(self.mesh_faces is not None),
                )
            self.adaptive_tracker = self._v7_seed_tracker
            self.adaptive_tracker.initialize(
                target_np, timestamp_ns, result.root_orient,
                result.body_pose, result.translation, pred_smpl24,
            )
            return
        if self.args.solver_profile in ("adaptive-v6", "adaptive-v6.1"):
            from .adaptive_tracker_v6 import AdaptiveV6Tracker as TrackerClass
        else:
            from .adaptive_tracker import AdaptiveFastTracker as TrackerClass
        self.adaptive_tracker = TrackerClass(
            self.smpl_layer, self.regressor, self.fixed_betas, self.neural_prior,
            og_stride=self.args.adaptive_og_stride,
            coherence_threshold=self.args.adaptive_coherence_threshold,
            speed_threshold=self.args.adaptive_speed_threshold,
            medium_steps=self.args.adaptive_medium_steps,
            high_steps=self.args.adaptive_high_steps,
        )
        self.adaptive_tracker.initialize(
            target_np, timestamp_ns, result.root_orient,
            result.body_pose, result.translation, pred_smpl24,
        )

    def process(self, frame: JointFrame) -> tuple[bytes, float]:
        from .fixed_betas_fitter import fit_fixed_betas_soft_target
        from .frame0_initializer import analytical_root_seed
        from .protocol_v2 import wrist_local_hand
        from .protocol_v2_udp import pack_protocol_v2_frame

        self._observe_stream_timestamp(frame.ptp_epoch_ns)
        input_joints = frame.joints
        input_confidence = frame.confidence
        imputed_factory59_joints: tuple[int, ...] = ()
        stale_factory59_joints: tuple[int, ...] = ()
        rejected_outlier_factory59_joints: tuple[int, ...] = ()
        if self.args.solver_profile in ("adaptive-v6", "adaptive-v6.1", "adaptive-v7"):
            completed = self.v6_input_adapter.update(
                frame.joints, frame.confidence, frame.ptp_epoch_ns
            )
            input_joints = completed.joints
            input_confidence = completed.confidence
            imputed_factory59_joints = completed.predicted
            stale_factory59_joints = completed.stale
            rejected_outlier_factory59_joints = completed.rejected_outliers
            if self.args.solver_profile in ("adaptive-v6.1", "adaptive-v7"):
                self.last_v61_input_metadata = {
                    "ready": bool(completed.ready),
                    "stable_streak": int(completed.stable_streak),
                    "corrected_left_right": bool(completed.corrected_left_right),
                    "rejected_regions": list(completed.rejected_regions),
                    "orientation_jump_deg": completed.orientation_jump_deg,
                    "shoulder_jump_deg": completed.shoulder_jump_deg,
                }
                if not completed.ready:
                    if self.subject_monitor is not None:
                        self.subject_monitor.observe_missing(frame.ptp_epoch_ns)
                    raise CalibrationPending(
                        "V6.1 waiting for stable orientation/anatomy: "
                        f"{completed.stable_streak}/{self.v6_input_adapter.stable_frames}"
                    )
        elif (
            self.args.solver_profile == "adaptive-fast"
            and self.joint_imputer.max_hold_frames > 0
        ):
            input_joints, input_confidence, imputed_factory59_joints = (
                self.joint_imputer.fill(frame.joints, frame.confidence)
            )
        body25, left_hand, right_hand = body25_from_factory59(input_joints)
        body25_conf = body25_confidence_from_factory59(input_confidence)
        selected = FIT_PROFILES[self.args.fit_profile]
        missing_body25 = [
            int(index) for index in selected
            if not np.isfinite(body25[index]).all()
        ]
        low_confidence_body25 = [
            int(index) for index in selected
            if body25_conf[index] < self.args.min_confidence
        ] if self.args.solver_profile == "quality" else []
        if missing_body25 or low_confidence_body25:
            if self.subject_monitor is not None:
                self.subject_monitor.observe_missing(frame.ptp_epoch_ns)
            raise ValueError(
                f"{self.args.fit_profile} input rejected: "
                f"missing Body25 joints={missing_body25}, "
                f"low-confidence Body25 joints={low_confidence_body25}; "
                "holding the last Unity pose"
            )

        pelvis_world = body25[8].copy()
        if self.pelvis_anchor is None:
            self.pelvis_anchor = pelvis_world.copy()
        anchored_root = pelvis_world - self.pelvis_anchor
        target_np = body25 - pelvis_world

        # Automatic factory worker-swap body recalibration (adaptive-v7)
        if self.fixed_betas is not None and self.subject_monitor is not None:
            recal_reason, seed_frames = self.subject_monitor.observe_valid(
                target_np, frame.ptp_epoch_ns
            )
            if recal_reason is not None:
                self.recalibration_count += 1
                self.last_subject_change_reason = recal_reason
                print(
                    f"[bridge] subject change detected ({recal_reason}); "
                    f"recalibrating SMPL/SMPL-X body shape (#{self.recalibration_count})",
                    flush=True,
                )
                self.prev_root = None
                self.prev_body = None
                self.prev_translation = None
                self.previous_prediction = None
                self.adaptive_tracker = None
                self._v7_seed_tracker = None
                self.consecutive_unsafe = 0
                self.pelvis_anchor = pelvis_world.copy()
                anchored_root = pelvis_world - self.pelvis_anchor
                self.calibration = list(seed_frames[-self.args.calibration_frames:])
                if len(self.calibration) >= self.args.calibration_frames:
                    self._calibrate(timestamp_ns=frame.ptp_epoch_ns)
                else:
                    self.fixed_betas = None
                    raise CalibrationPending(
                        f"recalibrating new subject {len(self.calibration)}/{self.args.calibration_frames}"
                    )

        if self.fixed_betas is None:
            self.calibration.append(target_np)
            if len(self.calibration) < self.args.calibration_frames:
                raise CalibrationPending(
                    f"calibrating {len(self.calibration)}/{self.args.calibration_frames}"
                )
            self._calibrate(timestamp_ns=frame.ptp_epoch_ns)

        previous_root_np = (
            None if self.prev_root is None
            else self.prev_root.detach().cpu().numpy().reshape(3)
        )
        previous_body_np = (
            None if self.prev_body is None
            else self.prev_body.detach().cpu().numpy().reshape(23, 3)
        )
        self.last_adaptive_metadata = None
        if self.args.solver_profile == "adaptive-v7":
            if self.prev_root is not None and self.adaptive_tracker is not None:
                result, self.last_adaptive_metadata = self.adaptive_tracker.step(
                    target_np, body25_conf, frame.ptp_epoch_ns,
                    self.prev_root, self.prev_body, self.prev_translation,
                    self.previous_prediction,
                    left_hand=left_hand, right_hand=right_hand,
                )
            else:
                if self._v7_seed_tracker is None:
                    from .adaptive_v7 import AdaptiveV7Tracker
                    self._v7_seed_tracker = AdaptiveV7Tracker(
                        self.smpl_layer, self.regressor, self.fixed_betas,
                        compute_vertices=bool(self.mesh_faces is not None),
                    )
                result = self._v7_seed_tracker.solve_seed_analytical(
                    target_np, left_hand=left_hand, right_hand=right_hand
                )
        elif self.args.solver_profile in ("adaptive-fast", "adaptive-v6", "adaptive-v6.1") and self.prev_root is not None:
            result, self.last_adaptive_metadata = self.adaptive_tracker.step(
                target_np, body25_conf, frame.ptp_epoch_ns,
                self.prev_root, self.prev_body, self.prev_translation,
                self.previous_prediction,
            )
        else:
            target = self.torch.tensor(
                target_np[None], dtype=self.torch.float32, device=self.device
            )
            if self.prev_root is None:
                root_np = analytical_root_seed(target_np)
                init_root = self.torch.tensor(
                    root_np[None], dtype=self.torch.float32, device=self.device
                )
            else:
                init_root = self.prev_root
            iterations = (
                self.args.adaptive_seed_iterations
                if self.args.solver_profile in ("adaptive-fast", "adaptive-v6", "adaptive-v6.1") else self.args.iterations
            )
            result = fit_fixed_betas_soft_target(
                self.smpl_layer, self.regressor, target, self.fixed_betas, init_root,
                init_body=self.prev_body, init_translation=self.prev_translation,
                iterations=iterations, joint_indices=selected,
                endpoint_weight=self.args.endpoint_weight,
                torso_normal_weight=self.args.torso_weight,
                spine_stability_weight=self.args.spine_stability_weight,
                spine_pose_indices=SPINE_BODY_POSE_INDICES,
                body_facing_weight=self.args.body_facing_weight,
                temporal_smooth_weight=self.args.temporal_weight,
                prev_body_pose=self.prev_body, use_huber=self.args.robust_huber,
                joint_weights=self.torch.tensor(
                    body25_conf[None], dtype=self.torch.float32, device=self.device
                ),
                frozen_pose_indices=(
                    LOWER_BODY_SMPL_POSE_INDICES
                    if self.args.fit_profile == "upper-body" else ()
                ),
                zero_pose_indices=FORWARD_LOCK_BODY_POSE_INDICES,
            )
        pose = np.zeros(156, dtype=np.float32)
        root = result.root_orient[0].cpu().numpy()
        body = result.body_pose[0].reshape(23, 3).cpu().numpy()
        if self.args.solver_profile == "adaptive-v7":
            from .adaptive_v7 import fast_pose_diagnostics
            pose_diagnostics = fast_pose_diagnostics(
                root, body, self.rest_joints, previous_root_np, previous_body_np
            )
        else:
            pose_diagnostics = pose_rotation_diagnostics(
                root, body, self.rest_joints, previous_root_np, previous_body_np
            )
        pose[:3] = root
        pose[3:66] = body[:21].reshape(-1)

        left_local, left_conf, left_ok = wrist_local_hand(
            left_hand, frame.confidence[17:38], side="left"
        )
        right_local, right_conf, right_ok = wrist_local_hand(
            right_hand, frame.confidence[38:59], side="right"
        )
        pred_body25 = result.pred_body25[0].cpu().numpy()
        pred_smpl24 = result.pred_smpl24[0].cpu().numpy()
        residuals = np.full(25, np.nan, dtype=np.float32)
        residuals[list(selected)] = (
            np.linalg.norm(pred_body25[list(selected)] - target_np[list(selected)], axis=1)
            * 1000.0
        )
        residual = float(result.residual_mm[0].cpu())
        worst_target_index = max(
            selected, key=lambda index: float(residuals[index])
        )
        worst_target_joint = {
            "index": int(worst_target_index),
            "joint": BODY25_JOINT_NAMES[worst_target_index],
            "mm": float(residuals[worst_target_index]),
        }
        torso_deg = float(result.torso_orientation_deg[0].cpu())
        facing_mismatch_deg = body_facing_mismatch_deg(target_np, pred_smpl24)
        safety_reasons = unsafe_fit_reasons(
            residual,
            pose_diagnostics,
            max_residual_mm=self.args.max_fit_residual_mm,
            max_twist_deg=self.args.max_twist_deg,
            max_delta_deg=self.args.max_delta_deg,
            facing_mismatch_deg=facing_mismatch_deg,
            max_facing_mismatch_deg=self.args.max_facing_mismatch_deg,
        )
        if (
            self.args.solver_profile in ("adaptive-v6", "adaptive-v6.1", "adaptive-v7")
            and self.last_adaptive_metadata is not None
        ):
            # V6 already gates torso and both arms independently. A bad arm
            # must not reject an otherwise valid torso or opposite arm.
            updates = self.last_adaptive_metadata.region_updates
            safety_reasons = [] if any(updates.values()) else ["regional_gate:no_update"]
        if safety_reasons:
            self.consecutive_unsafe += 1
        else:
            self.consecutive_unsafe = 0
        reinitialize_after = int(getattr(
            self.args, "reinitialize_after_rejections", 8
        ))
        reinitialize_next = bool(
            safety_reasons
            and reinitialize_after > 0
            and self.consecutive_unsafe >= reinitialize_after
        )
        input_score = float(np.mean(input_confidence))
        packet_frame = {
            "protocolVersion": 2,
            "frameId": frame.frame_id,
            "body": {
                # RootMotionDriver expects displacement from the stream's first
                # valid pelvis, not an absolute camera/world coordinate.
                "rootPosition": anchored_root.tolist(),
                "pelvisWorld": pelvis_world.tolist(),
                "rootRotation": Rotation.from_rotvec(root).as_quat().astype(np.float32).tolist(),
                "rootConfidence": float(np.mean(body25_conf[list(selected)])),
                "pose": pose.tolist(),
            },
            "hands": {
                "leftLocalJoints": left_local.reshape(-1).tolist(),
                "leftConfidence": (left_conf if left_ok else np.zeros(21)).tolist(),
                "rightLocalJoints": right_local.reshape(-1).tolist(),
                "rightConfidence": (right_conf if right_ok else np.zeros(21)).tolist(),
            },
            "quality": {
                "inputValid": not bool(safety_reasons),
                "inputScore": input_score,
                "fitResidualMm": residual,
                "worstJointResidualMm": float(np.nanmax(residuals)),
                "torsoOrientationDeg": torso_deg,
                "solverState": (
                    "FAILED_HOLD" if safety_reasons else
                    "TRACKING" if residual < 50.0 and torso_deg < 10.0 else "RECOVERED"
                ),
                "stepsUsed": result.iterations,
                "reasons": safety_reasons,
            },
        }
        candidate_packet = pack_protocol_v2_frame(packet_frame)
        factory59_relative = input_joints - pelvis_world
        self.last_fit_record = {
            "schema": "smpl-0901.fit/v1",
            "frame": frame.frame_id,
            "timestamp_ns": frame.ptp_epoch_ns,
            "accepted": not bool(safety_reasons),
            "action": "hold_previous" if safety_reasons else "send",
            "reasons": safety_reasons,
            "units": "m",
            "coordinate_frame": "smpl_axes_pelvis_relative",
            "axis_map": self.args.axis_map,
            "fit_profile": self.args.fit_profile,
            "imputed_factory59_joints": list(imputed_factory59_joints),
            "stale_factory59_joints": list(stale_factory59_joints),
            "rejected_outlier_factory59_joints": list(rejected_outlier_factory59_joints),
            "missing_joint_hold_frames": self.joint_imputer.max_hold_frames,
            "solver": {
                "profile": self.args.solver_profile,
                "endpoint_weight": self.args.endpoint_weight,
                "torso_weight": self.args.torso_weight,
                "spine_stability_weight": self.args.spine_stability_weight,
                "forward_locked_joints": ["neck", "head", "left_wrist", "right_wrist"],
                "body_facing_weight": self.args.body_facing_weight,
                "temporal_weight": self.args.temporal_weight,
                "robust_huber": self.args.robust_huber,
            },
            "selected_body25_joints": list(selected),
            "target_factory59": _json_points(factory59_relative),
            "target_body25": _json_points(target_np),
            "fitted_body25": _json_points(pred_body25),
            "fitted_smpl24": _json_points(pred_smpl24),
            "joint_residual_mm": [
                None if not np.isfinite(value) else float(value) for value in residuals
            ],
            "fit_residual_mm": residual,
            "worst_joint_residual_mm": float(np.nanmax(residuals)),
            "torso_orientation_deg": torso_deg,
            "fit_elapsed_ms": result.elapsed_seconds * 1000.0,
            "fit_iterations": result.iterations,
            "body_facing_mismatch_deg": facing_mismatch_deg,
            "consecutive_unsafe": int(self.consecutive_unsafe),
            "reinitialize_next": reinitialize_next,
            "worst_target_joint": worst_target_joint,
            "pose_diagnostics": pose_diagnostics,
            "fixed_betas": self.fixed_betas.cpu().numpy().tolist(),
            "adaptive": (
                None if self.last_adaptive_metadata is None else {
                    "selected_root": self.last_adaptive_metadata.selected_root,
                    "neural_prior_used": self.last_adaptive_metadata.neural_prior_used,
                    "motion_coherence": self.last_adaptive_metadata.motion_coherence,
                    "motion_speed_mps": self.last_adaptive_metadata.motion_speed_mps,
                    "refinement_steps": self.last_adaptive_metadata.refinement_steps,
                    "region_updates": self.last_adaptive_metadata.region_updates,
                    "region_reasons": self.last_adaptive_metadata.region_reasons,
                    "region_residual_mm": self.last_adaptive_metadata.region_residual_mm,
                    "region_confidence": self.last_adaptive_metadata.region_confidence,
                }
            ),
            "v61_input": self.last_v61_input_metadata,
            "v7_subject_monitor": (
                None if self.subject_monitor is None else {
                    "recalibration_count": int(self.recalibration_count),
                    "last_reason": self.last_subject_change_reason,
                }
            ),
        }
        if self.mesh_vertex_indices_torch is not None and self.mesh_faces is not None:
            preview_vertices = (
                result.pred_vertices[0]
                .index_select(0, self.mesh_vertex_indices_torch)
                .cpu()
                .numpy()
            )
            self.last_mesh_record = {
                "schema": "smpl-0901.mesh-preview/v1",
                "frame": frame.frame_id,
                "timestamp_ns": frame.ptp_epoch_ns,
                "accepted": not bool(safety_reasons),
                "units": "m",
                "coordinate_frame": "smpl_axes_pelvis_relative",
                "fit_profile": self.args.fit_profile,
                "source_vertex_count": int(result.pred_vertices.shape[1]),
                "vertices": _json_points(preview_vertices),
                "faces": self._mesh_faces_list if self._mesh_faces_list is not None else self.mesh_faces.tolist(),
                "face_joint": self._mesh_face_joints_list if self._mesh_face_joints_list is not None else self.mesh_face_joints.tolist(),
            }
        if self.smplx_preview is not None and self.smplx_faces is not None:
            if self.args.solver_profile == "adaptive-v7":
                smplx = self.smplx_preview.forward(
                    root,
                    body,
                    self.fixed_betas,
                    pred_smpl24,
                    left_hand,
                    frame.confidence[17:38],
                    right_hand,
                    frame.confidence[38:59],
                    target_body25=target_np,
                )
            else:
                smplx = self.smplx_preview.forward(
                    root,
                    body,
                    self.fixed_betas,
                    pred_smpl24,
                    left_hand,
                    frame.confidence[17:38],
                    right_hand,
                    frame.confidence[38:59],
                )
            preview_vertices = (
                smplx.vertices[0]
                .index_select(0, self.smplx_vertex_indices_torch)
                .detach().cpu().numpy()
            )
            self.last_smplx_record = {
                "schema": "smpl-0901.smplx-preview/v1",
                "frame": frame.frame_id,
                "timestamp_ns": frame.ptp_epoch_ns,
                "accepted": not bool(safety_reasons),
                "units": "m",
                "coordinate_frame": "smpl_axes_pelvis_relative",
                "fit_profile": self.args.fit_profile,
                "source_vertex_count": int(smplx.vertices.shape[1]),
                "left_hand_valid": smplx.left_valid,
                "right_hand_valid": smplx.right_valid,
                "surface_retarget": self.args.smplx_surface_retarget,
                "mesh_topology": self.smplx_topology,
                "retargeted_smpl22": _json_points(
                    smplx.joints[0, :22].detach().cpu().numpy()
                ),
                "vertices": _json_points(preview_vertices),
                "faces": self._smplx_faces_list if self._smplx_faces_list is not None else self.smplx_faces.tolist(),
                "face_joint": self._smplx_face_joints_list if self._smplx_face_joints_list is not None else self.smplx_face_joints.tolist(),
            }
        if (
            safety_reasons
            and self.args.solver_profile in ("adaptive-v6", "adaptive-v6.1", "adaptive-v7")
            and self.adaptive_tracker is None
        ):
            # Bootstrap V6 internal state even when the seed is not safe enough
            # to send.  Otherwise every following frame repeats an expensive
            # 50-step Frame-0 fit and the regional tracker never gets a chance
            # to recover. Unity still receives the previous safe packet.
            self._initialize_adaptive_tracker(
                target_np, frame.ptp_epoch_ns, result, pred_smpl24
            )
            self.prev_root = result.root_orient.detach()
            self.prev_body = result.body_pose.detach()
            self.prev_translation = result.translation.detach()
            self.previous_prediction = result.pred_body25[0].detach().cpu().numpy()

        if safety_reasons:
            unsafe_streak = int(self.consecutive_unsafe)
            if reinitialize_next:
                self._reset_temporal_fit(
                    reset_anchor=False,
                    reason=(f"{unsafe_streak} consecutive unsafe fits; "
                            "requesting a fresh Frame-0 seed"),
                )
            raise UnsafeFit({
                "schema": "smpl-0901.distortion-log/v1",
                "frame": frame.frame_id,
                "timestamp_ns": frame.ptp_epoch_ns,
                "accepted": False,
                "action": "hold_previous",
                "reasons": safety_reasons,
                "fit_residual_mm": residual,
                "torso_orientation_deg": torso_deg,
                "fit_elapsed_ms": result.elapsed_seconds * 1000.0,
                "fit_iterations": result.iterations,
                "body_facing_mismatch_deg": facing_mismatch_deg,
                "worst_target_joint": worst_target_joint,
                "worst_rotation": pose_diagnostics["worst_rotation"],
                "worst_twist": pose_diagnostics["worst_twist"],
                "worst_delta": pose_diagnostics["worst_delta"],
                "warning_joints": pose_diagnostics["warning_joints"],
                "consecutive_unsafe": unsafe_streak,
                "reinitialize_next": reinitialize_next,
                "imputed_factory59_joints": list(imputed_factory59_joints),
                "stale_factory59_joints": list(stale_factory59_joints),
                "rejected_outlier_factory59_joints": list(rejected_outlier_factory59_joints),
                "missing_joint_hold_frames": self.joint_imputer.max_hold_frames,
            }, candidate_packet)

        self._initialize_adaptive_tracker(
            target_np, frame.ptp_epoch_ns, result, pred_smpl24
        )
        self.prev_root = result.root_orient.detach()
        self.prev_body = result.body_pose.detach()
        self.prev_translation = result.translation.detach()
        self.previous_prediction = result.pred_body25[0].detach().cpu().numpy()
        if self.async_mesh_worker is not None:
            self.async_mesh_worker.submit({
                "frame": int(frame.frame_id),
                "timestamp_ns": int(frame.ptp_epoch_ns),
                "accepted": True,
                "root": root.copy(),
                "body": body.copy(),
                "translation": result.translation[0].detach().cpu().numpy().reshape(3).copy(),
                "betas": self.fixed_betas.detach().cpu().numpy().reshape(10).copy(),
                "pred_smpl24": pred_smpl24.copy(),
                "target_body25": target_np.copy(),
                "left_hand": left_hand.copy(),
                "left_conf": frame.confidence[17:38].copy(),
                "right_hand": right_hand.copy(),
                "right_conf": frame.confidence[38:59].copy(),
            })
        return candidate_packet, residual

    def send(self, packet: bytes) -> None:
        self.sock.sendto(packet, (self.args.unity_host, self.args.unity_port))
        recorder = getattr(self, "packet_recorder", None)
        if recorder is not None:
            recorder.record("SMV2", packet)

    def send_raw_skeleton(self, frame: JointFrame) -> bool:
        if self.raw_destination is None:
            return False
        from .raw_skeleton_udp import pack_raw_skeleton_frame

        packet = pack_raw_skeleton_frame(
            frame_id=frame.frame_id,
            ptp_epoch_ns=frame.ptp_epoch_ns,
            points=frame.raw_joints,
            confidence=frame.confidence,
            unit=frame.input_unit,
            coordinate_frame=frame.coordinate_frame,
            ptp_exact=frame.ptp_exact,
        )
        self.sock.sendto(packet, self.raw_destination)
        recorder = getattr(self, "packet_recorder", None)
        if recorder is not None:
            recorder.record("RSV1", packet)
        return True


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default="unix:///tmp/dt_pose_3d.sock")
    parser.add_argument(
        "--input-units", choices=("auto", "m", "mm"), default="auto",
        help="auto follows each payload's units field; legacy payloads without units default to mm",
    )
    parser.add_argument(
        "--axis-map", default="x,-y,-z",
        help="output axes as signed input axes; camera x-right/y-down/z-forward -> right-handed SMPL coordinates",
    )
    parser.add_argument("--unity-host", default="127.0.0.1")
    parser.add_argument("--unity-port", type=int, default=9095)
    parser.add_argument(
        "--raw-skeleton-host",
        help="RSV1 destination host; defaults to --unity-host",
    )
    parser.add_argument(
        "--raw-skeleton-port", type=int, default=9096,
        help="RSV1 raw factory-59 UDP port; use 0 to disable",
    )
    parser.add_argument(
        "--record-unity-packets", type=Path,
        help="overwrite a JSONL capture with exact outgoing SMV2/RSV1 datagrams",
    )
    parser.add_argument(
        "--dashboard-recording-control", type=Path,
        help="control JSON used by Dashboard to start/stop exact Unity packet recording",
    )
    parser.add_argument("--smpl-dir", type=Path, default=default_smpl_dir())
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--calibration-frames", type=int, default=30)
    parser.add_argument("--calibration-iterations", type=int, default=100)
    parser.add_argument("--iterations", type=int, default=100)
    parser.add_argument(
        "--solver-profile", choices=("commercial-generic-ik", "adaptive-fast", "adaptive-v6", "adaptive-v6.1", "adaptive-v7", "quality"),
        default="adaptive-fast",
        help=("commercial-generic-ik is asset-independent analytic IK; adaptive-fast is the V5 production tracker; adaptive-v6 adds "
              "PK-SSM regional completion/gating; adaptive-v6.1 adds startup orientation and anatomy stabilization; "
              "adaptive-v7 is the pure-CPU analytical SMPL HybrIK solver with zero-GIL async SMPL-X preview and automatic worker-swap recalibration; "
              "quality keeps the legacy optimizer"),
    )
    parser.add_argument(
        "--async-mesh-hz", type=float, default=0.0,
        help="adaptive-v7 only: offload SMPL/SMPL-X preview generation and JSON writes to a zero-GIL background process at this max Hz (e.g. 5.0); 0 keeps sync",
    )
    parser.add_argument(
        "--recalibrate-after-absent-s", type=float, default=5.0,
        help="adaptive-v7 only: after station vacancy >= this many seconds, check body proportions on re-entry and recalibrate if changed; 0 disables",
    )
    parser.add_argument(
        "--recalibrate-reentry-ratio", type=float, default=0.08,
        help="adaptive-v7 only: relative torso/shoulder change threshold on re-entry to trigger new-worker recalibration",
    )
    parser.add_argument(
        "--recalibrate-drift-ratio", type=float, default=0.14,
        help="adaptive-v7 only: persistent relative torso-height change threshold for continuous quick worker-swap recalibration; 0 disables",
    )
    parser.add_argument(
        "--recalibrate-drift-frames", type=int, default=45,
        help="adaptive-v7 only: consecutive clean frames required before continuous proportion drift triggers recalibration",
    )
    parser.add_argument(
        "--learnable-source", type=Path,
        default=default_learnable_source(),
    )
    parser.add_argument("--learnable-checkpoint", type=Path)
    parser.add_argument("--adaptive-seed-iterations", type=int, default=50)
    parser.add_argument("--adaptive-og-stride", type=int, default=4)
    parser.add_argument("--adaptive-coherence-threshold", type=float, default=0.55)
    parser.add_argument("--adaptive-speed-threshold", type=float, default=0.3)
    parser.add_argument("--adaptive-medium-steps", type=int, default=1)
    parser.add_argument("--adaptive-high-steps", type=int, default=2)
    parser.add_argument(
        "--missing-joint-hold-frames", type=int, default=3,
        help=("adaptive-fast only: causally fill missing Body17 joints from "
              "the last observation for at most this many received frames; 0 disables"),
    )
    parser.add_argument(
        "--commercial-max-residual-mm", type=float, default=180.0,
        help="Generic IK hold threshold; 0 disables the residual gate",
    )
    parser.add_argument(
        "--reinitialize-after-rejections", type=int, default=8,
        help=("discard temporal pose state and run a fresh Frame-0 seed after "
              "this many consecutive safety-gate rejections; 0 disables"),
    )
    parser.add_argument(
        "--fit-profile", choices=tuple(FIT_PROFILES), default="full",
        help="full fits through ankles; upper-body ignores occluded legs and freezes their rotations",
    )
    parser.add_argument(
        "--beta-limit", type=float, default=3.0,
        help="absolute clamp for each calibrated SMPL shape coefficient; 0 disables",
    )
    parser.add_argument(
        "--fit-jsonl", type=Path,
        help="append same-frame raw, fitted Body25/SMPL24 joints and true residual diagnostics",
    )
    parser.add_argument(
        "--mesh-preview-json", type=Path,
        help="atomically overwrite a latest-only connected SMPL surface mesh for Dashboard debug",
    )
    parser.add_argument(
        "--mesh-preview-faces", type=int, default=2400,
        help="maximum triangles in the connected, vertex-clustered SMPL preview",
    )
    parser.add_argument(
        "--smplx-model", type=Path,
        help="licensed SMPL-X neutral NPZ used only for the Dashboard preview",
    )
    parser.add_argument(
        "--smplx-preview-json", type=Path,
        help="atomically overwrite a latest-only SMPL-X body and hand surface",
    )
    parser.add_argument(
        "--smplx-preview-faces", type=int, default=20908,
        help=(
            "maximum triangles in the Dashboard-only SMPL-X body/hand surface; "
            "20908 retains the complete official neutral-model topology"
        ),
    )
    parser.add_argument(
        "--smplx-beta-scale", type=float, default=0.0,
        help="preview-only SMPL beta transfer scale; 0 uses neutral SMPL-X shape",
    )
    parser.add_argument(
        "--smplx-surface-retarget", choices=("uniform_torso", "none"),
        default="uniform_torso",
    )
    parser.add_argument("--endpoint-weight", type=float, default=0.5)
    parser.add_argument("--torso-weight", type=float, default=0.05)
    parser.add_argument(
        "--spine-stability-weight", type=float, default=0.02,
        help="penalize spine1/2/3 local rotation ambiguity; 0 disables",
    )
    parser.add_argument(
        "--body-facing-weight", type=float, default=0.01,
        help="align fitted torso front with the horizontal SMPL feet direction",
    )
    parser.add_argument("--temporal-weight", type=float, default=0.01)
    parser.add_argument(
        "--max-fit-residual-mm", type=float, default=100.0,
        help="hold the previous Unity pose when MPJPE exceeds this value; 0 disables",
    )
    parser.add_argument(
        "--max-twist-deg", type=float, default=100.0,
        help="hold the previous Unity pose when any axial joint twist exceeds this value; 0 disables",
    )
    parser.add_argument(
        "--max-delta-deg", type=float, default=90.0,
        help="hold the previous Unity pose when any one-frame joint rotation jump exceeds this value; 0 disables",
    )
    parser.add_argument(
        "--max-facing-mismatch-deg", type=float, default=90.0,
        help="hold Unity pose when horizontal torso/feet directions disagree; 0 disables",
    )
    parser.add_argument(
        "--diagnostic-log-every", type=int, default=10,
        help="emit one structured distortion log every N successful fits; 0 disables",
    )
    parser.add_argument(
        "--robust-huber", action="store_true",
        help="optional noisy-input robustness; off preserves the measured 0901 squared-loss method",
    )
    parser.add_argument(
        "--min-confidence", type=float, default=0.5,
        help="quality profile hard gate; adaptive-fast uses confidence as a soft regional weight",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.diagnostic_log_every < 0:
        raise ValueError("diagnostic log interval must be non-negative")
    if args.reinitialize_after_rejections < 0:
        raise ValueError("reinitialize-after-rejections must be non-negative")
    if args.missing_joint_hold_frames < 0:
        raise ValueError("missing-joint-hold-frames must be non-negative")
    if args.body_facing_weight < 0:
        raise ValueError("body facing weight must be non-negative")
    if args.spine_stability_weight < 0:
        raise ValueError("spine stability weight must be non-negative")
    if min(
        args.max_fit_residual_mm, args.max_twist_deg, args.max_delta_deg,
        args.max_facing_mismatch_deg,
    ) < 0:
        raise ValueError("fit safety thresholds must be non-negative")
    if args.learnable_checkpoint is None:
        args.learnable_checkpoint = args.smpl_dir / "best_ckpt.pth.tar"
    if args.solver_profile in ("adaptive-fast", "adaptive-v6", "adaptive-v6.1") and not args.learnable_checkpoint.exists():
        print(
            f"adaptive solver checkpoint not found: {args.learnable_checkpoint}; "
            "use --solver-profile quality to run the retained legacy solver",
            file=sys.stderr,
        )
        return 2
    if (
        args.solver_profile != "commercial-generic-ik"
        and not (args.smpl_dir / "smpl" / "SMPL_NEUTRAL.pkl").exists()
    ):
        print(
            f"SMPL model not found: {args.smpl_dir / 'smpl' / 'SMPL_NEUTRAL.pkl'}",
            file=sys.stderr,
        )
        return 2
    if args.smplx_preview_json is not None:
        if args.smplx_model is None:
            args.smplx_model = args.smpl_dir / "smplx" / "SMPLX_NEUTRAL.npz"
        if not args.smplx_model.exists():
            print(
                f"SMPL-X preview model not found: {args.smplx_model}",
                file=sys.stderr,
            )
            return 2
    print(f"[bridge] input={args.input}")
    print(f"[bridge] solver={args.solver_profile}")
    print(f"[bridge] missing Body17 hold={args.missing_joint_hold_frames} received frames")
    unity_destination = (
        f"{args.unity_host}:{args.unity_port}" if args.unity_port else "disabled"
    )
    print(f"[bridge] Unity={unity_destination}, units={args.input_units}, axis={args.axis_map}")
    raw_host = args.raw_skeleton_host or args.unity_host
    print(
        f"[bridge] Raw skeleton={raw_host}:{args.raw_skeleton_port}"
        if args.raw_skeleton_port else "[bridge] Raw skeleton=disabled"
    )
    if args.record_unity_packets is not None:
        print(f"[bridge] Unity packet recording={args.record_unity_packets}")
    if args.dashboard_recording_control is not None:
        print(f"[bridge] Dashboard recording control={args.dashboard_recording_control}")
    if args.solver_profile == "commercial-generic-ik":
        from .commercial_bridge import CommercialGenericIkBridge
        bridge = CommercialGenericIkBridge(args)
    else:
        bridge = Smpl0901Bridge(args)
    fit_stream = None
    if args.fit_jsonl is not None:
        args.fit_jsonl.parent.mkdir(parents=True, exist_ok=True)
        fit_stream = args.fit_jsonl.open("a", encoding="utf-8")
        print(f"[bridge] fit diagnostics={args.fit_jsonl}")
    if args.mesh_preview_json is not None:
        args.mesh_preview_json.parent.mkdir(parents=True, exist_ok=True)
        print(
            f"[bridge] mesh preview={args.mesh_preview_json} "
            f"faces={args.mesh_preview_faces}"
        )
    if args.smplx_preview_json is not None:
        args.smplx_preview_json.parent.mkdir(parents=True, exist_ok=True)
        print(
            f"[bridge] SMPL-X preview={args.smplx_preview_json} "
            f"model={args.smplx_model} faces={args.smplx_preview_faces}"
        )
    received = sent = held = candidate_sent = dropped = raw_sent = raw_dropped = 0
    try:
        for record in iter_json_records(args.input):
            received += 1
            try:
                frame = parse_joint_frame(
                    record, units=args.input_units, axis_map=args.axis_map, fallback_id=received - 1
                )
                try:
                    if bridge.send_raw_skeleton(frame):
                        raw_sent += 1
                except (ValueError, OSError) as error:
                    raw_dropped += 1
                    print(
                        f"[bridge] raw skeleton drop frame {frame.frame_id}: {error}",
                        file=sys.stderr,
                    )
                packet, residual = bridge.process(frame)
                bridge.send(packet)
                if fit_stream is not None and bridge.last_fit_record is not None:
                    fit_stream.write(json.dumps(bridge.last_fit_record, allow_nan=False) + "\n")
                    fit_stream.flush()
                if args.mesh_preview_json is not None and bridge.last_mesh_record is not None:
                    write_json_atomic(args.mesh_preview_json, bridge.last_mesh_record)
                if args.smplx_preview_json is not None and bridge.last_smplx_record is not None:
                    write_json_atomic(args.smplx_preview_json, bridge.last_smplx_record)
                sent += 1
                if (
                    args.diagnostic_log_every > 0
                    and (sent == 1 or sent % args.diagnostic_log_every == 0)
                    and bridge.last_fit_record is not None
                ):
                    fit = bridge.last_fit_record
                    pose_diagnostic = fit["pose_diagnostics"]
                    diagnostic_log = {
                        "schema": "smpl-0901.distortion-log/v1",
                        "frame": fit["frame"],
                        "timestamp_ns": fit["timestamp_ns"],
                        "accepted": True,
                        "action": "send",
                        "reasons": [],
                        "fit_residual_mm": fit["fit_residual_mm"],
                        "torso_orientation_deg": fit["torso_orientation_deg"],
                        "fit_elapsed_ms": fit["fit_elapsed_ms"],
                        "fit_iterations": fit["fit_iterations"],
                        "body_facing_mismatch_deg": fit["body_facing_mismatch_deg"],
                        "worst_target_joint": fit["worst_target_joint"],
                        "worst_rotation": pose_diagnostic["worst_rotation"],
                        "worst_twist": pose_diagnostic["worst_twist"],
                        "worst_delta": pose_diagnostic["worst_delta"],
                        "warning_joints": pose_diagnostic["warning_joints"],
                        "imputed_factory59_joints": fit["imputed_factory59_joints"],
                        "stale_factory59_joints": fit["stale_factory59_joints"],
                        "rejected_outlier_factory59_joints": fit["rejected_outlier_factory59_joints"],
                        "missing_joint_hold_frames": fit["missing_joint_hold_frames"],
                    }
                    print(
                        "[bridge] distortion "
                        + json.dumps(diagnostic_log, allow_nan=False, separators=(",", ":")),
                        flush=True,
                    )
                if sent == 1 or sent % 30 == 0:
                    fit_ms = float(bridge.last_fit_record["fit_elapsed_ms"])
                    fit_fps = 1000.0 / fit_ms if fit_ms > 0 else 0.0
                    print(
                        f"[bridge] received={received} sent={sent} raw_sent={raw_sent} "
                        f"raw_dropped={raw_dropped} held={held} candidate_sent={candidate_sent} dropped={dropped} "
                        f"residual={residual:.1f} mm fit_ms={fit_ms:.1f} "
                        f"fit_fps={fit_fps:.2f}"
                    )
            except CalibrationPending as error:
                # Expected during the initial fixed-beta calibration window.
                print(f"[bridge] {error}")
            except UnsafeFit as error:
                held += 1
                if error.packet is not None:
                    bridge.send(error.packet)
                    candidate_sent += 1
                    error.diagnostic["candidate_udp_sent"] = True
                if fit_stream is not None and bridge.last_fit_record is not None:
                    fit_stream.write(json.dumps(bridge.last_fit_record, allow_nan=False) + "\n")
                    fit_stream.flush()
                if args.mesh_preview_json is not None and bridge.last_mesh_record is not None:
                    write_json_atomic(args.mesh_preview_json, bridge.last_mesh_record)
                if args.smplx_preview_json is not None and bridge.last_smplx_record is not None:
                    write_json_atomic(args.smplx_preview_json, bridge.last_smplx_record)
                print(
                    "[bridge] distortion "
                    + json.dumps(error.diagnostic, allow_nan=False, separators=(",", ":")),
                    flush=True,
                )
            except (ValueError, KeyError, TypeError) as error:
                dropped += 1
                print(f"[bridge] drop frame {received - 1}: {error}", file=sys.stderr)
    except KeyboardInterrupt:
        print("\n[bridge] stopped")
    finally:
        if fit_stream is not None:
            fit_stream.close()
        bridge.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
