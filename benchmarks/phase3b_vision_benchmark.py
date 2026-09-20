#!/usr/bin/env python3
"""Phase 3B — Real Vision Scorer benchmark harness (corrected methodology).

DIAGNOSTIC DESIGN — reports what the scorer actually does, including null results.

The previous version had a self-reference bug: when no external reference images
were provided, it scored each candidate against its own .kkpe image, producing
trivial ~1.0 scores.  This corrected version:

  1. NEVER self-references.  Independent character/style reference images are
     always required (default: MartaLorente.png + IA2_flat style ref).
  2. Reports THREE separate measurements per candidate:
       image_diff     — did the perturbation actually change the render pixels?
       clip_similarity — did CLIP notice?
       clip_delta      — was the change large enough to be useful?
  3. Includes negative controls (unrelated image + different character).
  4. Tests character similarity and style similarity independently.
  5. Does NOT fail when perturbations produce small/zero CLIP response — that
     is a valid finding, not a test failure.

Consumes the EXISTING Phase 3A candidate generator — does not introduce a new
card modification mechanism.

Usage:
    python benchmarks/phase3b_vision_benchmark.py [OPTIONS]

Default references when --character-refs / --style-refs are not given:
    character: MartaLorente.png
    style:     styles/IA2_flat/Koikatu_F_20260221070653087_Elano Alex.png
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Workspace setup
# ---------------------------------------------------------------------------
WORKSPACE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WORKSPACE))

from optimization.candidate_generator import CandidateGenerator, GeneratedCandidate
from optimization.parameter_groups import ALL_PARAMETER_GROUPS, GROUP_BY_NAME
from optimizer import Candidate, CandidateEvaluator, CandidateScore

from vision.evaluator import VisionModelEvaluator
from vision.scorer import (
    VisionScoreInput,
    VisionScoreOutput,
    VisionScorer,
    MockVisionScorer,
    RealVisionScorer,
    make_real_scorer,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("phase3b")

# ---------------------------------------------------------------------------
# Default reference paths
# ---------------------------------------------------------------------------
DEFAULT_CHARACTER_REF = WORKSPACE / "MartaLorente.png"
DEFAULT_STYLE_REF = WORKSPACE / "styles/IA2_flat/Koikatu_F_20260221070653087_Elano Alex.png"
DEFAULT_NEGATIVE_UNRELATED = WORKSPACE / "blocks/face_image.png"
DEFAULT_NEGATIVE_DIFFERENT = WORKSPACE / "renders/tamao_front_v2.png"

# Groups tested in each benchmark
CHARACTER_GROUPS = ["hair_color", "eye_color", "face_shape"]
STYLE_GROUPS = ["body_shape"]


# ---------------------------------------------------------------------------
# Benchmark record
# ---------------------------------------------------------------------------

@dataclass
class BenchmarkRecord:
    candidate: GeneratedCandidate
    scorer_name: str
    is_real: bool
    is_mock: bool
    score: float
    method: str
    character_similarity: Optional[float] = None
    style_similarity: Optional[float] = None
    confidence: Optional[float] = None
    dimensions: Optional[Dict[str, float]] = None
    details: Optional[Dict[str, Any]] = None
    latency_s: Optional[float] = None
    error: Optional[str] = None
    model_info: Optional[Dict[str, Any]] = None
    # Image-difference metadata (computed by benchmark, not scorer)
    image_diff_mad: Optional[float] = None
    image_diff_pct: Optional[float] = None
    is_baseline: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "candidate": self.candidate.to_dict(),
            "scorer_name": self.scorer_name,
            "is_real": self.is_real,
            "is_mock": self.is_mock,
            "score": round(float(self.score), 4) if self.score is not None else None,
            "method": self.method,
            "character_similarity": (
                round(float(self.character_similarity), 4)
                if self.character_similarity is not None else None
            ),
            "style_similarity": (
                round(float(self.style_similarity), 4)
                if self.style_similarity is not None else None
            ),
            "confidence": (
                round(float(self.confidence), 4)
                if self.confidence is not None else None
            ),
            "dimensions": (
                {k: round(float(v), 4) for k, v in self.dimensions.items()}
                if self.dimensions else None
            ),
            "details": self.details,
            "latency_s": (
                round(float(self.latency_s), 4) if self.latency_s is not None else None
            ),
            "error": self.error,
            "model_info": self.model_info,
            "image_diff_mad": (
                round(float(self.image_diff_mad), 4)
                if self.image_diff_mad is not None else None
            ),
            "image_diff_pct": (
                round(float(self.image_diff_pct), 4)
                if self.image_diff_pct is not None else None
            ),
            "is_baseline": self.is_baseline,
        }


# ---------------------------------------------------------------------------
# Image-difference helper
# ---------------------------------------------------------------------------

def compute_image_diff(cand_path: Path, baseline_path: Path) -> Tuple[float, float]:
    """Mean absolute pixel difference between two .kkpe card images.

    Returns (mad, pct) where mad is on 0-255 scale and pct = mad/255*100.
    """
    from PIL import Image
    import numpy as np
    try:
        a = np.array(Image.open(cand_path).convert("RGB")).astype(np.float32)
        b = np.array(Image.open(baseline_path).convert("RGB")).astype(np.float32)
        if a.shape != b.shape:
            b = np.array(Image.fromarray(b.astype(np.uint8)).resize(
                (a.shape[1], a.shape[0]), Image.LANCZOS)).astype(np.float32)
        mad = float(np.mean(np.abs(a - b)))
        return mad, mad / 255.0 * 100.0
    except Exception as exc:
        logger.warning("Image diff failed: %s", exc)
        return 0.0, 0.0


# ---------------------------------------------------------------------------
# Benchmark runner
# ---------------------------------------------------------------------------

class VisionBenchmark:
    """Diagnostic benchmark: scores candidates against INDEPENDENT references.

    NEVER self-references.  Always uses externally-provided character/style
    reference images.  Empty refs produce an error record, not a silent fallback.
    """

    def __init__(
        self,
        *,
        generator: CandidateGenerator,
        mock_scorer: Optional[VisionScorer] = None,
        real_scorer: Optional[VisionScorer] = None,
        output_dir: Path,
        run_id: Optional[str] = None,
        # Independent references — NEVER derived from candidates
        character_ref_paths: List[Path],
        style_ref_paths: List[Path],
        # Negative controls
        negative_unrelated: Optional[Path] = None,
        negative_different_char: Optional[Path] = None,
    ) -> None:
        self.generator = generator
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id or f"phase3b_{int(time.time())}"

        self.mock_scorer = mock_scorer or MockVisionScorer(
            character_weight=0.7, style_weight=0.3, mock_factor=0.5, name="mock"
        )
        self.real_scorer = real_scorer
        self.real_scorer_available = real_scorer is not None

        # ── Independent references (MUST be provided, never self) ──────────
        if not character_ref_paths:
            raise ValueError("character_ref_paths must be non-empty")
        if not style_ref_paths:
            raise ValueError("style_ref_paths must be non-empty")
        self._char_refs = character_ref_paths
        self._style_refs = style_ref_paths

        self._neg_unrelated = negative_unrelated
        self._neg_different = negative_different_char

        self.records: List[BenchmarkRecord] = []
        self.baseline: Optional[GeneratedCandidate] = None
        self.baseline_path: Optional[Path] = None
        self.mock_eval: Optional[VisionModelEvaluator] = None
        self.real_eval: Optional[VisionModelEvaluator] = None

        self._build_evals()

    def _build_evals(self) -> None:
        self.mock_eval = VisionModelEvaluator.with_mock(
            character_weight=self.mock_scorer.character_weight,
            style_weight=self.mock_scorer.style_weight,
            mock_factor=self.mock_scorer.mock_factor,
        )
        if self.real_scorer is not None:
            self.real_eval = VisionModelEvaluator.with_real_scorer_fallback(
                self.real_scorer,
                character_weight=self.real_scorer.character_weight,
                style_weight=self.real_scorer.style_weight,
            )
        else:
            self.real_eval = None

    # ── Score one candidate through a scorer ──────────────────────────────

    def _score(
        self,
        candidate: GeneratedCandidate,
        scorer: VisionScorer,
        evaluator: VisionModelEvaluator,
        *,
        is_baseline: bool = False,
        image_diff_mad: Optional[float] = None,
        image_diff_pct: Optional[float] = None,
    ) -> BenchmarkRecord:
        t0 = time.perf_counter()
        try:
            cand = Candidate(
                card_path=candidate.card_path,
                card_name=Path(candidate.card_path).stem,
                preset="front",
                render_path=candidate.card_path,
                wd_tags=None,
                source="phase3b",
            )

            kwargs: Dict[str, Any] = {}
            if self.generator.spec:
                kwargs["character_spec"] = self.generator.spec.to_json()

            # ── Use independent references (NEVER self) ────────────────────
            kwargs["character_analysis"] = {
                "provenance": [str(p) for p in self._char_refs],
                "confidence": 0.9,
            }
            kwargs["style_analysis"] = {
                "provenance": [str(p) for p in self._style_refs],
                "confidence": 0.8,
            }

            score: CandidateScore = evaluator.evaluate(cand, {}, **kwargs)

            is_real = getattr(scorer, "is_real", False) if hasattr(scorer, "is_real") else False
            is_mock = getattr(scorer, "is_mock", False) if hasattr(scorer, "is_mock") else False

            model_info = None
            if hasattr(scorer, "model_info"):
                try:
                    model_info = scorer.model_info()
                except Exception:
                    pass

            return BenchmarkRecord(
                candidate=candidate,
                scorer_name=getattr(scorer, "name", scorer.__class__.__name__),
                is_real=is_real,
                is_mock=is_mock,
                score=score.score if score else 0.0,
                method=score.method if score else "unknown",
                character_similarity=(
                    score.dimensions.get("character_similarity")
                    if score and score.dimensions else None
                ),
                style_similarity=(
                    score.dimensions.get("style_similarity")
                    if score and score.dimensions else None
                ),
                confidence=score.confidence,
                dimensions=dict(score.dimensions) if score and score.dimensions else None,
                details=dict(score.details) if score and score.details else None,
                latency_s=time.perf_counter() - t0,
                model_info=model_info,
                is_baseline=is_baseline,
                image_diff_mad=image_diff_mad,
                image_diff_pct=image_diff_pct,
            )

        except Exception as exc:
            return BenchmarkRecord(
                candidate=candidate,
                scorer_name=getattr(scorer, "name", scorer.__class__.__name__),
                is_real=False, is_mock=False,
                score=None, method="error",
                error=f"{type(exc).__name__}: {exc}",
                details={"traceback": traceback.format_exc()},
                latency_s=time.perf_counter() - t0,
                is_baseline=is_baseline,
                image_diff_mad=image_diff_mad,
                image_diff_pct=image_diff_pct,
            )

    # ── Score a negative control ──────────────────────────────────────────

    def _score_negative_control(
        self,
        image_path: Path,
        scorer: VisionScorer,
        evaluator: VisionModelEvaluator,
        label: str,
    ) -> BenchmarkRecord:
        """Score an independent reference image directly (no card, no perturbation)."""
        t0 = time.perf_counter()
        try:
            # Build a synthetic Candidate that points at the reference image
            cand = Candidate(
                card_path=str(image_path),
                card_name=image_path.stem,
                preset="front",
                render_path=str(image_path),
                wd_tags=None,
                source="phase3b_negative_control",
            )

            kwargs = {
                "character_analysis": {
                    "provenance": [str(p) for p in self._char_refs],
                    "confidence": 0.9,
                },
                "style_analysis": {
                    "provenance": [str(p) for p in self._style_refs],
                    "confidence": 0.8,
                },
            }

            score: CandidateScore = evaluator.evaluate(cand, {}, **kwargs)

            is_real = getattr(scorer, "is_real", False) if hasattr(scorer, "is_real") else False
            is_mock = getattr(scorer, "is_mock", False) if hasattr(scorer, "is_mock") else False

            return BenchmarkRecord(
                candidate=GeneratedCandidate(
                    card_path=str(image_path),
                    baseline=False,
                    param_group="negative_control",
                    param_vector=[],
                    delta_from_baseline=[],
                    description=f"negative_control: {label}",
                ),
                scorer_name=getattr(scorer, "name", scorer.__class__.__name__),
                is_real=is_real,
                is_mock=is_mock,
                score=score.score if score else 0.0,
                method=score.method if score else "unknown",
                character_similarity=(
                    score.dimensions.get("character_similarity")
                    if score and score.dimensions else None
                ),
                style_similarity=(
                    score.dimensions.get("style_similarity")
                    if score and score.dimensions else None
                ),
                confidence=score.confidence,
                dimensions=dict(score.dimensions) if score and score.dimensions else None,
                details={"negative_control": label},
                latency_s=time.perf_counter() - t0,
                is_baseline=False,
                image_diff_mad=None,
                image_diff_pct=None,
            )

        except Exception as exc:
            return BenchmarkRecord(
                candidate=GeneratedCandidate(
                    card_path=str(image_path),
                    baseline=False,
                    param_group="negative_control",
                    param_vector=[],
                    delta_from_baseline=[],
                    description=f"negative_control: {label}",
                ),
                scorer_name=getattr(scorer, "name", scorer.__class__.__name__),
                is_real=False, is_mock=False,
                score=None, method="error",
                error=f"{type(exc).__name__}: {exc}",
                details={"negative_control": label},
                latency_s=time.perf_counter() - t0,
            )

    # ── Character benchmark ──────────────────────────────────────────────

    def run_character_benchmark(
        self,
        *,
        groups: List[str] = CHARACTER_GROUPS,
        deltas: List[float] = [-0.15, 0.0, 0.15],
        param_index: int = 0,
    ) -> Dict[str, Any]:
        """Score candidate renders against INDEPENDENT character references."""
        logger.info("=" * 60)
        logger.info("CHARACTER benchmark — run_id=%s", self.run_id)
        logger.info("Character refs: %s", [str(p) for p in self._char_refs])
        logger.info("Groups: %s  Deltas: %s  ParamIdx: %d",
                     groups, deltas, param_index)
        logger.info("=" * 60)

        # Baseline
        logger.info("Generating baseline...")
        self.baseline = self.generator.generate_baseline()
        self.baseline_path = Path(self.baseline.card_path)
        logger.info("Baseline: %s", self.baseline_path)

        bl_mock = self._score(self.baseline, self.mock_scorer, self.mock_eval,
                              is_baseline=True)
        self.records.append(bl_mock)
        logger.info("  Mock baseline: score=%.4f char=%.4f style=%.4f",
                     bl_mock.score or 0,
                     bl_mock.character_similarity or 0,
                     bl_mock.style_similarity or 0)

        bl_real = None
        if self.real_eval is not None:
            bl_real = self._score(self.baseline, self.real_scorer, self.real_eval,
                                  is_baseline=True)
            self.records.append(bl_real)
            if bl_real.error:
                logger.warning("  Real baseline FAILED: %s", bl_real.error)
            else:
                logger.info("  Real baseline: score=%.4f char=%.4f style=%.4f",
                            bl_real.score or 0,
                            bl_real.character_similarity or 0,
                            bl_real.style_similarity or 0)

        # Negative controls
        if self._neg_unrelated and self._neg_unrelated.exists():
            logger.info("Negative control — unrelated image...")
            nc_u_m = self._score_negative_control(
                self._neg_unrelated, self.mock_scorer, self.mock_eval,
                label="unrelated_image")
            nc_u_r = self._score_negative_control(
                self._neg_unrelated, self.real_scorer, self.real_eval,
                label="unrelated_image") if self.real_eval else None
            self.records.append(nc_u_m)
            if nc_u_r:
                self.records.append(nc_u_r)
            logger.info("  Mock: score=%.4f  Real: score=%.4f",
                        nc_u_m.score or 0,
                        nc_u_r.score if nc_u_r and nc_u_r.score is not None else 0)

        if self._neg_different and self._neg_different.exists():
            logger.info("Negative control — different character...")
            nc_d_m = self._score_negative_control(
                self._neg_different, self.mock_scorer, self.mock_eval,
                label="different_character")
            nc_d_r = self._score_negative_control(
                self._neg_different, self.real_scorer, self.real_eval,
                label="different_character") if self.real_eval else None
            self.records.append(nc_d_m)
            if nc_d_r:
                self.records.append(nc_d_r)
            logger.info("  Mock: score=%.4f  Real: score=%.4f",
                        nc_d_m.score or 0,
                        nc_d_r.score if nc_d_r and nc_d_r.score is not None else 0)

        # Perturbation grid
        per_group: Dict[str, Dict[str, Any]] = {}
        for group_name in groups:
            if group_name not in GROUP_BY_NAME:
                logger.warning("Unknown group %s — skipping", group_name)
                continue
            group = GROUP_BY_NAME[group_name]
            logger.info("-" * 40)
            logger.info("Group: %s  descriptors=%s",
                         group_name, [d.name for d in group.descriptors])

            table: List[Dict[str, Any]] = []
            for delta in deltas:
                label = "baseline" if delta == 0.0 else f"{delta:+.2f}"
                logger.info("  Delta: %s", label)

                pert = self.generator.generate_controlled_perturbation(
                    group_name=group_name,
                    param_index=param_index,
                    delta=delta,
                    baseline=self.baseline,
                )
                cand_path = Path(pert.card_path)
                diff_mad, diff_pct = compute_image_diff(cand_path, self.baseline_path)
                logger.info("    image_diff: MAD=%.4f (%.4f%%)",
                             diff_mad, diff_pct)

                m = self._score(pert, self.mock_scorer, self.mock_eval,
                                is_baseline=(delta == 0.0),
                                image_diff_mad=diff_mad,
                                image_diff_pct=diff_pct)
                self.records.append(m)

                r = None
                if self.real_eval is not None:
                    r = self._score(pert, self.real_scorer, self.real_eval,
                                     is_baseline=(delta == 0.0),
                                     image_diff_mad=diff_mad,
                                     image_diff_pct=diff_pct)
                    self.records.append(r)
                    if r.error:
                        logger.warning("    Real FAILED: %s", r.error)
                    else:
                        logger.info("    Mock: %.4f  Real: %.4f",
                                    m.score or 0, r.score or 0)

                table.append({
                    "delta": delta,
                    "label": label,
                    "image_diff_mad": round(diff_mad, 4),
                    "image_diff_pct": round(diff_pct, 4),
                    "mock_score": round(m.score, 4) if m.score is not None else None,
                    "mock_char": round(m.character_similarity, 4) if m.character_similarity is not None else None,
                    "mock_style": round(m.style_similarity, 4) if m.style_similarity is not None else None,
                    "real_score": round(r.score, 4) if r and r.score is not None else None,
                    "real_char": round(r.character_similarity, 4) if r and r.character_similarity is not None else None,
                    "real_style": round(r.style_similarity, 4) if r and r.style_similarity is not None else None,
                })

            # Per-group summary
            mock_vals = [row["mock_score"] for row in table if row["mock_score"] is not None]
            real_vals = [row["real_score"] for row in table if row["real_score"] is not None]
            mock_delta = round(max(mock_vals) - min(mock_vals), 4) if len(mock_vals) >= 2 else None
            real_delta = round(max(real_vals) - min(real_vals), 4) if len(real_vals) >= 2 else None

            per_group[group_name] = {
                "descriptors": [d.name for d in group.descriptors],
                "param_index": param_index,
                "table": table,
                "mock": {
                    "values": [round(v, 4) for v in mock_vals],
                    "baseline": table[1]["mock_score"] if len(table) >= 2 else None,  # delta=0 row
                    "delta": mock_delta,
                    "responds": mock_delta is not None and mock_delta > 0.001,
                },
                "real": (
                    {
                        "values": [round(v, 4) for v in real_vals],
                        "baseline": table[1]["real_score"] if len(table) >= 2 and table[1]["real_score"] is not None else None,
                        "delta": real_delta,
                        "responds": real_delta is not None and real_delta > 0.001,
                    }
                    if real_vals else None
                ),
            }

        return {
            "type": "character",
            "character_refs": [str(p) for p in self._char_refs],
            "style_refs": [str(p) for p in self._style_refs],
            "groups": per_group,
            "negative_controls": {
                "unrelated_image": str(self._neg_unrelated) if self._neg_unrelated else None,
                "different_character": str(self._neg_different) if self._neg_different else None,
            },
        }

    # ── Style benchmark ──────────────────────────────────────────────────

    def run_style_benchmark(
        self,
        *,
        groups: List[str] = STYLE_GROUPS,
        deltas: List[float] = [-0.15, 0.0, 0.15],
        param_index: int = 0,
    ) -> Dict[str, Any]:
        """Score candidate renders against INDEPENDENT style references.

        Tests whether body_shape / proportion perturbations produce CLIP
        response when scored against style reference images.
        """
        logger.info("=" * 60)
        logger.info("STYLE benchmark — run_id=%s", self.run_id)
        logger.info("Style refs: %s", [str(p) for p in self._style_refs])
        logger.info("Groups: %s  Deltas: %s  ParamIdx: %d",
                     groups, deltas, param_index)
        logger.info("=" * 60)

        if self.baseline is None:
            logger.info("Generating baseline (style benchmark)...")
            self.baseline = self.generator.generate_baseline()
            self.baseline_path = Path(self.baseline.card_path)

        per_group: Dict[str, Dict[str, Any]] = {}
        for group_name in groups:
            if group_name not in GROUP_BY_NAME:
                logger.warning("Unknown group %s — skipping", group_name)
                continue
            group = GROUP_BY_NAME[group_name]
            logger.info("-" * 40)
            logger.info("Group: %s  descriptors=%s",
                         group_name, [d.name for d in group.descriptors])

            table: List[Dict[str, Any]] = []
            for delta in deltas:
                label = "baseline" if delta == 0.0 else f"{delta:+.2f}"
                logger.info("  Delta: %s", label)

                pert = self.generator.generate_controlled_perturbation(
                    group_name=group_name,
                    param_index=param_index,
                    delta=delta,
                    baseline=self.baseline,
                )
                cand_path = Path(pert.card_path)
                diff_mad, diff_pct = compute_image_diff(cand_path, self.baseline_path)
                logger.info("    image_diff: MAD=%.4f (%.4f%%)",
                             diff_mad, diff_pct)

                m = self._score(pert, self.mock_scorer, self.mock_eval,
                                is_baseline=(delta == 0.0),
                                image_diff_mad=diff_mad,
                                image_diff_pct=diff_pct)
                self.records.append(m)

                r = None
                if self.real_eval is not None:
                    r = self._score(pert, self.real_scorer, self.real_eval,
                                     is_baseline=(delta == 0.0),
                                     image_diff_mad=diff_mad,
                                     image_diff_pct=diff_pct)
                    self.records.append(r)
                    if r.error:
                        logger.warning("    Real FAILED: %s", r.error)
                    else:
                        logger.info("    Mock: %.4f  Real: %.4f",
                                    m.score or 0, r.score or 0)

                table.append({
                    "delta": delta,
                    "label": label,
                    "image_diff_mad": round(diff_mad, 4),
                    "image_diff_pct": round(diff_pct, 4),
                    "mock_score": round(m.score, 4) if m.score is not None else None,
                    "mock_char": round(m.character_similarity, 4) if m.character_similarity is not None else None,
                    "mock_style": round(m.style_similarity, 4) if m.style_similarity is not None else None,
                    "real_score": round(r.score, 4) if r and r.score is not None else None,
                    "real_char": round(r.character_similarity, 4) if r and r.character_similarity is not None else None,
                    "real_style": round(r.style_similarity, 4) if r and r.style_similarity is not None else None,
                })

            mock_vals = [row["mock_score"] for row in table if row["mock_score"] is not None]
            real_vals = [row["real_score"] for row in table if row["real_score"] is not None]
            mock_delta = round(max(mock_vals) - min(mock_vals), 4) if len(mock_vals) >= 2 else None
            real_delta = round(max(real_vals) - min(real_vals), 4) if len(real_vals) >= 2 else None

            per_group[group_name] = {
                "descriptors": [d.name for d in group.descriptors],
                "param_index": param_index,
                "table": table,
                "mock": {
                    "values": [round(v, 4) for v in mock_vals],
                    "baseline": table[1]["mock_score"] if len(table) >= 2 else None,
                    "delta": mock_delta,
                    "responds": mock_delta is not None and mock_delta > 0.001,
                },
                "real": (
                    {
                        "values": [round(v, 4) for v in real_vals],
                        "baseline": table[1]["real_score"] if len(table) >= 2 and table[1]["real_score"] is not None else None,
                        "delta": real_delta,
                        "responds": real_delta is not None and real_delta > 0.001,
                    }
                    if real_vals else None
                ),
            }

        return {
            "type": "style",
            "style_refs": [str(p) for p in self._style_refs],
            "character_refs": [str(p) for p in self._char_refs],
            "groups": per_group,
        }

    # ── Build full summary ───────────────────────────────────────────────

    def build_summary(
        self,
        character_results: Dict[str, Any],
        style_results: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Combine character + style results into a full benchmark summary."""
        mock_records = [r for r in self.records if r.is_mock and not r.error]
        real_records = [r for r in self.records if r.is_real and not r.error]

        mock_scores = [r.score for r in mock_records if r.score is not None]
        real_scores = [r.score for r in real_records if r.score is not None]

        return {
            "run_id": self.run_id,
            "timestamp": time.time(),
            "generator": {
                "base_card": str(self.generator.base_card_path),
                "spec": (
                    self.generator.spec.to_json()
                    if self.generator.spec else None
                ),
                "output_dir": str(self.output_dir),
                "seed": self.generator.seed,
            },
            "scorers": {
                "mock": {
                    "class": self.mock_scorer.__class__.__name__,
                    "character_weight": self.mock_scorer.character_weight,
                    "style_weight": self.mock_scorer.style_weight,
                    "mock_factor": getattr(self.mock_scorer, "mock_factor", None),
                },
                "real": (
                    self.real_scorer.model_info()
                    if self.real_scorer and hasattr(self.real_scorer, "model_info")
                    else None
                ),
            },
            "references": {
                "character": [str(p) for p in self._char_refs],
                "style": [str(p) for p in self._style_refs],
                "negative_unrelated": (
                    str(self._neg_unrelated) if self._neg_unrelated else None
                ),
                "negative_different_char": (
                    str(self._neg_different) if self._neg_different else None
                ),
            },
            "results": {
                "character": character_results,
                "style": style_results,
            },
            "negative_control_scores": self._collect_negative_controls(),
            "counts": {
                "total_records": len(self.records),
                "mock_records": len(mock_records),
                "real_records": len(real_records),
                "error_records": sum(1 for r in self.records if r.error),
            },
            "scores": {
                "mock": {
                    "values": [round(float(s), 4) for s in mock_scores],
                    "min": round(float(min(mock_scores)), 4) if mock_scores else None,
                    "max": round(float(max(mock_scores)), 4) if mock_scores else None,
                    "mean": round(float(sum(mock_scores)) / len(mock_scores), 4)
                    if mock_scores else None,
                },
                "real": (
                    {
                        "values": [round(float(s), 4) for s in real_scores],
                        "min": round(float(min(real_scores)), 4) if real_scores else None,
                        "max": round(float(max(real_scores)), 4) if real_scores else None,
                        "mean": round(float(sum(real_scores)) / len(real_scores), 4)
                        if real_scores else None,
                    }
                    if real_scores else None
                ),
            },
            "records": [r.to_dict() for r in self.records],
        }

    def _collect_negative_controls(self) -> List[Dict[str, Any]]:
        """Extract negative control records from the full record list."""
        results = []
        for r in self.records:
            if r.candidate.param_group == "negative_control" and r.details:
                results.append({
                    "label": r.details.get("negative_control", "unknown"),
                    "scorer": r.scorer_name,
                    "is_real": r.is_real,
                    "score": round(float(r.score), 4) if r.score is not None else None,
                    "character_similarity": (
                        round(float(r.character_similarity), 4)
                        if r.character_similarity is not None else None
                    ),
                    "style_similarity": (
                        round(float(r.style_similarity), 4)
                        if r.style_similarity is not None else None
                    ),
                })
        return results

    # ── Save ─────────────────────────────────────────────────────────────

    def save_results(self, summary: Dict[str, Any]) -> Path:
        path = self.output_dir / "phase3b_results.json"
        path.write_text(
            json.dumps(summary, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        logger.info("Results written to %s", path)
        return path

    def write_markdown_report(self, summary: Dict[str, Any]) -> Path:
        """Write a human-readable markdown report with the quantitative tables."""
        lines: List[str] = []
        lines.append("# Phase 3B Vision Benchmark Report")
        lines.append("")
        lines.append(f"Run ID: `{summary['run_id']}`")
        lines.append(f"Timestamp: {time.ctime(summary['timestamp'])}")
        lines.append("")
        lines.append("## Setup")
        lines.append("")
        lines.append(f"- **Base card**: `{summary['generator']['base_card']}`")
        lines.append(f"- **Seed**: {summary['generator']['seed']}")
        lines.append(f"- **Mock scorer**: {summary['scorers']['mock']['class']} "
                     f"(char_weight={summary['scorers']['mock']['character_weight']}, "
                     f"style_weight={summary['scorers']['mock']['style_weight']})")
        if summary['scorers']['real']:
            r = summary['scorers']['real']
            lines.append(f"- **Real scorer**: {r.get('model_family', '?')} "
                         f"`{r.get('model_variant', '?')}` "
                         f"({r.get('provider', '?')})")
            lines.append(f"  - Model path: `{r.get('model_path', '?')}`")
            lines.append(f"  - Model exists: {r.get('model_exists', '?')}")
            lines.append(f"  - Input shape: {r.get('input_shape', '?')}")
            lines.append(f"  - Output shape: {r.get('output_shape', '?')}")
            lines.append(f"  - Preprocessing: {r.get('preprocessing', '?')}")
        else:
            lines.append("- **Real scorer**: NOT USED")
        lines.append("")
        lines.append("### References (independent — never self-referenced)")
        lines.append("")
        lines.append("| Type | Path |")
        lines.append("|------|------|")
        for ref in summary['references']['character']:
            lines.append(f"| Character | `{Path(ref).name}` |")
        for ref in summary['references']['style']:
            lines.append(f"| Style | `{Path(ref).name}` |")
        if summary['references']['negative_unrelated']:
            lines.append(f"| Negative (unrelated) | `{Path(summary['references']['negative_unrelated']).name}` |")
        if summary['references']['negative_different_char']:
            lines.append(f"| Negative (different char) | `{Path(summary['references']['negative_different_char']).name}` |")
        lines.append("")

        # ── Negative control scores ──
        nc = summary.get("negative_control_scores", [])
        if nc:
            lines.append("## Negative Control Scores")
            lines.append("")
            lines.append("These scores establish the lower bound: what similarity do we")
            lines.append("get for images that should NOT match the references?")
            lines.append("")
            lines.append("| Label | Scorer | Real? | Score | Char Sim | Style Sim |")
            lines.append("|-------|--------|-------|-------|----------|-----------|")
            for entry in nc:
                lines.append(
                    f"| {entry['label']} | {entry['scorer']} | "
                    f"{'Yes' if entry['is_real'] else 'No'} | "
                    f"{entry['score']} | {entry['character_similarity']} | "
                    f"{entry['style_similarity']} |"
                )
            lines.append("")

        # ── Character benchmark table ──
        char_res = summary.get("results", {}).get("character", {})
        if char_res and char_res.get("groups"):
            lines.append("## Character Similarity Benchmark")
            lines.append("")
            lines.append("Each row is one perturbation candidate scored against the")
            lines.append("independent character reference images.  `image_diff` measures")
            lines.append("mean absolute pixel difference vs the baseline render.")
            lines.append("")
            lines.append("### Interpretation thresholds")
            lines.append("")
            lines.append("| Δ (clip_delta) | Interpretation |")
            lines.append("|----------------|----------------|")
            lines.append("| < 0.005 | Negligible — cannot distinguish from numerical noise |")
            lines.append("| 0.005–0.02 | Weak response |")
            lines.append("| 0.02–0.05 | Potentially meaningful |")
            lines.append("| > 0.05 | Strong response |")
            lines.append("")

            for group_name, gdata in char_res["groups"].items():
                lines.append(f"#### {group_name}")
                lines.append("")
                lines.append(f"Descriptors: {', '.join(gdata['descriptors'])}")
                lines.append(f"Perturbed parameter index: {gdata['param_index']}")
                lines.append("")
                lines.append("| Delta | label | image_diff (MAD) | image_diff (%) | "
                             "Mock score | Mock char | Mock style | "
                             "Real score | Real char | Real style |")
                lines.append("|-------|-------|------------------|----------------|-------------|"
                             "------------|-------------|-------------"
                             "|------------|------------|------------"
                             "|")
                for row in gdata["table"]:
                    lines.append(
                        f"| {row['delta']:+.2f} | {row['label']} | "
                        f"{row['image_diff_mad']} | {row['image_diff_pct']} | "
                        f"{row['mock_score']} | {row['mock_char']} | {row['mock_style']} | "
                        f"{row['real_score']} | {row['real_char']} | {row['real_style']} |"
                    )
                lines.append("")
                mock = gdata.get("mock", {})
                real = gdata.get("real")
                lines.append("**Mock summary**: values="
                             f"{mock.get('values', [])}  "
                             f"delta={mock.get('delta')}  "
                             f"responds={mock.get('responds')}")
                if real:
                    lines.append("**Real summary**: values="
                                 f"{real.get('values', [])}  "
                                 f"delta={real.get('delta')}  "
                                 f"responds={real.get('responds')}")
                lines.append("")

        # ── Style benchmark table ──
        style_res = summary.get("results", {}).get("style", {})
        if style_res and style_res.get("groups"):
            lines.append("## Style Similarity Benchmark")
            lines.append("")
            lines.append("Each row is one perturbation candidate scored against the")
            lines.append("independent style reference images.")
            lines.append("")
            for group_name, gdata in style_res["groups"].items():
                lines.append(f"#### {group_name}")
                lines.append("")
                lines.append(f"Descriptors: {', '.join(gdata['descriptors'])}")
                lines.append("")
                lines.append("| Delta | label | image_diff (MAD) | image_diff (%) | "
                             "Mock score | Mock char | Mock style | "
                             "Real score | Real char | Real style |")
                lines.append("|-------|-------|------------------|----------------|-------------|"
                             "------------|-------------|-------------"
                             "|------------|------------|------------"
                             "|")
                for row in gdata["table"]:
                    lines.append(
                        f"| {row['delta']:+.2f} | {row['label']} | "
                        f"{row['image_diff_mad']} | {row['image_diff_pct']} | "
                        f"{row['mock_score']} | {row['mock_char']} | {row['mock_style']} | "
                        f"{row['real_score']} | {row['real_char']} | {row['real_style']} |"
                    )
                lines.append("")
                mock = gdata.get("mock", {})
                real = gdata.get("real")
                lines.append("**Mock summary**: values="
                             f"{mock.get('values', [])}  "
                             f"delta={mock.get('delta')}  "
                             f"responds={mock.get('responds')}")
                if real:
                    lines.append("**Real summary**: values="
                                 f"{real.get('values', [])}  "
                                 f"delta={real.get('delta')}  "
                                 f"responds={real.get('responds')}")
                lines.append("")

        # ── Score distribution ──
        sc = summary.get("scores", {})
        lines.append("## Score Distribution")
        lines.append("")
        if sc.get("mock"):
            m = sc["mock"]
            lines.append(f"- **MockVisionScorer**: min={m['min']}  max={m['max']}  "
                         f"mean={m['mean']}  n={len(m['values'])}")
        if sc.get("real"):
            r = sc["real"]
            lines.append(f"- **RealVisionScorer**: min={r['min']}  max={r['max']}  "
                         f"mean={r['mean']}  n={len(r['values'])}")
        lines.append("")

        # ── Reproducibility metadata ──
        lines.append("## Reproducibility")
        lines.append("")
        lines.append(f"- **Seed**: {summary['generator']['seed']}")
        lines.append(f"- **Model family**: "
                     f"{summary['scorers']['real'].get('model_family', 'N/A') if summary['scorers']['real'] else 'N/A'}")
        lines.append(f"- **Model variant**: "
                     f"{summary['scorers']['real'].get('model_variant', 'N/A') if summary['scorers']['real'] else 'N/A'}")
        lines.append(f"- **Provider**: "
                     f"{summary['scorers']['real'].get('provider', 'N/A') if summary['scorers']['real'] else 'N/A'}")
        lines.append(f"- **Preprocessing**: "
                     f"{summary['scorers']['real'].get('preprocessing', 'N/A') if summary['scorers']['real'] else 'N/A'}")
        lines.append(f"- **Input shape**: "
                     f"{summary['scorers']['real'].get('input_shape', 'N/A') if summary['scorers']['real'] else 'N/A'}")
        lines.append(f"- **Output shape**: "
                     f"{summary['scorers']['real'].get('output_shape', 'N/A') if summary['scorers']['real'] else 'N/A'}")
        lines.append(f"- **Character weight**: {summary['scorers']['mock']['character_weight']}")
        lines.append(f"- **Style weight**: {summary['scorers']['mock']['style_weight']}")
        lines.append("")

        # ── Diagnostic summary ──
        lines.append("## Diagnostic Summary")
        lines.append("")
        lines.append("This benchmark is diagnostic, not a pass/fail test.  The following")
        lines.append("observations are recorded as findings, not failures:")
        lines.append("")

        all_groups = []
        for group_name, gdata in char_res.get("groups", {}).items():
            all_groups.append(("character", group_name, gdata))
        for group_name, gdata in style_res.get("groups", {}).items():
            all_groups.append(("style", group_name, gdata))

        for bench_type, gname, gdata in all_groups:
            real = gdata.get("real")
            if real and real.get("delta") is not None:
                d = real["delta"]
                if d < 0.005:
                    interp = "negligible CLIP response — ViT-B/32 provides little signal for this parameter under this reference/render setup"
                elif d < 0.02:
                    interp = "weak CLIP response"
                elif d < 0.05:
                    interp = "potentially meaningful CLIP response"
                else:
                    interp = "strong CLIP response"
                lines.append(f"- **{bench_type}/{gname}**: real δ={d:.4f} — {interp}")
            elif real:
                lines.append(f"- **{bench_type}/{gname}**: real scorer produced no varying scores (all ~1.0 or all equal)")

        lines.append("")
        lines.append("### Important caveat")
        lines.append("")
        lines.append("CLIP image-image cosine similarity is a **visual embedding similarity**")
        lines.append("measure.  It captures composition, colors, character identity, and broad")
        lines.append("visual appearance.  It does **not** reliably isolate the specific 3D-art-")
        lines.append("style dimensions we ultimately care about (silhouette, rendering style,")
        lines.append("color relationships).  A high CLIP score does not mean the candidate")
        lines.append("matches the target artist's style.  Phase 3C must inspect what CLIP")
        lines.append("actually responds to before building a closed-loop optimizer on top of it.")
        lines.append("")

        md_path = self.output_dir / "phase3b_results.md"
        md_path.write_text("\n".join(lines), encoding="utf-8")
        logger.info("Markdown report written to %s", md_path)
        return md_path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(
        description="Phase 3B Real Vision Scorer benchmark (corrected methodology)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )

    ap.add_argument(
        "--base-card", type=Path, required=True,
        help="Path to a Koikatsu base card (.kkpe or .png).",
    )
    ap.add_argument(
        "--output-dir", type=Path,
        default=Path("benchmark_results"),
        help="Directory for candidates and results (default: benchmark_results).",
    )
    ap.add_argument(
        "--deltas", type=float, nargs="+",
        default=[-0.15, 0.0, 0.15],
        help="Delta values to test per group (default: -0.15 0.0 0.15).",
    )
    ap.add_argument(
        "--param-index", type=int, default=0,
        help="Which descriptor index within each group to perturb (default: 0).",
    )
    ap.add_argument(
        "--character-groups", type=str, nargs="+",
        default=CHARACTER_GROUPS,
        help=f"Groups for character benchmark (default: {' '.join(CHARACTER_GROUPS)}).",
    )
    ap.add_argument(
        "--style-groups", type=str, nargs="+",
        default=STYLE_GROUPS,
        help=f"Groups for style benchmark (default: {' '.join(STYLE_GROUPS)}).",
    )
    ap.add_argument(
        "--character-refs", type=str, nargs="+",
        default=None,
        help="Space-separated character reference image paths. "
             "Defaults to MartaLorente.png.",
    )
    ap.add_argument(
        "--style-refs", type=str, nargs="+",
        default=None,
        help="Space-separated style reference image paths. "
             "Defaults to IA2_flat Elano Alex.",
    )
    ap.add_argument(
        "--negative-unrelated", type=str, default=None,
        help="Path to an unrelated image for negative control. "
             "Defaults to blocks/face_image.png.",
    )
    ap.add_argument(
        "--negative-different-char", type=str, default=None,
        help="Path to a different character image for negative control. "
             "Defaults to renders/tamao_front_v2.png.",
    )
    ap.add_argument(
        "--seed", type=int, default=42,
        help="RNG seed for deterministic generation (default: 42).",
    )
    ap.add_argument(
        "--character-weight", type=float, default=0.7,
        help="Character similarity weight (default: 0.7).",
    )
    ap.add_argument(
        "--style-weight", type=float, default=0.3,
        help="Style similarity weight (default: 0.3).",
    )

    # Real scorer options
    ap.add_argument("--use-real", action="store_true", default=False,
                    help="Attempt RealVisionScorer in addition to Mock.")
    ap.add_argument("--real-model", type=Path, default=None,
                    help="Path to ONNX vision model for RealVisionScorer.")
    ap.add_argument("--real-model-family", type=str, default="clip",
                    help="Model family label (default: clip).")
    ap.add_argument("--real-model-variant", type=str, default="ViT-B/32",
                    help="Model variant string (default: ViT-B/32).")

    args = ap.parse_args()

    # ── Validate base card ──
    if not args.base_card.exists():
        logger.error("Base card not found: %s", args.base_card)
        sys.exit(1)

    # ── Resolve reference paths ──
    char_refs = []
    if args.character_refs:
        for p in args.character_refs:
            cp = Path(p)
            if cp.exists():
                char_refs.append(cp)
            else:
                logger.warning("Character ref not found: %s — skipping", cp)
    if not char_refs:
        if DEFAULT_CHARACTER_REF.exists():
            char_refs.append(DEFAULT_CHARACTER_REF)
            logger.info("Using default character ref: %s", DEFAULT_CHARACTER_REF)
        else:
            logger.error("No character reference images available.")
            sys.exit(1)

    style_refs = []
    if args.style_refs:
        for p in args.style_refs:
            cp = Path(p)
            if cp.exists():
                style_refs.append(cp)
            else:
                logger.warning("Style ref not found: %s — skipping", cp)
    if not style_refs:
        if DEFAULT_STYLE_REF.exists():
            style_refs.append(DEFAULT_STYLE_REF)
            logger.info("Using default style ref: %s", DEFAULT_STYLE_REF)
        else:
            logger.error("No style reference images available.")
            sys.exit(1)

    neg_unrelated = None
    if args.negative_unrelated:
        pu = Path(args.negative_unrelated)
        if pu.exists():
            neg_unrelated = pu
        else:
            logger.warning("Negative unrelated not found: %s", pu)
    if neg_unrelated is None and DEFAULT_NEGATIVE_UNRELATED.exists():
        neg_unrelated = DEFAULT_NEGATIVE_UNRELATED
        logger.info("Using default negative unrelated: %s", neg_unrelated)

    neg_different = None
    if args.negative_different_char:
        pd = Path(args.negative_different_char)
        if pd.exists():
            neg_different = pd
        else:
            logger.warning("Negative different-char not found: %s", pd)
    if neg_different is None and DEFAULT_NEGATIVE_DIFFERENT.exists():
        neg_different = DEFAULT_NEGATIVE_DIFFERENT
        logger.info("Using default negative different-char: %s", neg_different)

    # ── Build generator ──
    logger.info("Building CandidateGenerator: base_card=%s, seed=%s",
                args.base_card, args.seed)
    generator = CandidateGenerator(
        base_card_path=args.base_card,
        output_dir=args.output_dir,
        seed=args.seed,
    )

    # ── Build scorers ──
    mock_scorer = MockVisionScorer(
        character_weight=args.character_weight,
        style_weight=args.style_weight,
        mock_factor=0.5,
        name="mock",
    )

    real_scorer = None
    if args.use_real:
        if args.real_model and args.real_model.exists():
            logger.info("Building RealVisionScorer: model=%s family=%s variant=%s",
                        args.real_model, args.real_model_family, args.real_model_variant)
            real_scorer = make_real_scorer(
                model_path=args.real_model,
                character_weight=args.character_weight,
                style_weight=args.style_weight,
                model_family=args.real_model_family,
                model_variant=args.real_model_variant,
            )
        else:
            logger.warning(
                "RealVisionScorer requested but no valid --real-model path. "
                "Skipping real scorer."
            )

    # ── Build benchmark ──
    bench = VisionBenchmark(
        generator=generator,
        mock_scorer=mock_scorer,
        real_scorer=real_scorer,
        output_dir=args.output_dir,
        run_id=f"phase3b_{args.seed}",
        character_ref_paths=char_refs,
        style_ref_paths=style_refs,
        negative_unrelated=neg_unrelated,
        negative_different_char=neg_different,
    )

    # ── Run character benchmark ──
    char_results = bench.run_character_benchmark(
        groups=args.character_groups,
        deltas=args.deltas,
        param_index=args.param_index,
    )

    # ── Run style benchmark ──
    style_results = bench.run_style_benchmark(
        groups=args.style_groups,
        deltas=args.deltas,
        param_index=args.param_index,
    )

    # ── Build summary ──
    summary = bench.build_summary(char_results, style_results)

    # ── Save ──
    results_path = bench.save_results(summary)
    md_path = bench.write_markdown_report(summary)

    # ── Print summary to stdout ──
    print()
    print("=" * 60)
    print("PHASE 3B VISION BENCHMARK — CORRECTED METHODOLOGY")
    print("=" * 60)
    print(f"Run ID: {summary['run_id']}")
    print(f"Base card: {summary['generator']['base_card']}")
    print(f"Output: {results_path}")
    print()
    print(f"Mock scorer: {summary['scorers']['mock']['class']}")
    if summary['scorers']['real']:
        r = summary['scorers']['real']
        print(f"Real scorer: {r['model_family']} ({r['model_variant']})")
        print(f"  Model path: {r['model_path']}")
        print(f"  Model exists: {r['model_exists']}")
        print(f"  Preprocessing: {r.get('preprocessing', 'N/A')}")
        print(f"  Input shape: {r.get('input_shape', 'N/A')}")
        print(f"  Output shape: {r.get('output_shape', 'N/A')}")
    else:
        print("Real scorer: NOT USED")
    print()
    print("References (independent — never self-referenced):")
    for ref in summary['references']['character']:
        print(f"  Character: {Path(ref).name}")
    for ref in summary['references']['style']:
        print(f"  Style: {Path(ref).name}")
    print()

    # ── Negative controls ──
    nc = summary.get("negative_control_scores", [])
    if nc:
        print("Negative controls:")
        for entry in nc:
            print(f"  {entry['label']} ({'real' if entry['is_real'] else 'mock'}): "
                  f"score={entry['score']} char={entry['character_similarity']} "
                  f"style={entry['style_similarity']}")
        print()

    # ── Per-group results ──
    print("-" * 60)
    print("CHARACTER BENCHMARK")
    print("-" * 60)
    char_res = summary.get("results", {}).get("character", {})
    for gname, gdata in char_res.get("groups", {}).items():
        print(f"\n  {gname}:")
        print(f"    Descriptors: {', '.join(gdata['descriptors'])}")
        mock = gdata.get("mock", {})
        real = gdata.get("real")
        print(f"    Mock: values={mock.get('values')}  delta={mock.get('delta')}  "
              f"responds={mock.get('responds')}")
        if real:
            print(f"    Real: values={real.get('values')}  delta={real.get('delta')}  "
                  f"responds={real.get('responds')}")

    print()
    print("-" * 60)
    print("STYLE BENCHMARK")
    print("-" * 60)
    style_res = summary.get("results", {}).get("style", {})
    for gname, gdata in style_res.get("groups", {}).items():
        print(f"\n  {gname}:")
        print(f"    Descriptors: {', '.join(gdata['descriptors'])}")
        mock = gdata.get("mock", {})
        real = gdata.get("real")
        print(f"    Mock: values={mock.get('values')}  delta={mock.get('delta')}  "
              f"responds={mock.get('responds')}")
        if real:
            print(f"    Real: values={real.get('values')}  delta={real.get('delta')}  "
                  f"responds={real.get('responds')}")

    print()
    print("=" * 60)
    print("DIAGNOSTIC NOTES")
    print("=" * 60)

    all_groups = []
    for gname, gdata in char_res.get("groups", {}).items():
        all_groups.append(("character", gname, gdata))
    for gname, gdata in style_res.get("groups", {}).items():
        all_groups.append(("style", gname, gdata))

    for btype, gname, gdata in all_groups:
        real = gdata.get("real")
        if real and real.get("delta") is not None:
            d = real["delta"]
            if d < 0.005:
                interp = "negligible — ViT-B/32 provides little signal here"
            elif d < 0.02:
                interp = "weak response"
            elif d < 0.05:
                interp = "potentially meaningful"
            else:
                interp = "strong response"
            print(f"  {btype}/{gname}: real δ={d:.4f} — {interp}")
        elif real:
            print(f"  {btype}/{gname}: real scorer produced no varying scores")

    print()
    print(f"Full results: {results_path}")
    print(f"Markdown report: {md_path}")


if __name__ == "__main__":
    main()
