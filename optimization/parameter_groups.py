#!/usr/bin/env python3
"""Phase 3A — Optimization parameter groups, bounds, and constraints.

Defines explicit parameter groups for Koikatsu character optimization,
derived from the actual parameter surface exposed by card_builder.py.

Phase 3A does NOT optimize against the MockVisionScorer as though it were
a real vision model. It establishes the optimization infrastructure only.

Architecture:
  CharacterSpec ──→ ParameterGroups ──→ CandidateGenerator
       │                                       │
       ▼                                       ▼
  (look + style)                        controlled candidates
                                               │
                                               ▼
                                        (render + evaluate)
                                               │
                                               ▼
                                        CandidateScore
                                               │
                                               ▼
                                        CandidateRecorder

Design principles:
  - Explicit groups > perturb-everything
  - Bounds derived from card_builder parameter semantics
  - Step sizes tuned per group
  - Deterministic where practical
  - MockVisionScorer used for mechanics testing only
"""

from __future__ import annotations

import copy
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ── Parameter descriptor ──────────────────────────────────────────────────────

@dataclass
class ParamDescriptor:
    """A single optimization parameter within a group.

    name: human-readable label (e.g. "hair_red", "face_slider_12")
    group: which parameter group this belongs to
    key: path/key used to access this parameter in the card data
    low: minimum allowed value (inclusive)
    high: maximum allowed value (inclusive)
    step: default step size for perturbation
    default: default/baseline value when not specified
    """

    name: str
    group: str
    key: str
    low: float
    high: float
    step: float
    default: float = 0.5


# ── Parameter group ───────────────────────────────────────────────────────────

@dataclass
class ParameterGroup:
    """An explicit optimization parameter group.

    A group bundles related parameters that should be perturbed together
    or optimized as a unit.  Each group has a name, a list of descriptors,
    and metadata about how it should be used.

    Groups are derived from the actual parameter surface exposed by
    card_builder.py (apply_look_traits, apply_style_traits).
    """

    name: str
    """Unique group name (e.g. "hair_color", "face_shape")."""

    category: str
    """Broad category: "color", "shape", "feature", "rendering"."""

    description: str
    """Human-readable description of what this group controls."""

    descriptors: List[ParamDescriptor]
    """Individual parameters in this group."""

    dim: int = field(init=False)
    """Dimensionality = len(descriptors)."""

    def __post_init__(self) -> None:
        self.dim = len(self.descriptors)

    def bounds_dict(self) -> Dict[str, Tuple[float, float]]:
        """Return {param_name: (low, high)} for all descriptors."""
        return {d.name: (d.low, d.high) for d in self.descriptors}

    def step_dict(self) -> Dict[str, float]:
        """Return {param_name: step} for all descriptors."""
        return {d.name: d.step for d in self.descriptors}

    def default_vector(self) -> List[float]:
        """Return default/baseline values as a list aligned with descriptors."""
        return [d.default for d in self.descriptors]

    def clip(self, values: List[float]) -> List[float]:
        """Clip values to bounds, aligned with descriptors."""
        result: List[float] = []
        for d, v in zip(self.descriptors, values):
            result.append(float(max(d.low, min(d.high, v))))
        return result

    def perturb(
        self,
        baseline: List[float],
        *,
        indices: Optional[List[int]] = None,
        step_mult: float = 1.0,
        seed: Optional[int] = None,
    ) -> List[List[float]]:
        """Generate perturbed candidate vectors around a baseline.

        Args:
            baseline: starting parameter vector (must match descriptors length)
            indices: which descriptor indices to perturb.  None = all.
            step_mult: multiplier on each descriptor's step size
            seed: optional RNG seed for deterministic jitter

        Returns:
            List of candidate vectors, each a List[float] aligned with
            descriptors.  The first entry is always the baseline itself
            (unmodified).  Subsequent entries are perturbations.
        """
        if len(baseline) != self.dim:
            raise ValueError(
                f"baseline length {len(baseline)} != group dim {self.dim}"
            )

        if indices is None:
            indices = list(range(self.dim))

        # Clamp baseline first
        baseline = self.clip(baseline)

        # Always include baseline as first candidate
        candidates: List[List[float]] = [baseline.copy()]

        # Determine which directions to try per index
        # For each selected index, try -step, 0, +step
        level_values: List[List[float]] = []
        for idx in sorted(set(indices)):
            if idx >= self.dim:
                continue
            d = self.descriptors[idx]
            step = d.step * step_mult
            lo = d.low
            hi = d.high
            current = baseline[idx]
            levels: List[float] = []
            for delta in (-step, 0.0, step):
                new_val = float(current + delta)
                new_val = max(lo, min(hi, new_val))
                if abs(new_val - current) > 1e-9:
                    levels.append(new_val)
            if not levels:
                levels = [current]
            level_values.append(levels)

        if not level_values:
            return candidates

        # Cartesian product of levels across selected indices
        import itertools

        for combo in itertools.product(*level_values):
            cand = baseline.copy()
            for local_idx, global_idx in enumerate(
                sorted(set(indices))
            ):
                if global_idx < self.dim:
                    cand[global_idx] = combo[local_idx]
            # Skip exact duplicates of baseline
            if tuple(round(v, 6) for v in cand) != tuple(
                round(v, 6) for v in baseline
            ):
                candidates.append(cand)

        return candidates

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to a JSON-compatible dict."""
        return {
            "name": self.name,
            "category": self.category,
            "description": self.description,
            "dim": self.dim,
            "descriptors": [
                {
                    "name": d.name,
                    "group": d.group,
                    "key": d.key,
                    "low": d.low,
                    "high": d.high,
                    "step": d.step,
                    "default": d.default,
                }
                for d in self.descriptors
            ],
        }


# ── Predefined groups ──────────────────────────────────────────────────────────

# These groups are derived from the actual parameter surface in card_builder.py:
#   - apply_look_traits(): hair parts (id+color), pupil (id+color), skin colors/IDs
#   - apply_style_traits(): shapeValueFace, shapeValueBody, discrete features,
#     eye openness (pupilWidth/Height/X/Y)
#
# Each group bundles parameters that are semantically related and should be
# optimized together or held fixed together.

# ── Hair color group ──────────────────────────────────────────────────────────
# From card_builder.apply_look_traits: hair parts baseColor/startColor/endColor.
# RGB triplet.  3 dimensions.

HAIR_COLOR_GROUP = ParameterGroup(
    name="hair_color",
    category="color",
    description="Hair RGB color — base, start, and end colors of hair parts.",
    descriptors=[
        ParamDescriptor(
            name="hair_red",
            group="hair_color",
            key="hair.baseColor[0]",
            low=0.0,
            high=1.0,
            step=0.05,
            default=0.5,
        ),
        ParamDescriptor(
            name="hair_green",
            group="hair_color",
            key="hair.baseColor[1]",
            low=0.0,
            high=1.0,
            step=0.05,
            default=0.5,
        ),
        ParamDescriptor(
            name="hair_blue",
            group="hair_color",
            key="hair.baseColor[2]",
            low=0.0,
            high=1.0,
            step=0.05,
            default=0.5,
        ),
    ],
)

# ── Eye color group ───────────────────────────────────────────────────────────
# From card_builder.apply_look_traits: pupil baseColor (hlUpColor/hlDownColor).
# RGB triplet.  3 dimensions.

EYE_COLOR_GROUP = ParameterGroup(
    name="eye_color",
    category="color",
    description="Eye (pupil highlight) RGB color.",
    descriptors=[
        ParamDescriptor(
            name="eye_red",
            group="eye_color",
            key="face.hlUpColor[0]",
            low=0.0,
            high=1.0,
            step=0.05,
            default=0.5,
        ),
        ParamDescriptor(
            name="eye_green",
            group="eye_color",
            key="face.hlUpColor[1]",
            low=0.0,
            high=1.0,
            step=0.05,
            default=0.5,
        ),
        ParamDescriptor(
            name="eye_blue",
            group="eye_color",
            key="face.hlUpColor[2]",
            low=0.0,
            high=1.0,
            step=0.05,
            default=0.5,
        ),
    ],
)

# ── Skin tone group ───────────────────────────────────────────────────────────
# From card_builder.apply_look_traits: skinMainColor, skinSubColor.
# RGB triplet (skinMainColor).  3 dimensions.

SKIN_TONE_GROUP = ParameterGroup(
    name="skin_tone",
    category="color",
    description="Skin main color RGB.",
    descriptors=[
        ParamDescriptor(
            name="skin_red",
            group="skin_tone",
            key="body.skinMainColor[0]",
            low=0.0,
            high=1.0,
            step=0.05,
            default=0.7,
        ),
        ParamDescriptor(
            name="skin_green",
            group="skin_tone",
            key="body.skinMainColor[1]",
            low=0.0,
            high=1.0,
            step=0.05,
            default=0.5,
        ),
        ParamDescriptor(
            name="skin_blue",
            group="skin_tone",
            key="body.skinMainColor[2]",
            low=0.0,
            high=1.0,
            step=0.05,
            default=0.4,
        ),
    ],
)

# ── Face shape group ──────────────────────────────────────────────────────────
# From card_builder.apply_style_traits: shapeValueFace (42 sliders).
# Each slider in [0, 1].  We expose a manageable subset for Phase 3A —
# the first 6 sliders which typically control major face proportions.
# Full 42 available via the group but optimization subspace defaults to
# the first few dimensions to keep grid exploration tractable.

FACE_SHAPE_GROUP = ParameterGroup(
    name="face_shape",
    category="shape",
    description="Face shape sliders (shapeValueFace) — face proportions.",
    descriptors=[
        ParamDescriptor(
            name=f"face_slider_{i}",
            group="face_shape",
            key=f"Custom.face.shapeValueFace[{i}]",
            low=0.0,
            high=1.0,
            step=0.05,
            default=0.5,
        )
        for i in range(6)
    ],
)

# ── Body shape group ──────────────────────────────────────────────────────────
# From card_builder.apply_style_traits: shapeValueBody (44 sliders).
# First 6 for Phase 3A subspace.

BODY_SHAPE_GROUP = ParameterGroup(
    name="body_shape",
    category="shape",
    description="Body shape sliders (shapeValueBody) — body proportions.",
    descriptors=[
        ParamDescriptor(
            name=f"body_slider_{i}",
            group="body_shape",
            key=f"Custom.body.shapeValueBody[{i}]",
            low=0.0,
            high=1.0,
            step=0.05,
            default=0.5,
        )
        for i in range(6)
    ],
)

# ── Eye openness group ────────────────────────────────────────────────────────
# From card_builder.apply_style_traits: pupilWidth, pupilHeight, pupilX, pupilY.
# 4 dimensions.  Controls how open/large the eyes appear.

EYE_OPENNESS_GROUP = ParameterGroup(
    name="eye_openness",
    category="feature",
    description="Eye openness and position — pupilWidth, pupilHeight, pupilX, pupilY.",
    descriptors=[
        ParamDescriptor(
            name="pupil_width",
            group="eye_openness",
            key="Custom.face.pupilWidth",
            low=0.0,
            high=1.0,
            step=0.05,
            default=0.8,
        ),
        ParamDescriptor(
            name="pupil_height",
            group="eye_openness",
            key="Custom.face.pupilHeight",
            low=0.0,
            high=1.0,
            step=0.05,
            default=0.8,
        ),
        ParamDescriptor(
            name="pupil_x",
            group="eye_openness",
            key="Custom.face.pupilX",
            low=0.0,
            high=1.0,
            step=0.05,
            default=0.5,
        ),
        ParamDescriptor(
            name="pupil_y",
            group="eye_openness",
            key="Custom.face.pupilY",
            low=0.0,
            high=1.0,
            step=0.05,
            default=0.5,
        ),
    ],
)

# ── Discrete face features group ──────────────────────────────────────────────
# From card_builder.apply_style_traits: noseId, lipLineId, eyebrowId, headId.
# These are integer IDs, not continuous sliders.  Phase 3A treats them as
# a discrete group — candidates pick from a small set of known IDs rather
# than interpolating.

DISCRETE_FACE_GROUP = ParameterGroup(
    name="face_features",
    category="feature",
    description="Discrete face feature IDs — nose, lip line, eyebrow, head mesh.",
    descriptors=[
        ParamDescriptor(
            name="nose_id",
            group="face_features",
            key="Custom.face.noseId",
            low=0.0,
            high=20.0,
            step=1.0,
            default=0.0,
        ),
        ParamDescriptor(
            name="lip_line_id",
            group="face_features",
            key="Custom.face.lipLineId",
            low=0.0,
            high=20.0,
            step=1.0,
            default=0.0,
        ),
        ParamDescriptor(
            name="eyebrow_id",
            group="face_features",
            key="Custom.face.eyebrowId",
            low=0.0,
            high=20.0,
            step=1.0,
            default=0.0,
        ),
        ParamDescriptor(
            name="head_id",
            group="face_features",
            key="Custom.face.headId",
            low=0.0,
            high=20.0,
            step=1.0,
            default=0.0,
        ),
    ],
)

# ── All groups registry ────────────────────────────────────────────────────────

ALL_PARAMETER_GROUPS: List[ParameterGroup] = [
    HAIR_COLOR_GROUP,
    EYE_COLOR_GROUP,
    SKIN_TONE_GROUP,
    FACE_SHAPE_GROUP,
    BODY_SHAPE_GROUP,
    EYE_OPENNESS_GROUP,
    DISCRETE_FACE_GROUP,
]

GROUP_BY_NAME: Dict[str, ParameterGroup] = {
    g.name: g for g in ALL_PARAMETER_GROUPS
}


def get_group(name: str) -> Optional[ParameterGroup]:
    """Look up a parameter group by name."""
    return GROUP_BY_NAME.get(name)


def list_groups_by_category(category: str) -> List[ParameterGroup]:
    """Return all groups in a category."""
    return [g for g in ALL_PARAMETER_GROUPS if g.category == category]


def list_group_names() -> List[str]:
    """Return names of all available parameter groups."""
    return [g.name for g in ALL_PARAMETER_GROUPS]


# ── Parameter application helpers ─────────────────────────────────────────────
# These are lightweight adapters that apply a parameter vector to a card.
# They do NOT replace card_builder's apply_*_traits — they provide the
# per-group mutation that the optimizer needs between renders.

# Mapping from group name to (patch_fn, restore_fn) where:
#   patch_fn(card_data, vector) -> None  (mutates card in place)
#   restore_fn(card_data, original) -> None
#
# card_data here is the Custom block dict (card.Custom.data) for look/shape
# parameters.  The optimizer loads the card via kkloader, gets Custom.data,
# patches it, saves, renders, and restores.

from typing import Callable

PatchFn = Callable[["CardDataView", List[float]], bool]
RestoreFn = Callable[["CardDataView", List[float]], bool]


class CardDataView:
    """Minimal view of a card's parameter surface for optimization.

    Wraps a KoikatuCharaData's Custom block (and Parameter block for metadata)
    to provide group-aware get/set without requiring the full kkloader API
    in the optimization layer.  This is the seam where Phase 3A touches
    card data — it does NOT reach into card_builder internals.
    """

    def __init__(self, custom_data: Dict[str, Any]) -> None:
        self.custom = custom_data

    def get_hair_color(self) -> List[float]:
        """Read hair base color from first non-zero hair part."""
        hair = self.custom.get("hair", {})
        parts = hair.get("parts", [])
        for p in parts:
            bc = p.get("baseColor")
            if bc and p.get("id", 0) != 0:
                return [float(bc[0]), float(bc[1]), float(bc[2])]
        return [0.5, 0.5, 0.5]

    def set_hair_color(self, rgb: List[float]) -> bool:
        """Set hair base/start/end color on all non-zero hair parts."""
        try:
            hair = self.custom.get("hair", {})
            parts = hair.get("parts", [])
            r, g, b = float(rgb[0]), float(rgb[1]), float(rgb[2])
            for p in parts:
                if p.get("id", 0) != 0:
                    p["baseColor"] = [r, g, b, 1.0]
                    p["startColor"] = [r, g, b, 1.0]
                    p["endColor"] = [r, g, b, 1.0]
            return True
        except Exception:
            return False

    def get_eye_color(self) -> List[float]:
        """Read eye (hlUpColor) as RGB."""
        face = self.custom.get("face", {})
        ec = face.get("hlUpColor")
        if ec:
            return [float(ec[0]), float(ec[1]), float(ec[2])]
        return [0.5, 0.5, 0.5]

    def set_eye_color(self, rgb: List[float]) -> bool:
        """Set hlUpColor and hlDownColor to rgb."""
        try:
            face = self.custom.get("face", {})
            r, g, b = float(rgb[0]), float(rgb[1]), float(rgb[2])
            face["hlUpColor"] = [r, g, b, 1.0]
            face["hlDownColor"] = [r, g, b, 1.0]
            return True
        except Exception:
            return False

    def get_skin_tone(self) -> List[float]:
        """Read body skinMainColor as RGB."""
        body = self.custom.get("body", {})
        mc = body.get("skinMainColor")
        if mc:
            return [float(mc[0]), float(mc[1]), float(mc[2])]
        return [0.7, 0.5, 0.4]

    def set_skin_tone(self, rgb: List[float]) -> bool:
        """Set body skinMainColor to rgb."""
        try:
            body = self.custom.get("body", {})
            r, g, b = float(rgb[0]), float(rgb[1]), float(rgb[2])
            body["skinMainColor"] = [r, g, b, 1.0]
            return True
        except Exception:
            return False

    def get_face_shape(self) -> List[float]:
        """Read shapeValueFace as list of floats."""
        face = self.custom.get("face", {})
        sv = face.get("shapeValueFace")
        if sv:
            return [float(v) for v in sv]
        return [0.5] * 6

    def set_face_shape(self, values: List[float]) -> bool:
        """Set shapeValueFace to values (truncated/padded to match)."""
        try:
            face = self.custom.get("face", {})
            existing = face.get("shapeValueFace", [])
            new = [float(v) for v in values]
            # Match existing length
            if len(new) < len(existing):
                new = new + [0.5] * (len(existing) - len(new))
            face["shapeValueFace"] = new[:len(existing)]
            return True
        except Exception:
            return False

    def get_body_shape(self) -> List[float]:
        """Read shapeValueBody as list of floats."""
        body = self.custom.get("body", {})
        sv = body.get("shapeValueBody")
        if sv:
            return [float(v) for v in sv]
        return [0.5] * 6

    def set_body_shape(self, values: List[float]) -> bool:
        """Set shapeValueBody to values (truncated/padded to match)."""
        try:
            body = self.custom.get("body", {})
            existing = body.get("shapeValueBody", [])
            new = [float(v) for v in values]
            if len(new) < len(existing):
                new = new + [0.5] * (len(existing) - len(new))
            body["shapeValueBody"] = new[:len(existing)]
            return True
        except Exception:
            return False

    def get_eye_openness(self) -> List[float]:
        """Read pupilWidth, pupilHeight, pupilX, pupilY."""
        face = self.custom.get("face", {})
        return [
            float(face.get("pupilWidth", 0.8)),
            float(face.get("pupilHeight", 0.8)),
            float(face.get("pupilX", 0.5)),
            float(face.get("pupilY", 0.5)),
        ]

    def set_eye_openness(self, values: List[float]) -> bool:
        """Set pupilWidth, pupilHeight, pupilX, pupilY."""
        try:
            face = self.custom.get("face", {})
            face["pupilWidth"] = float(values[0])
            face["pupilHeight"] = float(values[1])
            face["pupilX"] = float(values[2])
            face["pupilY"] = float(values[3])
            return True
        except Exception:
            return False

    def get_face_features(self) -> List[float]:
        """Read noseId, lipLineId, eyebrowId, headId as floats."""
        face = self.custom.get("face", {})
        return [
            float(face.get("noseId", 0)),
            float(face.get("lipLineId", 0)),
            float(face.get("eyebrowId", 0)),
            float(face.get("headId", 0)),
        ]

    def set_face_features(self, values: List[float]) -> bool:
        """Set noseId, lipLineId, eyebrowId, headId from float vector."""
        try:
            face = self.custom.get("face", {})
            face["noseId"] = int(round(values[0]))
            face["lipLineId"] = int(round(values[1]))
            face["eyebrowId"] = int(round(values[2]))
            face["headId"] = int(round(values[3]))
            return True
        except Exception:
            return False


# ── Group-specific patch/restore closures ─────────────────────────────────────

def _make_hair_color_patch() -> Tuple[PatchFn, RestoreFn]:
    def patch(view: CardDataView, vec: List[float]) -> bool:
        return view.set_hair_color(vec)

    def restore(view: CardDataView, orig: List[float]) -> bool:
        return view.set_hair_color(orig)

    return patch, restore


def _make_eye_color_patch() -> Tuple[PatchFn, RestoreFn]:
    def patch(view: CardDataView, vec: List[float]) -> bool:
        return view.set_eye_color(vec)

    def restore(view: CardDataView, orig: List[float]) -> bool:
        return view.set_eye_color(orig)

    return patch, restore


def _make_skin_tone_patch() -> Tuple[PatchFn, RestoreFn]:
    def patch(view: CardDataView, vec: List[float]) -> bool:
        return view.set_skin_tone(vec)

    def restore(view: CardDataView, orig: List[float]) -> bool:
        return view.set_skin_tone(orig)

    return patch, restore


def _make_face_shape_patch() -> Tuple[PatchFn, RestoreFn]:
    def patch(view: CardDataView, vec: List[float]) -> bool:
        return view.set_face_shape(vec)

    def restore(view: CardDataView, orig: List[float]) -> bool:
        return view.set_face_shape(orig)

    return patch, restore


def _make_body_shape_patch() -> Tuple[PatchFn, RestoreFn]:
    def patch(view: CardDataView, vec: List[float]) -> bool:
        return view.set_body_shape(vec)

    def restore(view: CardDataView, orig: List[float]) -> bool:
        return view.set_body_shape(orig)

    return patch, restore


def _make_eye_openness_patch() -> Tuple[PatchFn, RestoreFn]:
    def patch(view: CardDataView, vec: List[float]) -> bool:
        return view.set_eye_openness(vec)

    def restore(view: CardDataView, orig: List[float]) -> bool:
        return view.set_eye_openness(orig)

    return patch, restore


def _make_face_features_patch() -> Tuple[PatchFn, RestoreFn]:
    def patch(view: CardDataView, vec: List[float]) -> bool:
        return view.set_face_features(vec)

    def restore(view: CardDataView, orig: List[float]) -> bool:
        return view.set_face_features(orig)

    return patch, restore


# ── Registry of group -> (patch, restore) factories ──────────────────────────

GROUP_PATCH_FACTORIES: Dict[str, Tuple[PatchFn, RestoreFn]] = {
    "hair_color": _make_hair_color_patch(),
    "eye_color": _make_eye_color_patch(),
    "skin_tone": _make_skin_tone_patch(),
    "face_shape": _make_face_shape_patch(),
    "body_shape": _make_body_shape_patch(),
    "eye_openness": _make_eye_openness_patch(),
    "face_features": _make_face_features_patch(),
}


def get_patch_restore(group_name: str) -> Optional[Tuple[PatchFn, RestoreFn]]:
    """Return (patch_fn, restore_fn) for a parameter group, or None."""
    return GROUP_PATCH_FACTORIES.get(group_name)


# ── Serialization ──────────────────────────────────────────────────────────────

def serialize_groups(path: Path) -> None:
    """Write all parameter group definitions to a JSON file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "version": 1,
        "groups": [g.to_dict() for g in ALL_PARAMETER_GROUPS],
    }
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False))


def deserialize_groups(path: Path) -> List[ParameterGroup]:
    """Load parameter group definitions from a JSON file."""
    data = json.loads(path.read_text(encoding="utf-8"))
    groups: List[ParameterGroup] = []
    for gd in data.get("groups", []):
        descs = [
            ParamDescriptor(
                name=d["name"],
                group=d["group"],
                key=d["key"],
                low=d["low"],
                high=d["high"],
                step=d["step"],
                default=d.get("default", 0.5),
            )
            for d in gd.get("descriptors", [])
        ]
        g = ParameterGroup(
            name=gd["name"],
            category=gd["category"],
            description=gd["description"],
            descriptors=descs,
        )
        groups.append(g)
    return groups
